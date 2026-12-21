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
    # Idempotent add-column migration list: table -> {column: DDL type}.
    # create_all creates new tables (e.g. clarification_idempotency)
    # but never adds columns to existing ones, so pre-3D databases
    # need these ALTERs; safe to run repeatedly.
    add_columns = {
        "plans": {
            "exception_case_id": "INTEGER",
            "agent_run_id": "INTEGER",
        },
        "agent_runs": {
            "network_sent_at": "DATETIME",
            "recovery_reason": "VARCHAR(64)",
            "recovered_at": "DATETIME",
        },
        "llm_call_records": {
            "network_sent_at": "DATETIME",
            "recovery_reason": "VARCHAR(64)",
            "recovered_at": "DATETIME",
        },
        "execution_records": {
            "request_fingerprint": "VARCHAR(64)",
            "plan_version": "INTEGER",
        },
        "plan_generation_records": {
            "exception_case_id": "INTEGER",
        },
        "clarification_sessions": {
            "version": "INTEGER DEFAULT 0",
            "actor": "VARCHAR(64) DEFAULT ''",
            "expires_at": "DATETIME",
        },
    }
    # Generic safeguard: any other model column missing from an existing
    # table is added too, so a future model change cannot silently break
    # old databases (fresh-DB tests would never catch it). Only columns
    # SQLite can add to a populated table are auto-derived: nullable
    # ones, or ones with a scalar default. The explicit list above wins
    # where it specifies a default.
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if column.primary_key:
                continue
            if not column.nullable and column.default is None:
                continue
            ddl = column.type.compile(dialect=engine.dialect)
            if not column.nullable and column.default is not None \
                    and getattr(column.default, "is_scalar", False):
                ddl += f" DEFAULT {column.default.arg!r}"
            add_columns.setdefault(table.name, {}).setdefault(
                column.name, ddl)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        for table, columns in add_columns.items():
            if table not in tables:
                continue
            existing = {c["name"] for c in inspector.get_columns(table)}
            for col, ddl in columns.items():
                if col not in existing:
                    conn.execute(text(
                        f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
    return sessionmaker(bind=engine, expire_on_commit=False)
