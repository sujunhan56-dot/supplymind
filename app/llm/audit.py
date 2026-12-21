"""Persistent LLM call audit (stage 3D-B audit-table sub-stage).

Policy (explicit, fail-closed):
- A ``reserved`` row per transport attempt is committed BEFORE the
  network call. If that write fails, AuditPersistenceError is
  raised and no model call is issued -- there is never a silent
  unrecorded model call.
- Settlement updates the row after the call. If that update fails,
  AuditPersistenceError is raised instead of pretending success;
  the row stays ``reserved`` (traceable, and its reserved cost
  keeps counting toward the daily cap).
- Budget rejections are recorded as attempt_no=0 rows (no network
  sent). If even that write fails, the rejection still stands (no
  call was made) and the in-memory record is flagged
  ``audit_status="rejection_unrecorded"`` -- not silent.
- Daily cost caps are enforced from this table: committed daily
  cost = sum over today's non-exempt reserved/success/error rows of
  coalesce(estimated_cost, reserved_cost). The check and the
  reservation insert happen in one write transaction, so the cap
  is persistent across restarts and shared by processes using the
  same database (SQLite serializes writers; this is not a claim of
  distributed consensus).
- No API key, prompt, raw user text or model response is stored.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
from decimal import Decimal

from sqlalchemy import select, text, update
from sqlalchemy.orm import sessionmaker

from ..models import LLMCallRecord
from .provider import LLMError

__all__ = ["AuditPersistenceError", "SqlAlchemyAuditSink",
           "sink_for_session", "startup_audit_recovery",
           "DEFAULT_RESERVED_TTL_S"]

logger = logging.getLogger(__name__)

# Well beyond the 60s total run deadline + 15s request timeout, so a
# startup scan never touches a reservation another live process may
# still settle normally.
DEFAULT_RESERVED_TTL_S = 300.0


class AuditPersistenceError(LLMError):
    """Audit write failure; never disguised as provider success."""

    def __init__(self, detail: str):
        super().__init__("AUDIT_PERSISTENCE_FAILED", detail)


def _utc_day() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def _row_values(record: dict, attempt_no: int) -> dict:
    return {
        "runtime_run_id": record["runtime_run_id"],
        "logical_call_id": record["logical_call_id"],
        "attempt_no": attempt_no,
        "operation": record.get("operation", ""),
        "repair": bool(record.get("repair")),
        "provider": record.get("provider", ""),
        "model": record.get("model", ""),
        "status": record.get("status", "reserved"),
        "network_sent": bool(record.get("network_sent")),
        "reserved_tokens": record.get("reserved_tokens", 0),
        "estimated_input_tokens": record.get("estimated_input_tokens", 0),
        "settled_tokens": record.get("settled_tokens"),
        "input_tokens": record.get("input_tokens"),
        "output_tokens": record.get("output_tokens"),
        "cached_tokens": record.get("cached_tokens"),
        "usage_source": record.get("usage_source", "unavailable"),
        "usage_available": bool(record.get("usage_available")),
        "usage_inconsistent": bool(record.get("usage_inconsistent")),
        "reserved_cost": record.get("reserved_cost"),
        "estimated_cost": record.get("estimated_cost"),
        "currency": record.get("currency"),
        "pricing_version": record.get("pricing_version"),
        "price_snapshot_json": json.dumps(
            record.get("price_snapshot"), ensure_ascii=False),
        "cost_complete": bool(record.get("cost_complete")),
        "cost_estimated": bool(record.get("cost_estimated")),
        "cached_pricing": record.get("cached_pricing"),
        "cost_exempt": bool(record.get("cost_exempt")),
        "outcome_unknown": bool(record.get("outcome_unknown")),
        "error_code": record.get("error_code"),
        "rejection_reason": record.get("rejection_reason"),
        "duration_ms": record.get("duration_ms"),
        "day_utc": _utc_day(),
    }


class SqlAlchemyAuditSink:
    """Audit sink writing llm_call_records via its own sessions.

    Uses a session factory (never the caller's business session),
    so audit commits cannot commit/roll back business state and a
    business rollback cannot erase the audit trail.
    """

    def __init__(self, session_factory, *, day_provider=None):
        self._factory = session_factory
        self._day = day_provider or _utc_day

    # -- daily ledger --------------------------------------------------
    def daily_committed(self, currency: str, *, session=None) -> Decimal:
        own = session is None
        session = session or self._factory()
        try:
            rows = session.scalars(select(LLMCallRecord).where(
                LLMCallRecord.day_utc == self._day(),
                LLMCallRecord.currency == currency,
                LLMCallRecord.cost_exempt.is_(False),
                LLMCallRecord.status.in_(
                    ("reserved", "success", "error", "unknown"))))
            total = Decimal(0)
            for row in rows:
                amount = row.estimated_cost or row.reserved_cost
                if amount is not None:
                    total += Decimal(amount)
            return total
        finally:
            if own:
                session.close()

    # -- lifecycle -----------------------------------------------------
    def begin_attempt(self, record: dict, attempt_no: int, *,
                      daily_cap: Decimal | None = None,
                      reserved_cost: Decimal | None = None,
                      currency: str | None = None) -> None:
        """Insert the reserved attempt row; enforce the persistent
        daily cap in the same write transaction.

        Raises BudgetExceeded (daily cap) or AuditPersistenceError.
        The caller must not issue the network call if this raises.
        """
        from .budget import BudgetExceeded  # avoid import cycle

        values = _row_values(record, attempt_no)
        values["day_utc"] = self._day()
        values["status"] = "reserved"
        values["network_sent"] = False  # until mark_sent, just before network
        try:
            with self._factory() as session:
                # Serialize writers so check+insert is atomic on
                # SQLite; harmless no-op semantics elsewhere.
                if session.bind is not None and \
                        session.bind.dialect.name == "sqlite":
                    session.execute(text("BEGIN IMMEDIATE"))
                if daily_cap is not None and reserved_cost is not None \
                        and not record.get("cost_exempt"):
                    committed = self.daily_committed(
                        currency, session=session)
                    if committed + reserved_cost > daily_cap:
                        session.rollback()
                        raise BudgetExceeded(
                            "daily_cost_limit",
                            "LLM 每日成本上限已达（持久化审计账本）")
                session.add(LLMCallRecord(**values))
                session.commit()
        except BudgetExceeded:
            raise
        except Exception as exc:
            raise AuditPersistenceError(
                f"LLM 审计预留写入失败，未发出模型调用: "
                f"{type(exc).__name__}") from exc

    def mark_sent(self, logical_call_id: str, attempt_no: int) -> None:
        """Record that the network request is about to be issued.

        Called immediately before the provider call; failure raises
        so the caller must not send an unrecorded request. This is
        what lets TTL recovery distinguish never-sent reservations
        (safe to release) from sent-but-unknown ones (never
        released, the provider may already have billed)."""
        try:
            with self._factory() as session:
                result = session.execute(
                    update(LLMCallRecord)
                    .where(LLMCallRecord.logical_call_id == logical_call_id,
                           LLMCallRecord.attempt_no == attempt_no,
                           LLMCallRecord.status == "reserved")
                    .values(network_sent=True,
                            network_sent_at=dt.datetime.now(
                                dt.timezone.utc).replace(tzinfo=None)))
                if result.rowcount == 0:
                    raise AuditPersistenceError(
                        "LLM 审计标记发送找不到预留记录")
                session.commit()
        except AuditPersistenceError:
            raise
        except Exception as exc:
            raise AuditPersistenceError(
                f"LLM 审计标记发送失败，未发出模型调用: "
                f"{type(exc).__name__}") from exc

    def finish_attempt(self, record: dict, attempt_no: int) -> None:
        """Settle one attempt row, idempotently.

        The transition is a conditional UPDATE guarded on
        status='reserved', so a duplicate settlement, or a race
        with TTL recovery, can produce only one effective state
        change; the loser is a no-op and never overwrites the
        first outcome or double-counts cost. Failure raises."""
        values = _row_values(record, attempt_no)
        values.pop("day_utc")  # keep reservation day for daily ledger
        values["finished_at"] = dt.datetime.now(
            dt.timezone.utc).replace(tzinfo=None)
        try:
            with self._factory() as session:
                result = session.execute(
                    update(LLMCallRecord)
                    .where(LLMCallRecord.logical_call_id
                           == record["logical_call_id"],
                           LLMCallRecord.attempt_no == attempt_no,
                           LLMCallRecord.status == "reserved")
                    .values(**values))
                if result.rowcount == 0:
                    exists = session.scalar(select(LLMCallRecord.id).where(
                        LLMCallRecord.logical_call_id
                        == record["logical_call_id"],
                        LLMCallRecord.attempt_no == attempt_no))
                    if exists is None:
                        raise AuditPersistenceError(
                            "LLM 审计结算找不到预留记录")
                    # Already terminal: idempotent no-op.
                session.commit()
        except AuditPersistenceError:
            raise
        except Exception as exc:
            raise AuditPersistenceError(
                f"LLM 审计结算写入失败，记录保持 reserved: "
                f"{type(exc).__name__}") from exc

    def recover_stale_reserved(self, *, ttl_s: float,
                               now: dt.datetime | None = None) -> dict:
        """Recover reservations stuck in ``reserved`` past TTL.

        Never-sent rows are released (no billing possible).
        Sent rows become ``unknown``: outcome and usage stay
        unknown (never zero), the reserved cost keeps counting
        toward the daily cap, and the row is retained -- a crash
        after sending may already have been billed, so deleting
        or releasing it would understate spend. Each transition
        is conditional on status='reserved', so repeated runs
        and races with normal settlement are idempotent."""
        now = now or dt.datetime.now(dt.timezone.utc)
        if now.tzinfo is not None:
            now = now.astimezone(dt.timezone.utc).replace(tzinfo=None)
        cutoff = now - dt.timedelta(seconds=ttl_s)
        released, unknown = [], []
        with self._factory() as session:
            stale = list(session.scalars(select(LLMCallRecord).where(
                LLMCallRecord.status == "reserved",
                LLMCallRecord.created_at <= cutoff)))
            for row in stale:
                if row.network_sent:
                    values = {
                        "status": "unknown", "outcome_unknown": True,
                        "usage_source": "unavailable",
                        "usage_available": False,
                        "estimated_cost": None, "cost_complete": False,
                        "input_tokens": None, "output_tokens": None,
                        "settled_tokens": row.reserved_tokens,
                        "recovery_reason": "reserved_ttl_sent_unknown",
                        "recovered_at": now, "finished_at": now}
                    bucket = unknown
                else:
                    values = {
                        "status": "released", "network_sent": False,
                        "settled_tokens": 0,
                        "rejection_reason": "reserved_ttl_not_sent",
                        "recovery_reason": "reserved_ttl_not_sent",
                        "recovered_at": now, "finished_at": now}
                    bucket = released
                result = session.execute(
                    update(LLMCallRecord)
                    .where(LLMCallRecord.id == row.id,
                           LLMCallRecord.status == "reserved")
                    .values(**values))
                if result.rowcount:
                    bucket.append(row.id)
            session.commit()
        return {"released_ids": released, "unknown_ids": unknown}

    def record_logical_rejection(self, logical_call_id: str,
                                 attempt_no: int, reason: str) -> None:
        """Persist a midway logical-call rejection reason.

        Reuses the existing ``rejection_reason`` column on the last
        settled attempt row (the logical call has no separate row):
        only that column changes -- status, settlement, reserved
        tokens/cost and every prior attempt stay exactly as settled,
        and no fake attempt row is created. Idempotent for the same
        reason; a different pre-existing reason is never overwritten.
        Failure raises AuditPersistenceError (never silent).
        """
        try:
            with self._factory() as session:
                result = session.execute(
                    update(LLMCallRecord)
                    .where(LLMCallRecord.logical_call_id
                           == logical_call_id,
                           LLMCallRecord.attempt_no == attempt_no,
                           LLMCallRecord.status == "error",
                           LLMCallRecord.rejection_reason.is_(None))
                    .values(rejection_reason=reason))
                if result.rowcount == 0:
                    existing = session.scalar(
                        select(LLMCallRecord.rejection_reason).where(
                            LLMCallRecord.logical_call_id
                            == logical_call_id,
                            LLMCallRecord.attempt_no == attempt_no))
                    if existing != reason:
                        raise AuditPersistenceError(
                            "LLM 审计拒绝原因持久化找不到已结算记录")
                session.commit()
        except AuditPersistenceError:
            raise
        except Exception as exc:
            raise AuditPersistenceError(
                f"LLM 审计拒绝原因持久化失败: "
                f"{type(exc).__name__}") from exc

    def record_rejection(self, record: dict) -> None:
        """Persist a budget rejection (attempt_no=0, nothing sent)."""
        values = _row_values(record, 0)
        values["day_utc"] = self._day()
        values["status"] = "rejected"
        values["network_sent"] = False
        with self._factory() as session:
            session.add(LLMCallRecord(**values))
            session.commit()


def sink_for_session(session) -> SqlAlchemyAuditSink:
    """Audit sink bound to the same engine as a business session."""
    return SqlAlchemyAuditSink(
        sessionmaker(bind=session.get_bind(), expire_on_commit=False))


def startup_audit_recovery(session_factory, *,
                           ttl_s: float | None = None) -> dict | None:
    """One idempotent stale-reserved scan at application startup.

    Minimal automatic trigger: no scheduler/external task system.
    Only rows older than the TTL are touched; sent-but-unknown rows
    become ``unknown`` and keep their reserved cost in the daily
    ledger (never released/deleted), never-sent rows are released.
    Transitions are conditional on status='reserved', so duplicate
    or concurrent startup scans (multi-process) cannot double-
    release or double-settle: exactly one transition wins.

    Failure is non-fatal by design: the deterministic core needs no
    LLM, and unrecovered rows stay ``reserved`` and keep counting
    toward the daily cap (conservative), so startup proceeds and
    the failure is logged, never silent. Returns the recovery
    result, or None if the scan failed / TTL config was invalid.
    """
    if ttl_s is None:
        raw = os.environ.get("SUPPLYMIND_LLM_RESERVED_TTL_S", "")
        try:
            ttl_s = float(raw) if raw else DEFAULT_RESERVED_TTL_S
        except ValueError:
            logger.warning(
                "SUPPLYMIND_LLM_RESERVED_TTL_S invalid (%r); "
                "startup audit recovery skipped, reserved rows "
                "keep counting toward the daily cap", raw)
            return None
    if ttl_s <= 0:
        logger.warning(
            "reserved TTL must be positive (got %r); startup audit "
            "recovery skipped", ttl_s)
        return None
    try:
        result = SqlAlchemyAuditSink(
            session_factory).recover_stale_reserved(ttl_s=ttl_s)
    except Exception as exc:
        logger.warning(
            "startup audit recovery failed (%s); service starts "
            "anyway, stale reserved rows remain reserved and keep "
            "counting toward the daily cap", type(exc).__name__)
        return None
    if result["released_ids"] or result["unknown_ids"]:
        logger.info(
            "startup audit recovery: released=%d unknown=%d",
            len(result["released_ids"]), len(result["unknown_ids"]))
    return result
