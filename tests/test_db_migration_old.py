"""Old-database upgrade migration regression tests.

Fresh-database tests cannot catch a model column that was added without
a migration entry: create_all builds the full schema. These tests build
a database, populate it, strip the columns later stages added (the real
pre-upgrade shape), then run init_db and prove the columns come back,
the data survives, and ORM queries over the migrated tables work.
"""
from sqlalchemy import create_engine, inspect, select, text

from app.db import init_db
from app.models import AgentRun, ExceptionCase
from app.seed import seed

# Columns added after the tables first shipped, per table. plans'
# late columns are foreign keys (SQLite cannot DROP them to simulate
# the old shape; their migration is covered by test_decision).
LATE_COLUMNS = {
    "agent_runs": ["network_sent_at", "recovery_reason", "recovered_at"],
    "llm_call_records": ["network_sent_at", "recovery_reason",
                         "recovered_at"],
    "clarification_sessions": ["version", "actor", "expires_at"],
}


def _columns(engine, table):
    return {c["name"] for c in inspect(engine).get_columns(table)}


def _counts(engine):
    with engine.connect() as conn:
        return {
            t: conn.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
            for t in LATE_COLUMNS
        }


def test_old_db_missing_late_columns_upgrades_in_place(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    factory = init_db(engine)
    with factory() as session:
        seed(session)
        case = ExceptionCase(code="EXC-OLD-1", type="采购到货延迟")
        session.add(case)
        session.flush()
        session.add(AgentRun(code="AGT-OLD-1", exception_case_id=case.id,
                             status="DONE"))
        session.commit()
    before = _counts(engine)
    assert before["agent_runs"] >= 1

    # Roll the schema back to its pre-upgrade shape.
    with engine.begin() as conn:
        for table, columns in LATE_COLUMNS.items():
            for col in columns:
                conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {col}"))
    for table, columns in LATE_COLUMNS.items():
        assert not set(columns) & _columns(engine, table)

    factory = init_db(engine)  # the upgrade
    init_db(engine)  # repeat init is a no-op, not an error

    for table, columns in LATE_COLUMNS.items():
        assert set(columns) <= _columns(engine, table), table
    assert _counts(engine) == before  # no data lost or duplicated
    with factory() as session:
        run = session.scalar(
            select(AgentRun).where(AgentRun.code == "AGT-OLD-1"))
        assert run is not None and run.status == "DONE"
        assert run.network_sent_at is None
        assert run.recovery_reason is None
        assert run.recovered_at is None


def test_every_model_column_is_migratable(tmp_path):
    """Any column missing from an existing table must be re-added by
    init_db (nullable/defaulted ones generically), so the next model
    change cannot silently break old databases again."""
    from app.models import Base

    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    init_db(engine)
    dropped = {}
    with engine.begin() as conn:
        for table in Base.metadata.tables.values():
            for column in table.columns:
                if column.primary_key or column.unique:
                    continue
                if not column.nullable and column.default is None:
                    continue
                try:
                    conn.execute(text(
                        f"ALTER TABLE {table.name} "
                        f"DROP COLUMN {column.name}"))
                except Exception:
                    continue  # e.g. column participates in an index
                dropped.setdefault(table.name, []).append(column.name)
    assert dropped  # the simulation actually removed columns
    init_db(engine)
    for table, columns in dropped.items():
        assert set(columns) <= _columns(engine, table), table
