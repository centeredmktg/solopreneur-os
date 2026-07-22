"""Solopreneur OS — FastAPI app.

Serves a branded single-page UI and three tool endpoints:
  POST /api/priority    word-vomit -> prioritized plan          (Claude)
  POST /api/report      rough notes -> client-ready monthly recap (Claude)
  POST /api/moxie/time  work notes -> parsed time entries -> Moxie (Claude + Moxie API)

Access gate: if APP_KEY is set, every /api/* call must send a matching
X-App-Key header. This stops a public URL from being used to run up the
Anthropic bill. Leave APP_KEY unset only for local dev.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

load_dotenv()  # local dev: read .env. No-op on Railway (real env vars set).

import anthropic
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.orm import Session

from . import estimator, llm, moxie
from .db import Base, engine as db_engine, get_session
from .models import CatalogItem, Estimate, EstimateLine, TierPrice

APP_KEY = os.environ.get("APP_KEY", "")
# Per-instance brand (build-once, brand-per-deploy). Defaults to the product name.
BRAND = os.environ.get("APP_BRAND") or "Solopreneur OS"
STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")


def _wordmark(brand: str) -> str:
    """Render the brand with its last word italicized, e.g. Sonya <em>OS</em>."""
    parts = brand.split()
    if len(parts) > 1:
        return " ".join(parts[:-1]) + f" <em>{parts[-1]}</em>"
    return f"<em>{brand}</em>"

app = FastAPI(title="Solopreneur OS")

# Retainer Estimator is the one tool that owns data. Init is resilient: if the
# DB is unreachable, the three AI tools still work — only the estimator degrades.
ESTIMATOR_DB_OK = False


@app.on_event("startup")
def _init_estimator_db() -> None:
    global ESTIMATOR_DB_OK
    try:
        Base.metadata.create_all(bind=db_engine)
        estimator.seed_if_empty()
        ESTIMATOR_DB_OK = True
    except Exception as exc:  # noqa: BLE001 — never let a DB hiccup kill the app
        print(f"[estimator] DB init failed, estimator disabled: {exc}")


@app.exception_handler(anthropic.APIStatusError)
async def _anthropic_error(request: Request, exc: anthropic.APIStatusError) -> JSONResponse:
    # Surface a clean message instead of a raw 500 (e.g. low balance, rate limit).
    msg = getattr(exc, "message", str(exc))
    return JSONResponse(status_code=502, content={"detail": f"AI service error: {msg}"})


def _check_key(x_app_key: str | None) -> None:
    if APP_KEY and x_app_key != APP_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing app key.")


# ---- request models -------------------------------------------------------
class PriorityIn(BaseModel):
    dump: str
    client_name: str | None = None


class ReportIn(BaseModel):
    notes: str
    client_name: str | None = None


# Per-item push: each task carries its own client + project (assigned in-app
# from the live Moxie lists, so names match exactly).
class PushTask(BaseModel):
    title: str
    project_name: str | None = None
    client_name: str | None = None
    deadline: str | None = None


class TasksIn(BaseModel):
    tasks: list[PushTask]


class TimeNotesIn(BaseModel):
    notes: str


class TimeEntry(BaseModel):
    description: str
    minutes: int
    date: str | None = None
    client_name: str | None = None
    project_name: str | None = None


class TimeCommitIn(BaseModel):
    entries: list[TimeEntry]


# --- Retainer Estimator request models ---
class CatalogItemIn(BaseModel):
    name: str = "New task"
    category: str = "admin"
    minutes: int = 30
    unit: str = "week"
    note: str = ""


class EstLineIn(BaseModel):
    item_id: str
    count: float = 0
    unit: str = "week"


class ComputeIn(BaseModel):
    lines: list[EstLineIn] = []
    buffer_pct: float = 20


class EstimateIn(ComputeIn):
    client_name: str = "Untitled"
    notes: str = ""


class DraftIn(BaseModel):
    ask: str


class TierPriceIn(BaseModel):
    band: int
    price: float


class PricingIn(BaseModel):
    prices: list[TierPriceIn] = []


# ---- API ------------------------------------------------------------------
@app.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "model": llm.MODEL,
        "moxie_configured": moxie.configured(),
        "estimator_db": ESTIMATOR_DB_OK,
        "key_required": bool(APP_KEY),
    }


@app.post("/api/priority")
def priority(body: PriorityIn, x_app_key: str | None = Header(default=None)) -> dict:
    _check_key(x_app_key)
    if not body.dump.strip():
        raise HTTPException(status_code=400, detail="Paste the client's messages first.")
    result = llm.parse_priority(body.dump, body.client_name)
    result["moxie_configured"] = moxie.configured()
    return result


@app.get("/api/moxie/projects")
def moxie_projects(x_app_key: str | None = Header(default=None)) -> dict:
    """Live project list (carries clientId so the UI can cascade client→project)."""
    _check_key(x_app_key)
    if not moxie.configured():
        raise HTTPException(status_code=501, detail="Moxie not connected.")
    projects = [p for p in moxie.list_projects() if p.get("active", True)]
    return {"projects": projects}


@app.get("/api/moxie/clients")
def moxie_clients(x_app_key: str | None = Header(default=None)) -> dict:
    """Live client list, for the per-item client picker."""
    _check_key(x_app_key)
    if not moxie.configured():
        raise HTTPException(status_code=501, detail="Moxie not connected.")
    return {"clients": moxie.list_clients()}


@app.post("/api/moxie/tasks")
def moxie_tasks(body: TasksIn, x_app_key: str | None = Header(default=None)) -> dict:
    """Push (HITL-reviewed) tasks into Moxie, each to its assigned project.

    Defer state to Moxie — we store nothing. Tasks without a project assigned are
    skipped and reported, so a partial assignment never silently drops work.
    """
    _check_key(x_app_key)
    if not body.tasks:
        raise HTTPException(status_code=400, detail="No tasks to push.")
    if not moxie.configured():
        raise HTTPException(
            status_code=501,
            detail="Moxie not connected yet. Add MOXIE_BASE_URL + MOXIE_API_KEY to enable pushing.",
        )
    results, skipped = [], []
    for t in body.tasks:
        if not t.project_name:
            skipped.append(t.title)
            continue
        res = moxie.create_task(
            name=t.title,
            project_name=t.project_name,
            client_name=t.client_name,
            due_date=t.deadline,
        )
        results.append({"task": t.title, "project": t.project_name, "moxie": res})
    return {"pushed": len(results), "skipped": skipped, "results": results}


@app.post("/api/report")
def report(body: ReportIn, x_app_key: str | None = Header(default=None)) -> dict:
    _check_key(x_app_key)
    if not body.notes.strip():
        raise HTTPException(status_code=400, detail="Paste your notes for the client first.")
    return {"report": llm.monthly_report(body.notes, body.client_name)}


@app.post("/api/moxie/time")
def moxie_time(body: TimeNotesIn, x_app_key: str | None = Header(default=None)) -> dict:
    """Preview: parse work notes into structured, per-entry billables."""
    _check_key(x_app_key)
    if not body.notes.strip():
        raise HTTPException(status_code=400, detail="Paste your work notes first.")
    entries = llm.parse_time_entries(body.notes)
    return {"entries": entries, "moxie_configured": moxie.configured()}


def _synth_timer(day: str | None, minutes: int) -> tuple[str, str]:
    """Moxie wants a start/end pair; synthesize from a date (@9am UTC) + minutes."""
    day = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        start = datetime.fromisoformat(f"{day}T09:00:00+00:00")
    except ValueError:
        start = datetime.now(timezone.utc).replace(hour=9, minute=0, second=0, microsecond=0)
    end = start + timedelta(minutes=int(minutes))
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return start.strftime(fmt), end.strftime(fmt)


@app.post("/api/moxie/time/commit")
def moxie_time_commit(body: TimeCommitIn, x_app_key: str | None = Header(default=None)) -> dict:
    """Push per-item-assigned billables into Moxie."""
    _check_key(x_app_key)
    if not body.entries:
        raise HTTPException(status_code=400, detail="No entries to push.")
    if not moxie.configured():
        raise HTTPException(status_code=501, detail="Moxie not connected.")
    if not moxie.USER_EMAIL:
        raise HTTPException(
            status_code=501,
            detail="Set MOXIE_USER_EMAIL — Moxie records time entries against a user.",
        )
    results = []
    for e in body.entries:
        start, end = _synth_timer(e.date, e.minutes)
        res = moxie.create_time_entry(
            timer_start=start,
            timer_end=end,
            client_name=e.client_name,
            project_name=e.project_name,
            notes=e.description,
        )
        results.append({"entry": e.description, "project": e.project_name, "moxie": res})
    return {"pushed": len(results), "results": results}


# ---- Retainer Estimator ---------------------------------------------------
# The one tool that owns data. Catalog = Sonya's editable service->time library;
# estimates = saved client scopes with immutable snapshots. All hour math is done
# by estimator.compute (single source of truth) — never re-derived client-side.
def _item_dict(row: CatalogItem) -> dict:
    return {
        "id": row.id, "name": row.name, "category": row.category,
        "minutes": row.minutes, "unit": row.unit, "note": row.note,
        "active": row.active, "sort": row.sort,
    }


def _estimate_dict(row: Estimate) -> dict:
    return {
        "id": row.id, "client_name": row.client_name, "buffer_pct": row.buffer_pct,
        "base_hours": row.base_hours, "buffer_hours": row.buffer_hours,
        "total_hours": row.total_hours, "recommended_tier": row.recommended_tier,
        "notes": row.notes,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "lines": [
            {
                "item_name": l.item_name, "category": l.category, "minutes": l.minutes,
                "count": l.count, "unit": l.unit, "monthly_hours": l.monthly_hours,
            }
            for l in row.lines
        ],
    }


def _catalog_map(db: Session) -> dict:
    return {
        r.id: {"name": r.name, "category": r.category, "minutes": r.minutes,
               "unit": r.unit, "note": r.note}
        for r in db.query(CatalogItem).all()
    }


@app.get("/api/estimator/catalog")
def est_catalog(x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    rows = (
        db.query(CatalogItem)
        .filter(CatalogItem.active.is_(True))
        .order_by(CatalogItem.sort, CatalogItem.name)
        .all()
    )
    return {"items": [_item_dict(r) for r in rows]}


@app.post("/api/estimator/catalog")
def est_catalog_add(body: CatalogItemIn, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    row = CatalogItem(sort=db.query(CatalogItem).count() + 1, active=True, **body.model_dump())
    db.add(row); db.commit(); db.refresh(row)
    return _item_dict(row)


@app.patch("/api/estimator/catalog/{item_id}")
def est_catalog_edit(item_id: str, body: CatalogItemIn, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    row = db.get(CatalogItem, item_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Catalog item not found.")
    for field, value in body.model_dump().items():
        setattr(row, field, value)
    db.commit(); db.refresh(row)
    return _item_dict(row)


@app.delete("/api/estimator/catalog/{item_id}")
def est_catalog_delete(item_id: str, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    row = db.get(CatalogItem, item_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Catalog item not found.")
    db.delete(row); db.commit()
    return {"ok": True}


@app.post("/api/estimator/catalog/reset")
def est_catalog_reset(x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    estimator.reset_to_defaults()
    return est_catalog(x_app_key=x_app_key, db=db)


@app.post("/api/estimator/compute")
def est_compute(body: ComputeIn, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    catalog = _catalog_map(db)
    lines = [estimator.LineInput(l.item_id, l.count, l.unit) for l in body.lines]
    return estimator.compute(catalog, lines, body.buffer_pct)


@app.get("/api/estimator/estimates")
def est_list(x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    rows = db.query(Estimate).order_by(Estimate.created_at.desc()).all()
    return {"estimates": [_estimate_dict(r) for r in rows]}


@app.get("/api/estimator/estimates/{estimate_id}")
def est_get(estimate_id: str, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    row = db.get(Estimate, estimate_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Estimate not found.")
    return _estimate_dict(row)


@app.post("/api/estimator/estimates")
def est_save(body: EstimateIn, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    catalog = _catalog_map(db)
    lines = [estimator.LineInput(l.item_id, l.count, l.unit) for l in body.lines]
    result = estimator.compute(catalog, lines, body.buffer_pct)

    est = Estimate(
        client_name=body.client_name or "Untitled",
        buffer_pct=body.buffer_pct,
        base_hours=result["base_hours"],
        buffer_hours=result["buffer_hours"],
        total_hours=result["total_hours"],
        recommended_tier=result["recommended_tier"],
        notes=body.notes,
    )
    for d in result["lines"]:
        est.lines.append(
            EstimateLine(
                item_name=d["name"], category=d["category"],
                minutes=catalog[d["item_id"]]["minutes"],
                count=d["count"], unit=d["unit"], monthly_hours=d["monthly_hours"],
            )
        )
    db.add(est); db.commit(); db.refresh(est)
    return _estimate_dict(est)


@app.delete("/api/estimator/estimates/{estimate_id}")
def est_delete(estimate_id: str, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    row = db.get(Estimate, estimate_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Estimate not found.")
    db.delete(row); db.commit()
    return {"ok": True}


@app.post("/api/estimator/draft")
def est_draft(body: DraftIn, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    """LLM pixie dust: a freeform client ask -> estimated recurring tasks, anchored
    to Sonya's catalog. Matched tasks reuse HER times (we override the LLM's echo
    from the DB); novel tasks come back flagged is_new for opt-in add-to-catalog."""
    _check_key(x_app_key)
    if not body.ask.strip():
        raise HTTPException(status_code=400, detail="Describe what the client wants first.")
    items = db.query(CatalogItem).filter(CatalogItem.active.is_(True)).all()
    catalog_min = [
        {"id": r.id, "name": r.name, "category": r.category, "note": r.note, "minutes": r.minutes}
        for r in items
    ]
    by_id = {r.id: r for r in items}
    result = llm.draft_scope(body.ask, catalog_min)

    tasks = []
    for t in result.get("tasks", []):
        cid = t.get("catalog_id")
        item = by_id.get(cid) if cid else None
        if item is not None:
            # Trust the catalog, not the LLM's echo, for a matched item's specs.
            tasks.append({
                "catalog_id": item.id, "name": item.name, "category": item.category,
                "minutes": item.minutes, "note": item.note,
                "count": t.get("count", 1), "unit": t.get("unit", "week"), "is_new": False,
            })
        else:
            tasks.append({
                "catalog_id": None, "name": t.get("name", "New task"),
                "category": t.get("category", "admin"), "minutes": int(t.get("minutes", 30)),
                "note": t.get("note", ""), "count": t.get("count", 1),
                "unit": t.get("unit", "week"), "is_new": True,
            })
    return {"tasks": tasks, "assumptions": result.get("assumptions", [])}


@app.get("/api/estimator/pricing")
def est_pricing(x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    _check_key(x_app_key)
    prices = {p.band: p.price for p in db.query(TierPrice).all()}
    return {"bands": estimator.TIER_BANDS, "prices": prices}


@app.put("/api/estimator/pricing")
def est_pricing_set(body: PricingIn, x_app_key: str | None = Header(default=None), db: Session = Depends(get_session)) -> dict:
    """Upsert tier prices. A price of 0 (or less) clears that band."""
    _check_key(x_app_key)
    for tp in body.prices:
        row = db.get(TierPrice, tp.band)
        if tp.price and tp.price > 0:
            if row is None:
                db.add(TierPrice(band=tp.band, price=tp.price))
            else:
                row.price = tp.price
        elif row is not None:
            db.delete(row)
    db.commit()
    return est_pricing(x_app_key=x_app_key, db=db)


# ---- static UI (mounted last so /api/* wins) ------------------------------
@app.get("/")
def index() -> HTMLResponse:
    with open(os.path.join(STATIC_DIR, "index.html")) as f:
        html = f.read()
    html = html.replace("{{BRAND}}", BRAND).replace("{{WORDMARK}}", _wordmark(BRAND))
    return HTMLResponse(html)


app.mount("/", StaticFiles(directory=STATIC_DIR), name="static")
