"""Stage 3D-A clarification session safety.

Covers: idempotency key bound to content hash (same key+content
replays first result without consuming a round, including after a
terminal state; same key+different content -> 409), optimistic-lock
conditional update under real file-SQLite concurrency (one winner,
one 409, rounds never exceed the cap), old-schema migration with
data preservation and repeat init, 128-bit session codes, actor
ownership consistency (not authentication), expiry, and the
single-process rate limiter. Mock/Null providers only; no real
model call is claimed.
"""
import datetime as dt
import sqlite3
import threading

import pytest
from sqlalchemy import inspect, select, text

from app.db import init_db, make_engine
from app.llm import (ClarificationConflict, ClarificationExpired,
                     MockProvider, NullProvider, answer_clarification,
                     get_clarification, start_clarification)
from app.models import ClarificationIdempotency, ClarificationSession
from app.ratelimit import SlidingWindowLimiter
from app.seed import seed


def _start(session, actor="planner"):
    return start_clarification(session, "供应商延期",
                               provider=NullProvider(), actor=actor)


def test_session_code_is_128_bit_random(session):
    started = _start(session)
    code = started["code"]
    assert code.startswith("CLR-")
    assert len(code) == 4 + 32  # secrets.token_hex(16) = 128 bit
    int(code[4:], 16)
    assert _start(session)["code"] != code


def test_idempotent_replay_same_key_same_content(session):
    started = _start(session)
    first = answer_clarification(
        session, started["code"], "还不确定", provider=NullProvider(),
        actor="planner", idempotency_key="k1")
    replay = answer_clarification(
        session, started["code"], "还不确定", provider=NullProvider(),
        actor="planner", idempotency_key="k1")
    assert replay == first
    row = session.scalar(select(ClarificationSession).where(
        ClarificationSession.code == started["code"]))
    assert row.answers_received == 1  # replay consumed no round
    assert session.scalar(select(ClarificationIdempotency)) is not None


def test_idempotency_key_different_content_conflicts(session):
    started = _start(session)
    answer_clarification(session, started["code"], "还不确定",
                         provider=NullProvider(), actor="planner",
                         idempotency_key="k1")
    with pytest.raises(ClarificationConflict):
        answer_clarification(session, started["code"], "延期14天",
                             provider=NullProvider(), actor="planner",
                             idempotency_key="k1")


def test_terminal_state_replay_returns_first_result(session):
    # Fixed semantics: replaying the answer that completed the
    # session returns that first result verbatim instead of the
    # terminal-state error a fresh answer would get.
    started = _start(session)
    first = answer_clarification(
        session, started["code"], "延期14天，订单WO-2027-001，物料M001",
        provider=NullProvider(),
        actor="planner", idempotency_key="done")
    assert first["status"] == "completed"
    replay = answer_clarification(
        session, started["code"], "延期14天，订单WO-2027-001，物料M001",
        provider=NullProvider(),
        actor="planner", idempotency_key="done")
    assert replay == first
    with pytest.raises(ValueError):
        answer_clarification(session, started["code"], "延期14天",
                             provider=NullProvider(), actor="planner")


def test_actor_mismatch_hidden_as_not_found(session):
    started = _start(session, actor="planner")
    with pytest.raises(LookupError):
        get_clarification(session, started["code"], actor="manager")
    with pytest.raises(LookupError):
        answer_clarification(session, started["code"], "延期14天",
                             provider=NullProvider(), actor="manager")
    assert get_clarification(
        session, started["code"], actor="planner")["code"] == \
        started["code"]


def test_expired_session_rejected(session):
    started = _start(session)
    row = session.scalar(select(ClarificationSession).where(
        ClarificationSession.code == started["code"]))
    row.expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(
        minutes=1)
    session.commit()
    with pytest.raises(ClarificationExpired):
        get_clarification(session, started["code"], actor="planner")
    with pytest.raises(ClarificationExpired):
        answer_clarification(session, started["code"], "延期14天",
                             provider=NullProvider(), actor="planner")


def test_version_increments_per_answer(session):
    started = _start(session)
    assert started["version"] == 0
    answered = answer_clarification(
        session, started["code"], "还不确定", provider=NullProvider(),
        actor="planner")
    assert answered["version"] == 1


class _BarrierProvider:
    """Both concurrent answers block inside extraction until both
    have read the same session version, forcing a real race."""
    name = "barrier-mock"
    model = "mock-model"
    available = True

    def __init__(self, barrier):
        self._barrier = barrier
        self._inner = MockProvider(responses_by_task={
            "extract_exception": {"exception_type": "供应商延期",
                                  "delay_days": 14,
                                  "order_code": "WO-2027-001",
                                  "material_code": "M001",
                                  "factory_code": "F-SH"}})

    def complete_structured(self, *, task, messages, schema_name):
        if task == "extract_exception":
            self._barrier.wait(timeout=10)
        return self._inner.complete_structured(
            task=task, messages=messages, schema_name=schema_name)


