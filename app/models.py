"""ORM models for the Retainer Estimator.

  * CatalogItem — Sonya's editable "what I do and how long it takes" library
  * Estimate    — a saved scope for a prospective client

Estimate lines snapshot the item name/minutes at save time, so a saved scope
never shifts retroactively when Sonya later edits her catalog.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def _uid() -> str:
    return uuid.uuid4().hex[:12]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CatalogItem(Base):
    __tablename__ = "catalog_item"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uid)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(20), nullable=False)  # admin|ops|creative|comms
    minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    unit: Mapped[str] = mapped_column(String(10), nullable=False, default="week")  # week|month
    note: Mapped[str] = mapped_column(String(120), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)


class Estimate(Base):
    __tablename__ = "estimate"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uid)
    client_name: Mapped[str] = mapped_column(String(200), default="Untitled")
    buffer_pct: Mapped[float] = mapped_column(Float, default=20.0)
    base_hours: Mapped[float] = mapped_column(Float, default=0.0)
    buffer_hours: Mapped[float] = mapped_column(Float, default=0.0)
    total_hours: Mapped[float] = mapped_column(Float, default=0.0)
    recommended_tier: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[str] = mapped_column(String(1000), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_now)

    lines: Mapped[list["EstimateLine"]] = relationship(
        back_populates="estimate", cascade="all, delete-orphan"
    )


class EstimateLine(Base):
    __tablename__ = "estimate_line"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_uid)
    estimate_id: Mapped[str] = mapped_column(
        ForeignKey("estimate.id", ondelete="CASCADE"), nullable=False
    )
    item_name: Mapped[str] = mapped_column(String(200))   # snapshot
    category: Mapped[str] = mapped_column(String(20))      # snapshot
    minutes: Mapped[int] = mapped_column(Integer)          # snapshot
    count: Mapped[float] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String(10))
    monthly_hours: Mapped[float] = mapped_column(Float)

    estimate: Mapped["Estimate"] = relationship(back_populates="lines")


class TierPrice(Base):
    """Sonya's monthly package price for a given retainer tier (hours band).
    Used to price the proposal artifact. band is the hours band (e.g. 15)."""
    __tablename__ = "tier_price"

    band: Mapped[int] = mapped_column(Integer, primary_key=True)
    price: Mapped[float] = mapped_column(Float, default=0.0)
