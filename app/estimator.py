"""Retainer Estimator — the deterministic engine + default catalog + seeding.

No LLM, no external calls. This is the single source of truth for how a
prospect's asks turn into monthly hours; the frontend never re-implements it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .db import SessionLocal
from .models import CatalogItem

# 52 weeks / 12 months — standard weekly->monthly multiplier.
WEEKS_PER_MONTH = 4.33

# Clean retainer bands. A buffered estimate rounds UP to the nearest band so
# Sonya always quotes a package she can live inside, never a raw fraction.
TIER_BANDS = [5, 10, 15, 20, 25, 30, 40, 50, 60, 80, 100]

CATEGORY_LABELS = {
    "admin": "Administrative",
    "ops": "Business Operations",
    "creative": "Creative + Design",
    "comms": "Meetings + Comms",
}


@dataclass
class LineInput:
    item_id: str
    count: float
    unit: str  # "week" | "month"


def monthly_minutes(minutes_each: int, count: float, unit: str) -> float:
    multiplier = WEEKS_PER_MONTH if unit == "week" else 1.0
    return minutes_each * count * multiplier


def recommend_tier(hours: float) -> int:
    for band in TIER_BANDS:
        if hours <= band:
            return band
    return math.ceil(hours / 20) * 20


def compute(catalog: dict, lines: list[LineInput], buffer_pct: float) -> dict:
    """catalog maps item_id -> {name, category, minutes, unit, note}."""
    by_category = {key: 0.0 for key in CATEGORY_LABELS}
    detail: list[dict] = []
    base_minutes = 0.0

    for line in lines:
        item = catalog.get(line.item_id)
        if item is None or line.count <= 0:
            continue
        mins = monthly_minutes(item["minutes"], line.count, line.unit)
        base_minutes += mins
        by_category[item["category"]] = by_category.get(item["category"], 0.0) + mins
        detail.append(
            {
                "item_id": line.item_id,
                "name": item["name"],
                "category": item["category"],
                "count": line.count,
                "unit": line.unit,
                "monthly_hours": round(mins / 60, 2),
            }
        )

    buffer_minutes = base_minutes * (buffer_pct / 100.0)
    total_minutes = base_minutes + buffer_minutes

    return {
        "buffer_pct": buffer_pct,
        "base_hours": round(base_minutes / 60, 2),
        "buffer_hours": round(buffer_minutes / 60, 2),
        "total_hours": round(total_minutes / 60, 2),
        "recommended_tier": recommend_tier(total_minutes / 60),
        "by_category": {
            key: round(mins / 60, 2) for key, mins in by_category.items() if mins > 0
        },
        "lines": detail,
    }


# --- default catalog (realistic VA estimates; Sonya overwrites in Build mode) ---
DEFAULT_CATALOG = [
    dict(id="a1", category="admin", name="Inbox triage / email management", minutes=30, unit="week", note="per session"),
    dict(id="a2", category="admin", name="Calendar + scheduling", minutes=15, unit="week", note="per meeting booked"),
    dict(id="a3", category="admin", name="Travel booking", minutes=45, unit="month", note="per trip"),
    dict(id="a4", category="admin", name="Data entry / list cleanup", minutes=25, unit="week", note="per batch"),
    dict(id="a5", category="admin", name="Expense reports", minutes=30, unit="month", note="per report"),
    dict(id="o1", category="ops", name="Invoicing / AR follow-up", minutes=20, unit="week", note="per invoice"),
    dict(id="o2", category="ops", name="Payroll run", minutes=60, unit="month", note="per run"),
    dict(id="o3", category="ops", name="CRM updates", minutes=30, unit="week", note="per session"),
    dict(id="o4", category="ops", name="Bookkeeping reconciliation", minutes=90, unit="week", note="per week"),
    dict(id="o5", category="ops", name="SOP / process documentation", minutes=90, unit="month", note="per SOP"),
    dict(id="o6", category="ops", name="Monthly reporting", minutes=120, unit="month", note="per report"),
    dict(id="c1", category="creative", name="Social post (write + schedule)", minutes=30, unit="week", note="per post"),
    dict(id="c2", category="creative", name="Social graphic (Canva)", minutes=45, unit="week", note="per graphic"),
    dict(id="c3", category="creative", name="Newsletter / email campaign", minutes=90, unit="month", note="per send"),
    dict(id="c4", category="creative", name="Blog post format + upload", minutes=45, unit="month", note="per post"),
    dict(id="c5", category="creative", name="Presentation / deck", minutes=120, unit="month", note="per deck"),
    dict(id="c6", category="creative", name="Light video edit", minutes=60, unit="month", note="per video"),
    dict(id="m1", category="comms", name="Client sync call", minutes=30, unit="week", note="per call"),
    dict(id="m2", category="comms", name="Async status updates", minutes=15, unit="week", note="per update"),
]


def seed_if_empty() -> None:
    """Populate the catalog on first boot only. Never clobbers edits."""
    db = SessionLocal()
    try:
        if db.query(CatalogItem).count() > 0:
            return
        for i, row in enumerate(DEFAULT_CATALOG):
            db.add(CatalogItem(sort=i, active=True, **row))
        db.commit()
    finally:
        db.close()


def reset_to_defaults() -> None:
    """Wipe the catalog and reseed — the Build-mode 'Reset' button."""
    db = SessionLocal()
    try:
        db.query(CatalogItem).delete()
        for i, row in enumerate(DEFAULT_CATALOG):
            db.add(CatalogItem(sort=i, active=True, **row))
        db.commit()
    finally:
        db.close()