def test_concurrent_answers_one_wins_one_conflicts(tmp_path):
    # File-backed SQLite: real cross-connection contention, unlike
    # the in-memory StaticPool fixture.
    engine = make_engine(f"sqlite:///{tmp_path}/race.db")
    factory = init_db(engine)
    with factory() as s:
        seed(s)
        started = start_clarification(s, "供应商延期",
                                      provider=NullProvider(),
                                      actor="planner")
    barrier = threading.Barrier(2)
    outcomes = []

    def worker():
        with factory() as s:
            try:
                result = answer_clarification(
                    s, started["code"], "延期14天",
                    provider=_BarrierProvider(barrier), actor="planner")
                outcomes.append(("ok", result["answers_received"]))
            except ClarificationConflict:
                outcomes.append(("conflict", None))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(o[0] for o in outcomes) == ["conflict", "ok"]
    with factory() as s:
        row = s.scalar(select(ClarificationSession).where(
            ClarificationSession.code == started["code"]))
        assert row.answers_received == 1  # cap never bypassed
        assert row.version == 1
        assert row.status == "completed"


def _concurrent_answers(tmp_path, answers):
    """Two threads answer one session simultaneously.

    File-backed SQLite with an independent session/connection per
    thread; the barrier provider forces both threads past the
    snapshot read (same version, no idempotency record yet) before
    either can commit, so the race is deterministic, not sleep-based.
    ``answers`` is a list of (text, idempotency_key) pairs.
    Returns (outcomes, factory, code) where outcomes holds
    ("ok", payload) / ("conflict", None) per thread.
    """
    engine = make_engine(f"sqlite:///{tmp_path}/race.db")
    factory = init_db(engine)
    with factory() as s:
        seed(s)
        started = start_clarification(s, "供应商延期",
                                      provider=NullProvider(),
                                      actor="planner")
    barrier = threading.Barrier(len(answers))
    outcomes = []
    lock = threading.Lock()

    def worker(text, key):
        with factory() as s:  # independent connection per thread
            try:
                result = answer_clarification(
                    s, started["code"], text,
                    provider=_BarrierProvider(barrier), actor="planner",
                    idempotency_key=key)
                outcome = ("ok", result)
            except ClarificationConflict:
                outcome = ("conflict", None)
            with lock:
                outcomes.append(outcome)

    threads = [threading.Thread(target=worker, args=a) for a in answers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert all(not t.is_alive() for t in threads)
    return outcomes, factory, started["code"]


def _assert_single_round_and_record(factory, code):
    with factory() as s:
        row = s.scalar(select(ClarificationSession).where(
            ClarificationSession.code == code))
        assert row.answers_received == 1  # exactly one round consumed
        assert row.version == 1
        records = s.scalars(select(ClarificationIdempotency).where(
            ClarificationIdempotency.session_code == code)).all()
        assert len(records) == 1  # exactly one idempotency record
        return records[0]


def test_concurrent_same_key_same_content_both_replay(tmp_path):
    # Same session + same key + same content racing: both succeed
    # with identical results (loser replays the winner's stored
    # result), never a spurious 409, one round, one record.
    outcomes, factory, code = _concurrent_answers(
        tmp_path, [("延期14天", "race-k"), ("延期14天", "race-k")])
    assert [o[0] for o in outcomes] == ["ok", "ok"]
    assert outcomes[0][1] == outcomes[1][1]
    assert outcomes[0][1]["answers_received"] == 1
    record = _assert_single_round_and_record(factory, code)
    assert record.idempotency_key == "race-k"


def test_concurrent_same_key_different_content_one_conflicts(tmp_path):
    # Same session + same key + different content racing: exactly
    # one content claims the key, the other gets 409; never both
    # succeed, one round, one record.
    outcomes, factory, code = _concurrent_answers(
        tmp_path, [("延期14天", "race-k"), ("延期21天", "race-k")])
    assert sorted(o[0] for o in outcomes) == ["conflict", "ok"]
    record = _assert_single_round_and_record(factory, code)
    assert record.idempotency_key == "race-k"


def test_old_schema_migration_preserves_data(tmp_path):
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    # Pre-3D schema: clarification_sessions without
    # version/actor/expires_at, plans without stage-1 columns.
    conn.execute(
        "CREATE TABLE clarification_sessions ("
        "id INTEGER PRIMARY KEY, code VARCHAR(48) UNIQUE, "
        "status VARCHAR(32), answers_received INTEGER, "
        "max_rounds INTEGER, slots_json VARCHAR(8192), "
        "missing_json VARCHAR(2048), invalid_json VARCHAR(4096), "
        "known_context_json VARCHAR(4096), history_json VARCHAR(16384), "
        "question VARCHAR(1024), question_source VARCHAR(32), "
        "provider VARCHAR(64), model VARCHAR(128), "
        "prompt_version VARCHAR(64), created_at DATETIME, "
        "updated_at DATETIME)")
    conn.execute(
        "INSERT INTO clarification_sessions VALUES "
        "(1, 'CLR-OLDOLDOLD1', 'needs_clarification', 1, 2, '{}', "
        "'[\"delay_days\"]', '[]', '{}', '[]', '请补充', 'template', "
        "'null', '', 'clarification-v1', '2026-12-19 00:00:00', "
        "'2026-12-19 00:00:00')")
    conn.execute("CREATE TABLE plans (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    engine = make_engine(f"sqlite:///{db_path}")
    factory = init_db(engine)
    init_db(engine)  # repeat init must be a no-op, not an error
    cols = {c["name"] for c in inspect(engine).get_columns(
        "clarification_sessions")}
    assert {"version", "actor", "expires_at"} <= cols
    assert "clarification_idempotency" in \
        inspect(engine).get_table_names()
    with factory() as s:
        row = s.scalar(select(ClarificationSession).where(
            ClarificationSession.code == "CLR-OLDOLDOLD1"))
        assert row is not None  # old data preserved
        assert row.answers_received == 1
        assert (row.version or 0) == 0
        assert (row.actor or "") == ""
        # Legacy session (no actor, no expiry) still answerable.
        answered = answer_clarification(
            s, "CLR-OLDOLDOLD1", "延期14天", provider=NullProvider())
        assert answered["answers_received"] == 2


def test_rate_limiter_sliding_window():
    now = [1000.0]
    limiter = SlidingWindowLimiter(limit=3, window_seconds=60,
                                   clock=lambda: now[0])
    assert [limiter.allow("a") for _ in range(3)] == [True] * 3
    assert limiter.allow("a") is False
    assert limiter.allow("b") is True  # per-key isolation
    now[0] += 61
    assert limiter.allow("a") is True  # window slid past


def test_rate_limiter_expired_keys_are_swept():
    now = [1000.0]
    limiter = SlidingWindowLimiter(limit=3, window_seconds=60,
                                   clock=lambda: now[0])
    for i in range(50):  # many distinct client/actor keys
        assert limiter.allow(f"client-{i}") is True
    assert limiter.tracked_keys == 50
    # Still inside the window: a sweep must not drop active keys
    # or reset their counts.
    now[0] += 30
    assert limiter.allow("client-0") is True
    assert limiter.tracked_keys == 50
    # Past the window: the next allow() sweeps every expired key,
    # so inactive keys cannot accumulate without bound.
    now[0] += 61
    assert limiter.allow("fresh") is True
    assert limiter.tracked_keys == 1
    # Swept keys restart with a full allowance (same semantics as
    # a slid window), and repeated churn stays bounded.
    for cycle in range(5):
        for i in range(50):
            assert limiter.allow(f"churn-{cycle}-{i}") is True
        now[0] += 61
        assert limiter.allow("fresh") is True
        assert limiter.tracked_keys == 1


def test_clarification_api_idempotency_and_conflict():
    from fastapi.testclient import TestClient

    from app.main import app
    client = TestClient(app)
    actor = "planner-3da-test"
    started = client.post("/llm/clarification/start", json={
        "text": "供应商延期", "actor": actor})
    assert started.status_code == 200
    code = started.json()["code"]
    body = {"text": "还不确定", "actor": actor,
            "idempotency_key": "api-k1"}
    first = client.post(f"/llm/clarification/{code}/answer", json=body)
    replay = client.post(f"/llm/clarification/{code}/answer", json=body)
    assert first.status_code == replay.status_code == 200
    assert replay.json() == first.json()
    assert replay.json()["answers_received"] == 1
    conflict = client.post(f"/llm/clarification/{code}/answer", json={
        "text": "延期14天", "actor": actor,
        "idempotency_key": "api-k1"})
    assert conflict.status_code == 409
    wrong_actor = client.get(f"/llm/clarification/{code}",
                             params={"actor": "someone-else"})
    assert wrong_actor.status_code == 404


def test_clarification_api_rate_limited():
    from fastapi.testclient import TestClient

    from app.main import app
    client = TestClient(app)
    actor = "flood-3da-test"
    statuses = [
        client.post("/llm/clarification/start",
                    json={"text": "供应商延期", "actor": actor}
                    ).status_code
        for _ in range(11)]
    assert statuses[:10] == [200] * 10
    assert statuses[10] == 429
