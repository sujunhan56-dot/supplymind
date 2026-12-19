"""Database setup. SQLite by default; override with SUPPLYMIND_DATABASE_URL."""
from __future__ import annotations

import os

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from .models import Base

DEFAULT_URL = "sqlite:///./supplymind.db"


def make_engine(url: str | None = None):
    url = url or os.environ.get("SUPPLYMIND_DATABASE_URL", DEFAULT_URL)
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    kwargs = {}
    if ":memory:" in url:  # one shared connection, else each session sees an empty DB
        kwargs["poolclass"] = StaticPool
    return create_engine(url, connect_args=connect_args, **kwargs)


def init_db(engine) -> sessionmaker:
    Base.metadata.create_all(engine)
    # Idempotent column migration for pre-stage-1 databases: create_all
    # creates new tables but never adds columns to existing ones.
    inspector = inspect(engine)
    if "plans" in inspector.get_table_names():
        cols = {c["name"] for c in inspector.get_columns("plans")}
        with engine.begin() as conn:
            for col in ("exception_case_id", "agent_run_id"):
                if col not in cols:
                    conn.execute(text(
                        f"ALTER TABLE plans ADD COLUMN {col} INTEGER"))
    return sessionmaker(bind=engine, expire_on_commit=False)
