"""Database engine + session — the app's FIRST owned data.

Architecture note: this app defers state to Moxie (system of record) for
everything Moxie understands — clients, projects, tasks, time. The Retainer
Estimator is the one exception: an *estimate* is forward-looking hypothetical
work that has no home in Moxie, so it lives here.

SQLite locally (zero setup), Postgres on Railway via DATABASE_URL.
"""
from __future__ import annotations

import os

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker


def _normalize(url: str) -> str:
    # Railway hands out "postgres://"; SQLAlchemy 2.x wants an explicit driver.
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


DATABASE_URL = _normalize(os.getenv("DATABASE_URL", "sqlite:///./solopreneur.db"))

_connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args=_connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def get_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
