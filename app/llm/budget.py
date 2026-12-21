"""Unified LLM runtime budget framework (stage 3D-B-A).

Scope: budget policy/lifecycle, logical-call, transport-attempt and
repair counting, token reservation/settlement, usage normalization,
versioned pricing and per-run/daily cost budgets (3D-B-B), per-run
isolation and concurrent-reservation safety. Transport retries are
governed here (3B-D): the raw provider is single-transport and
BudgetedProvider owns the retry loop, so every real HTTP request
re-runs budget pre-check, atomic reservation and audit. The
persistent audit
table (llm_call_records) stores one row per transport attempt keyed
by runtime_run_id / logical_call_id / attempt_no; when an audit
sink is attached, the reserved row is committed before the network
call (fail-closed) and daily cost caps are enforced from the table
instead of the in-process ledger.

Semantics:
- One business operation = one RuntimeBudget. Decision suggestion and
  Pareto explanation share a budget by sharing one BudgetedProvider;
  each clarification answer operation builds its own budget (session
  totals are statistics only, never a shared mutable budget object).
- A schema-repair retry is a new logical call (repair=True) and is
  counted separately; an HTTP retry is another transport attempt
  under the same logical call (reserve_attempt).
- Tokens are reserved before the call (estimated input + maximum
  output) and settled afterwards from provider usage when available.
  Unknown usage settles at the reserved amount and is marked unknown,
  never zero. A timeout/unknown outcome never releases the
  reservation, because the request may already have been billed.
- The total deadline covers the whole business run: every check uses
  the same start instant, retries/repairs consume the same remaining
  time instead of restarting the clock.
- Budget rejection raises BudgetExceeded (an LLMError subclass with
  code BUDGET_EXCEEDED) before any network call, so existing
  deterministic fallbacks engage and rejection is never misreported
  as a provider/network error.
- Budget concurrency guarantees cover only threads sharing one
  RuntimeBudget instance inside a single process (the daily ledger
  likewise). Nothing here is cross-process or distributed budget
  control; multi-instance deployments enforce caps per instance.
"""
from __future__ import annotations

import logging
import math
import os
import random
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from .provider import LLMError, LLMResult, LLMUnavailable
from .usage import (CostEstimator, PricingConfig, estimate_input_tokens,
                    normalize_usage, pricing_from_env)

__all__ = ["BudgetExceeded", "BudgetPolicy", "BudgetedProvider",
           "CallRecord", "DailyCostLedger", "Reservation",
           "RuntimeBudget", "compute_retry_delay",
           "estimate_input_tokens", "governed_provider",
           "retry_decision"]

logger = logging.getLogger(__name__)


class BudgetExceeded(LLMError):
    """Budget/deadline rejection, raised before any network call."""

    def __init__(self, reason: str, detail: str):
        super().__init__("BUDGET_EXCEEDED", detail)
        self.reason = reason


_RETRYABLE_HTTP_STATUSES = frozenset((408, 500, 502, 503, 504))


def retry_decision(exc: LLMError) -> tuple[bool, bool, str]:
    """Classify one failed transport for unified retry governance.

    Returns (retryable, outcome_unknown, reason). Only structured
    fields are consulted (code/http_status/quota_status), never
    free-text detail. 429 quota exhausted never retries; 429
    rate_limited and 429 unknown (unrecognized provider semantics,
    bounded by retry/budget caps) may retry. 400/401/403/501 and
    every unlisted status do not retry. Timeout/network may retry
    under outcome_unknown conservative-reservation semantics.
    INVALID_OUTPUT is left to schema repair (a new logical call).
    """
    if exc.code in ("PROVIDER_TIMEOUT", "PROVIDER_NETWORK_ERROR"):
        return True, True, exc.code.lower()
    if exc.code != "PROVIDER_HTTP_ERROR" or exc.http_status is None:
        return False, False, "not_retryable"
    if exc.http_status == 429:
        if exc.quota_status == "exhausted":
            return False, False, "quota_exhausted"
        if exc.quota_status == "rate_limited":
            return True, False, "rate_limited"
        return True, False, "quota_unknown_bounded"
    if exc.http_status in _RETRYABLE_HTTP_STATUSES:
        return True, False, f"http_{exc.http_status}"
    return False, False, "not_retryable"


def compute_retry_delay(policy: "BudgetPolicy", retry_index: int,
                        retry_after_s: float | None = None,
                        rng=None) -> float:
    """Exponential backoff with full jitter; Retry-After wins.

    retry_index is 1 for the first retry. The result is never
    shortened below retry_after_s; the caller abandons the retry
    when the delay does not fit the remaining total deadline.
    rng(a, b) must return a value in [a, b] (random.uniform).
    """
    cap = min(policy.retry_max_delay_s,
              policy.retry_base_delay_s * (2 ** (retry_index - 1)))
    delay = (rng or random.uniform)(0.0, cap) if cap > 0 else 0.0
    if retry_after_s is not None:
        delay = max(delay, retry_after_s)
    return delay


@dataclass(frozen=True)
class BudgetPolicy:
    """Configurable per-run limits; defaults per approved design."""

    max_logical_calls: int = 4
    max_transport_attempts: int = 12
    max_repair_retries: int = 1
    max_tokens: int = 60_000
    max_output_tokens: int = 1_024
    total_timeout_s: float = 60.0
    request_timeout_s: float = 15.0
    token_estimate_factor: float = 0.6
    # Cost/daily caps default off (None). When enabled for a real
    # provider, unknown pricing rejects the call (fail-closed);
    # Mock is exempt from real-cost limits only.
    max_cost_per_run: float | None = None
    daily_cost_cap: float | None = None
    pricing: PricingConfig | None = None
    # Unified transport-retry governance (3B-D).
    # max_retries_per_logical_call=2 means at most THREE HTTP
    # transports per logical call (1 initial + 2 retries), still
    # bounded by max_transport_attempts/token/cost/daily caps.
    # 0 disables transport retry (pre-3B-D behaviour).
    max_retries_per_logical_call: int = 2
    retry_base_delay_s: float = 0.5
    retry_max_delay_s: float = 8.0

    def __post_init__(self):
        for name in ("max_logical_calls", "max_transport_attempts",
                     "max_repair_retries", "max_tokens",
                     "max_output_tokens",
                     "max_retries_per_logical_call"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) \
                    or value < 0:
                raise ValueError(f"BudgetPolicy.{name} 必须是非负整数")
        if self.max_logical_calls == 0 or self.max_tokens == 0 \
                or self.max_output_tokens == 0:
            raise ValueError("BudgetPolicy 调用/Token 上限必须为正")
        if self.max_transport_attempts < self.max_logical_calls:
            raise ValueError("传输尝试上限不能小于逻辑调用上限")
        if self.max_repair_retries > self.max_logical_calls:
            raise ValueError("修复重试上限不能超过逻辑调用上限")
        for name in ("total_timeout_s", "request_timeout_s",
                     "token_estimate_factor"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) \
                    or isinstance(value, bool) or value <= 0 \
                    or not math.isfinite(value):
                raise ValueError(f"BudgetPolicy.{name} 必须是正数")
        for name in ("max_cost_per_run", "daily_cost_cap"):
            value = getattr(self, name)
            if value is not None and (isinstance(value, bool)
                                      or not isinstance(value, (int, float))
                                      or value < 0
                                      or not math.isfinite(value)):
                raise ValueError(f"BudgetPolicy.{name} 不能为负数")
        if self.pricing is not None and not isinstance(
                self.pricing, PricingConfig):
            raise ValueError("BudgetPolicy.pricing 必须是 PricingConfig")
        for name in ("retry_base_delay_s", "retry_max_delay_s"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) \
                    or isinstance(value, bool) or value < 0 \
                    or not math.isfinite(value):
                raise ValueError(f"BudgetPolicy.{name} 不能为负数")

    @classmethod
    def from_env(cls, env: dict | None = None) -> "BudgetPolicy":
        env = os.environ if env is None else env
        prefix = "SUPPLYMIND_LLM_"

        def _int(name, default):
            raw = env.get(prefix + name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError:
                raise ValueError(
                    f"{prefix}{name} 不是合法整数: {raw!r}") from None

        def _float(name, default):
            raw = env.get(prefix + name)
            if raw is None or raw == "":
                return default
            try:
                return float(raw)
            except ValueError:
                raise ValueError(
                    f"{prefix}{name} 不是合法数字: {raw!r}") from None

        def _optional_float(name):
            raw = env.get(prefix + name)
            if raw is None or raw == "":
                return None
            return _float(name, None)

        defaults = cls()
        return cls(
            max_logical_calls=_int("MAX_CALLS_PER_RUN",
                                   defaults.max_logical_calls),
            max_transport_attempts=_int("MAX_ATTEMPTS_PER_RUN",
                                        defaults.max_transport_attempts),
            max_repair_retries=_int("MAX_REPAIR_RETRIES",
                                    defaults.max_repair_retries),
            max_tokens=_int("MAX_TOKENS_PER_RUN", defaults.max_tokens),
            max_output_tokens=_int("MAX_OUTPUT_TOKENS",
                                   defaults.max_output_tokens),
            total_timeout_s=_float("TOTAL_TIMEOUT_S",
                                   defaults.total_timeout_s),
            request_timeout_s=_float("TIMEOUT_S",
                                     defaults.request_timeout_s),
            token_estimate_factor=_float(
                "TOKEN_ESTIMATE_FACTOR", defaults.token_estimate_factor),
            max_cost_per_run=_optional_float("MAX_COST_PER_RUN"),
            daily_cost_cap=_optional_float("DAILY_COST_CAP"),
            pricing=pricing_from_env(env),
            max_retries_per_logical_call=_int(
                "MAX_RETRIES_PER_CALL",
                defaults.max_retries_per_logical_call),
            retry_base_delay_s=_float(
                "RETRY_BASE_DELAY_S", defaults.retry_base_delay_s),
            retry_max_delay_s=_float(
                "RETRY_MAX_DELAY_S", defaults.retry_max_delay_s))


@dataclass
class CallRecord:
    """Audit-ready logical-call record (persisted in a later stage)."""

    runtime_run_id: str
    logical_call_id: str
    operation: str
    repair: bool
    provider: str = ""
    model: str = ""
    status: str = "reserved"  # reserved|success|error|rejected|released
    attempts: int = 0
    reserved_tokens: int = 0
    estimated_input_tokens: int = 0
    settled_tokens: int | None = None
    usage_source: str = "unavailable"  # provider_reported|estimated|unavailable
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    usage_available: bool = False
    usage_inconsistent: bool = False
    reserved_cost: str | None = None
    estimated_cost: str | None = None  # None = unknown, never zero
    currency: str | None = None
    pricing_version: str | None = None
    price_snapshot: dict | None = None
    cost_complete: bool = False
    cost_estimated: bool = False
    cached_pricing: str | None = None
    cost_exempt: bool = False
    outcome_unknown: bool = False
    error_code: str | None = None
    rejection_reason: str | None = None
    started_offset_s: float = 0.0
    duration_ms: float | None = None
    network_sent: bool = False
    # not_configured|reserved|settled|settlement_failed|
    # rejection_recorded|rejection_unrecorded
    audit_status: str = "not_configured"

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class Reservation:
    record: CallRecord
    _settled: bool = field(default=False, repr=False)
    _reserved_cost: Decimal | None = field(default=None, repr=False)
    _daily_key: tuple | None = field(default=None, repr=False)
    _attempt_outcomes: dict = field(default_factory=dict, repr=False)
    _audit_finished: set = field(default_factory=set, repr=False)


class DailyCostLedger:
    """Single-process daily cost reservations (UTC day + currency).

    Not distributed: other processes/instances keep their own ledger,
    so a daily cap is per-instance until the audit-table stage.
    """

    def __init__(self, day_provider=None):
        self._day = day_provider or (
            lambda: datetime.now(timezone.utc).date().isoformat())
        self._lock = threading.Lock()
        self._committed: dict[tuple, Decimal] = {}

    def try_reserve(self, *, currency: str, amount: Decimal,
                    cap: Decimal) -> tuple | None:
        key = (self._day(), currency)
        with self._lock:
            # Prune past days so the ledger cannot grow unboundedly.
            today = key[0]
            for old in [k for k in self._committed if k[0] < today]:
                del self._committed[old]
            if self._committed.get(key, Decimal(0)) + amount > cap:
                return None
            self._committed[key] = self._committed.get(
                key, Decimal(0)) + amount
            return key

    def adjust(self, key: tuple | None, delta: Decimal) -> None:
        if key is None:
            return
        with self._lock:
            self._committed[key] = self._committed.get(
                key, Decimal(0)) + delta

    def committed(self, currency: str) -> Decimal:
        with self._lock:
            return self._committed.get(
                (self._day(), currency), Decimal(0))


_PROCESS_DAILY_LEDGER = DailyCostLedger()


class RuntimeBudget:
    """One business run's budget. Thread-safe; never global/shared
    across runs unless the caller deliberately shares the provider."""

    def __init__(self, policy: BudgetPolicy | None = None, *,
                 runtime_run_id: str | None = None,
                 operation: str = "",
                 clock=time.monotonic,
                 daily_ledger: DailyCostLedger | None = None,
                 audit_sink=None):
        self.policy = policy or BudgetPolicy()
        self.runtime_run_id = runtime_run_id or (
            "llm-" + secrets.token_hex(8))
        self.operation = operation
        self._clock = clock
        self._started = clock()
        self._lock = threading.Lock()
        self._logical_calls = 0
        self._repair_calls = 0
        self._attempts = 0
        self._tokens_committed = 0  # reserved-not-released + settled
        self._cost_committed = Decimal(0)
        self._daily_ledger = daily_ledger or _PROCESS_DAILY_LEDGER
        self.audit_sink = audit_sink
        self._records: list[CallRecord] = []
        self._rejections = 0

    # -- introspection -------------------------------------------------
    def elapsed_s(self) -> float:
        return max(0.0, self._clock() - self._started)

    def remaining_s(self) -> float:
        return self.policy.total_timeout_s - self.elapsed_s()

    def records(self) -> list[dict]:
        with self._lock:
            return [r.to_dict() for r in self._records]

    def summary(self) -> dict:
        with self._lock:
            records = list(self._records)
            return {
                "runtime_run_id": self.runtime_run_id,
                "operation": self.operation,
                "logical_calls": self._logical_calls,
                "repair_calls": self._repair_calls,
                "transport_attempts": self._attempts,
                "budget_rejections": self._rejections,
                "tokens_committed": self._tokens_committed,
                "tokens_remaining": max(
                    0, self.policy.max_tokens - self._tokens_committed),
                "unknown_usage_calls": sum(
                    1 for r in records
                    if r.status in ("success", "error")
                    and r.usage_source == "unavailable"),
                "outcome_unknown_calls": sum(
                    1 for r in records if r.outcome_unknown),
                "known_cost_total": str(sum(
                    (Decimal(r.estimated_cost) for r in records
                     if r.estimated_cost is not None), Decimal(0))),
                "unknown_cost_calls": sum(
                    1 for r in records
                    if r.status in ("success", "error")
                    and r.estimated_cost is None),
                "cost_committed": str(self._cost_committed),
                "cost_currency": (self.policy.pricing.currency
                                  if self.policy.pricing else None),
                "pricing_version": (
                    self.policy.pricing.pricing_version
                    if self.policy.pricing else None),
                "cost_data_complete": all(
                    r.cost_complete for r in records
                    if r.status in ("success", "error")),
                "elapsed_s": round(self.elapsed_s(), 3),
                "total_timeout_s": self.policy.total_timeout_s,
                "audit_configured": self.audit_sink is not None,
                "audit_incomplete_calls": sum(
                    1 for r in records
                    if r.audit_status in ("settlement_failed",
                                          "rejection_unrecorded")),
                "single_process": True,
            }

    # -- reservation ---------------------------------------------------
    def _reject(self, reason: str, detail: str,
                record: CallRecord | None = None):
        self._rejections += 1
        if record is not None:
            record.status = "rejected"
            record.rejection_reason = reason
            record.error_code = "BUDGET_EXCEEDED"
            record.network_sent = False
            self._records.append(record)
            if self.audit_sink is not None:
                try:
                    self.audit_sink.record_rejection(record.to_dict())
                    record.audit_status = "rejection_recorded"
                except Exception:
                    # No model call was made; the rejection stands
                    # and the gap is flagged, never silent.
                    record.audit_status = "rejection_unrecorded"
        raise BudgetExceeded(reason, detail)

    def reserve_logical_call(self, *, operation: str,
                             messages: list[dict],
                             repair: bool = False,
                             provider: str = "",
                             model: str = "",
                             cost_exempt: bool = False) -> Reservation:
        """Atomically check + reserve one logical call (incl. its
        first transport attempt and token reservation)."""
        estimated_input = estimate_input_tokens(
            messages, self.policy.token_estimate_factor)
        reserved_tokens = estimated_input + self.policy.max_output_tokens
        estimator = CostEstimator(self.policy.pricing)
        reserved_estimate = estimator.estimate(
            model=model, input_tokens=estimated_input,
            output_tokens=self.policy.max_output_tokens,
            usage_source="estimated")
        reserved_cost = reserved_estimate.amount
        record = CallRecord(
            runtime_run_id=self.runtime_run_id,
            logical_call_id="call-" + secrets.token_hex(8),
            operation=operation, repair=repair, provider=provider,
            model=model, reserved_tokens=reserved_tokens,
            estimated_input_tokens=estimated_input, attempts=1,
            reserved_cost=(str(reserved_cost)
                           if reserved_cost is not None else None),
            currency=reserved_estimate.currency,
            pricing_version=reserved_estimate.pricing_version,
            price_snapshot=reserved_estimate.price_snapshot,
            cost_exempt=cost_exempt,
            started_offset_s=round(self.elapsed_s(), 3))
        with self._lock:
            if self.remaining_s() <= 0:
                self._reject("total_timeout",
                             "LLM 业务运行总时限已耗尽，走确定性回退",
                             record)
            if self._logical_calls >= self.policy.max_logical_calls:
                self._reject("logical_call_limit",
                             "LLM 单次运行逻辑调用次数已达上限", record)
            if repair and self._repair_calls \
                    >= self.policy.max_repair_retries:
                self._reject("repair_limit",
                             "LLM Schema 修复重试次数已达上限", record)
            if self._attempts >= self.policy.max_transport_attempts:
                self._reject("attempt_limit",
                             "LLM 单次运行传输尝试次数已达上限", record)
            if self._tokens_committed + reserved_tokens \
                    > self.policy.max_tokens:
                self._reject("token_limit",
                             "LLM 单次运行 Token 预算不足", record)
            cost_cap = self.policy.max_cost_per_run
            daily_cap = self.policy.daily_cost_cap
            if not cost_exempt and (cost_cap is not None
                                    or daily_cap is not None):
                if reserved_cost is None:
                    self._reject(
                        "pricing_unknown",
                        "成本预算已开启但模型价格未知，拒绝真实调用",
                        record)
                if cost_cap is not None and self._cost_committed \
                        + reserved_cost > Decimal(str(cost_cap)):
                    self._reject("cost_limit",
                                 "LLM 单次运行成本预算不足", record)
            daily_key = None
            if not cost_exempt and daily_cap is not None \
                    and self.audit_sink is None:
                daily_key = self._daily_ledger.try_reserve(
                    currency=reserved_estimate.currency,
                    amount=reserved_cost,
                    cap=Decimal(str(daily_cap)))
                if daily_key is None:
                    self._reject("daily_cost_limit",
                                 "LLM 每日成本上限已达（单进程口径）",
                                 record)
            self._logical_calls += 1
            if repair:
                self._repair_calls += 1
            self._attempts += 1
            self._tokens_committed += reserved_tokens
            if reserved_cost is not None and not cost_exempt:
                self._cost_committed += reserved_cost
            self._records.append(record)
            if self.audit_sink is not None:
                # Fail-closed: reserved audit row (and persistent
                # daily-cap check) must commit before any network
                # call. On failure, roll back in-memory counters.
                try:
                    self.audit_sink.begin_attempt(
                        record.to_dict(), 1,
                        daily_cap=(Decimal(str(daily_cap))
                                   if daily_cap is not None
                                   and not cost_exempt else None),
                        reserved_cost=reserved_cost,
                        currency=reserved_estimate.currency)
                except BudgetExceeded:
                    self._rollback_reservation(record, reserved_tokens,
                                               reserved_cost, repair,
                                               daily_key)
                    record.status = "rejected"
                    record.rejection_reason = "daily_cost_limit"
                    record.error_code = "BUDGET_EXCEEDED"
                    record.network_sent = False
                    self._rejections += 1
                    try:
                        self.audit_sink.record_rejection(
                            record.to_dict())
                        record.audit_status = "rejection_recorded"
                    except Exception:
                        record.audit_status = "rejection_unrecorded"
                    raise
                except Exception:
                    self._rollback_reservation(record, reserved_tokens,
                                               reserved_cost, repair,
                                               daily_key)
                    record.status = "rejected"
                    record.rejection_reason = "audit_unavailable"
                    record.error_code = "AUDIT_PERSISTENCE_FAILED"
                    record.audit_status = "settlement_failed"
                    raise
                record.network_sent = False  # until mark_network_sent
                record.audit_status = "reserved"
        return Reservation(record=record,
                           _reserved_cost=reserved_cost,
                           _daily_key=daily_key)

    def _rollback_reservation(self, record, reserved_tokens,
                              reserved_cost, repair, daily_key):
        self._logical_calls -= 1
        if repair:
            self._repair_calls -= 1
        self._attempts -= 1
        self._tokens_committed -= reserved_tokens
        if reserved_cost is not None and not record.cost_exempt:
            self._cost_committed -= reserved_cost
            self._daily_ledger.adjust(daily_key, -reserved_cost)

    def mark_network_sent(self, reservation: Reservation) -> None:
        """Persist sent-state immediately before the network call.

        Failure raises and the caller must not send: TTL recovery
        relies on this flag to tell never-sent reservations (safe
        to release) from sent-but-unknown ones (never released)."""
        if self.audit_sink is not None and hasattr(
                self.audit_sink, "mark_sent"):
            self.audit_sink.mark_sent(
                reservation.record.logical_call_id,
                reservation.record.attempts)
        reservation.record.network_sent = True

    def _attempt_outcome(self, reservation, attempt_no):
        if attempt_no in reservation._attempt_outcomes:
            return reservation._attempt_outcomes[attempt_no]
        record = reservation.record
        if attempt_no < record.attempts:
            # Superseded attempt never explicitly settled: it was
            # sent (a retry followed) but its usage is unknown.
            # Never copy the final attempt's usage/cost onto it.
            outcome = record.to_dict()
            outcome.update(
                status="error", error_code="ATTEMPT_OUTCOME_UNKNOWN",
                outcome_unknown=True, network_sent=True,
                input_tokens=None, output_tokens=None,
                cached_tokens=None, usage_source="unavailable",
                usage_available=False, estimated_cost=None,
                cost_complete=False,
                settled_tokens=record.reserved_tokens)
            return outcome
        return record.to_dict()

    def _finish_audit(self, reservation: Reservation) -> None:
        """Persist settlement for EVERY attempt, each independently.

        Earlier attempts settle from their own recorded outcome
        (or unknown if never settled); only the final attempt
        carries the logical call's usage. Sink transitions are
        conditional/idempotent, so re-running cannot double-count.
        Failure raises instead of pretending success."""
        if self.audit_sink is None:
            return
        record = reservation.record
        first_error = None
        for attempt_no in range(1, record.attempts + 1):
            if attempt_no in reservation._audit_finished:
                continue
            try:
                self.audit_sink.finish_attempt(
                    self._attempt_outcome(reservation, attempt_no),
                    attempt_no)
                reservation._audit_finished.add(attempt_no)
            except Exception as exc:
                record.audit_status = "settlement_failed"
                first_error = first_error or exc
        if first_error is not None:
            raise first_error
        record.audit_status = "settled"

    def settle_attempt_error(self, reservation: Reservation,
                             attempt_no: int, *, error_code: str,
                             outcome_unknown: bool = True) -> bool:
        """Settle one transport attempt as failed/unknown.

        Usage and cost stay unknown (None, never zero, never the
        next attempt's usage); its reservation remains committed.
        Idempotent: a second settlement of the same attempt is a
        no-op returning False."""
        with self._lock:
            if attempt_no in reservation._attempt_outcomes:
                return False
            outcome = reservation.record.to_dict()
            outcome.update(
                status="error", error_code=error_code,
                outcome_unknown=outcome_unknown, network_sent=True,
                input_tokens=None, output_tokens=None,
                cached_tokens=None, usage_source="unavailable",
                usage_available=False, estimated_cost=None,
                cost_complete=False,
                settled_tokens=reservation.record.reserved_tokens)
            reservation._attempt_outcomes[attempt_no] = outcome
            if self.audit_sink is not None:
                try:
                    self.audit_sink.finish_attempt(outcome, attempt_no)
                    reservation._audit_finished.add(attempt_no)
                except Exception:
                    reservation.record.audit_status = \
                        "settlement_failed"
                    raise
            return True

    def reserve_attempt(self, reservation: Reservation) -> int:
        """Reserve one more transport attempt under a logical call.

        Every attempt independently re-runs the full pre-check --
        deadline, attempt/token/per-run-cost limits and the
        persistent daily cap (atomic check+insert in the audit
        sink) -- and reserves its own tokens/cost, because each
        real request can be billed separately. A rejection raises
        before any network call and creates no attempt row."""
        record = reservation.record
        reserved_tokens = record.reserved_tokens
        reserved_cost = reservation._reserved_cost
        with self._lock:
            if self.remaining_s() <= 0:
                self._reject("total_timeout",
                             "LLM 业务运行总时限已耗尽，走确定性回退")
            if self._attempts >= self.policy.max_transport_attempts:
                self._reject("attempt_limit",
                             "LLM 单次运行传输尝试次数已达上限")
            if self._tokens_committed + reserved_tokens \
                    > self.policy.max_tokens:
                self._reject("token_limit",
                             "LLM 单次运行 Token 预算不足")
            cost_cap = self.policy.max_cost_per_run
            daily_cap = self.policy.daily_cost_cap
            if not record.cost_exempt and (cost_cap is not None
                                           or daily_cap is not None):
                if reserved_cost is None:
                    self._reject(
                        "pricing_unknown",
                        "成本预算已开启但模型价格未知，拒绝真实调用")
                if cost_cap is not None and self._cost_committed \
                        + reserved_cost > Decimal(str(cost_cap)):
                    self._reject("cost_limit",
                                 "LLM 单次运行成本预算不足")
            attempt_no = record.attempts + 1
            daily_key = None
            if not record.cost_exempt and daily_cap is not None \
                    and self.audit_sink is None:
                daily_key = self._daily_ledger.try_reserve(
                    currency=record.currency, amount=reserved_cost,
                    cap=Decimal(str(daily_cap)))
                if daily_key is None:
                    self._reject("daily_cost_limit",
                                 "LLM 每日成本上限已达（单进程口径）")
            if self.audit_sink is not None:
                try:
                    self.audit_sink.begin_attempt(
                        record.to_dict(), attempt_no,
                        daily_cap=(Decimal(str(daily_cap))
                                   if daily_cap is not None
                                   and not record.cost_exempt else None),
                        reserved_cost=reserved_cost,
                        currency=record.currency)
                except BudgetExceeded:
                    self._rejections += 1
                    record.audit_status = "reserved"
                    raise
                except Exception:
                    record.audit_status = "settlement_failed"
                    raise
                record.audit_status = "reserved"
            if daily_key is not None:
                reservation._daily_key = daily_key
            self._attempts += 1
            record.attempts = attempt_no
            record.network_sent = False
            self._tokens_committed += reserved_tokens
            if reserved_cost is not None and not record.cost_exempt:
                self._cost_committed += reserved_cost
            return attempt_no

    # -- settlement ----------------------------------------------------
    def _apply_cost(self, reservation: Reservation, usage) -> None:
        """Book settled cost; unknown stays None and the reserved
        amount remains committed (never released as if free)."""
        record = reservation.record
        estimate = CostEstimator(self.policy.pricing).estimate(
            model=record.model, input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cached_tokens=usage.cached_tokens,
            usage_source=usage.source)
        record.estimated_cost = (str(estimate.amount)
                                 if estimate.amount is not None else None)
        record.currency = estimate.currency or record.currency
        record.pricing_version = (estimate.pricing_version
                                  or record.pricing_version)
        record.price_snapshot = (estimate.price_snapshot
                                 or record.price_snapshot)
        record.cost_complete = estimate.complete
        record.cost_estimated = estimate.estimated
        record.cached_pricing = estimate.cached_pricing
        if estimate.amount is not None \
                and reservation._reserved_cost is not None \
                and not record.cost_exempt:
            delta = estimate.amount - reservation._reserved_cost
            self._cost_committed += delta
            self._daily_ledger.adjust(reservation._daily_key, delta)

    def settle_success(self, reservation: Reservation,
                       usage: dict | None) -> None:
        """Settle from normalized usage; unknown usage keeps the full
        reservation committed and is marked unavailable, never zero."""
        with self._lock:
            if reservation._settled:
                return
            reservation._settled = True
            record = reservation.record
            record.status = "success"
            record.network_sent = True
            normalized = normalize_usage(usage)
            record.input_tokens = normalized.input_tokens
            record.output_tokens = normalized.output_tokens
            record.cached_tokens = normalized.cached_tokens
            record.usage_source = normalized.source
            record.usage_available = normalized.available
            record.usage_inconsistent = normalized.inconsistent
            if not normalized.available:
                record.settled_tokens = record.reserved_tokens
            else:
                record.settled_tokens = normalized.total_tokens
                # Actual may exceed the reservation (estimate error);
                # book the difference, never roll back a done call.
                self._tokens_committed += normalized.total_tokens \
                    - record.reserved_tokens
            self._apply_cost(reservation, normalized)

    def settle_error(self, reservation: Reservation, *,
                     error_code: str,
                     outcome_unknown: bool = False) -> None:
        """Provider/network failure: the reservation stays committed
        (usage unknown). Timeouts are outcome_unknown because the
        request may already have been processed and billed."""
        with self._lock:
            if reservation._settled:
                return
            reservation._settled = True
            record = reservation.record
            record.status = "error"
            record.network_sent = True
            record.error_code = error_code
            record.outcome_unknown = outcome_unknown
            record.settled_tokens = record.reserved_tokens
            record.usage_source = "unavailable"
            record.usage_available = False
            record.estimated_cost = None
            record.cost_complete = False

    def release(self, reservation: Reservation, *,
                reason: str = "not_sent") -> None:
        """Release only when the request definitely was not sent
        (e.g. provider unavailable before any network call)."""
        with self._lock:
            if reservation._settled:
                return
            reservation._settled = True
            record = reservation.record
            record.status = "released"
            record.network_sent = False
            record.rejection_reason = reason
            record.settled_tokens = 0
            self._tokens_committed -= record.reserved_tokens
            if reservation._reserved_cost is not None \
                    and not record.cost_exempt:
                self._cost_committed -= reservation._reserved_cost
                self._daily_ledger.adjust(
                    reservation._daily_key, -reservation._reserved_cost)
            self._logical_calls -= 1
            if record.repair:
                self._repair_calls -= 1
            self._attempts -= record.attempts


class BudgetedProvider:
    """Provider decorator enforcing a RuntimeBudget on every call.

    Business modules keep using the LLMProvider protocol; the repair
    marker is consumed here and never forwarded to the raw provider.
    max_output_tokens and the remaining-deadline timeout are passed
    through when the inner provider accepts them.

    Unified transport-retry governance (3B-D): the raw provider is
    single-transport; this loop is the only retry mechanism. Every
    real request re-runs reserve (attempt 1 via reserve_logical_call,
    later attempts via reserve_attempt), mark_network_sent, one
    transport, and independent settlement, so HTTP transports ==
    audit rows == reservations. Token semantics: record
    .reserved_tokens is the PER-ATTEMPT reservation (estimated input
    + max output, same amount each attempt); tokens_committed and
    each audit row accumulate per attempt. The logical record's
    settled_tokens is the sum over attempts (unknown attempts settle
    at their reservation, a successful final attempt at its actual
    usage) and is corrected only after audit rows are persisted, so
    a row never carries the logical total.
    """

    supports_repair_flag = True

    def __init__(self, inner, budget: RuntimeBudget | None = None,
                 policy: BudgetPolicy | None = None,
                 sleep=None, rng=None):
        self.inner = inner
        self.budget = budget or RuntimeBudget(policy)
        self.name = getattr(inner, "name", "unknown")
        self.model = getattr(inner, "model", "")
        self.available = bool(getattr(inner, "available", False))
        self._sleep = sleep or time.sleep
        self._rng = rng or random.uniform

    def _terminal(self, reservation, *, error_code: str,
                  outcome_unknown: bool,
                  rejection_reason: str | None = None) -> None:
        """Logical-call terminal settlement (existing state machine).

        Prior attempts already settled independently are skipped by
        _finish_audit; no new attempt row is created and no sent
        reservation is released. The logical settled_tokens sum is
        applied after audit persistence (see class docstring)."""
        self.budget.settle_error(
            reservation, error_code=error_code,
            outcome_unknown=outcome_unknown)
        if rejection_reason is not None:
            reservation.record.rejection_reason = rejection_reason
        self.budget._finish_audit(reservation)
        if rejection_reason is not None and \
                self.budget.audit_sink is not None and hasattr(
                    self.budget.audit_sink, "record_logical_rejection"):
            # Persist the midway rejection reason onto the logical
            # call's last settled attempt row (existing column, no
            # fake attempt row, prior settlement untouched) so it
            # survives restart; failure is explicit, never silent.
            try:
                self.budget.audit_sink.record_logical_rejection(
                    reservation.record.logical_call_id,
                    reservation.record.attempts, rejection_reason)
            except Exception:
                reservation.record.audit_status = "settlement_failed"
                raise
        self._logical_settled_correction(reservation)

    def _logical_settled_correction(self, reservation) -> None:
        record = reservation.record
        if record.attempts > 1 and record.settled_tokens is not None:
            # settle_success/settle_error wrote the final attempt's
            # amount; add each prior unknown attempt's reservation
            # exactly once (never reserved * attempts on top).
            record.settled_tokens += record.reserved_tokens * (
                record.attempts - 1)

    def complete_structured(self, *, task: str, messages: list[dict],
                            schema_name: str,
                            repair: bool = False) -> LLMResult:
        if not self.available:
            raise LLMUnavailable("LLM provider unavailable")
        cost_exempt = bool(getattr(self.inner, "cost_exempt", False)
                           or self.name == "mock")
        reservation = self.budget.reserve_logical_call(
            operation=task, messages=messages, repair=repair,
            provider=self.name, model=self.model,
            cost_exempt=cost_exempt)
        started = time.monotonic()
        # Only pass governance parameters the inner provider accepts,
        # so scripted/fake providers keep the original signature.
        import inspect
        params = inspect.signature(
            self.inner.complete_structured).parameters
        accepts_kwargs = any(
            p.kind is inspect.Parameter.VAR_KEYWORD
            for p in params.values())
        policy = self.budget.policy
        attempt_no = 1
        while True:
            # Final pre-send deadline check: reservation/audit work
            # itself consumes the shared deadline. Never send (or
            # inflate a non-positive remaining budget to a floor
            # timeout) once it is exhausted.
            remaining = self.budget.remaining_s()
            if remaining <= 0:
                reservation.record.duration_ms = round(
                    (time.monotonic() - started) * 1000, 3)
                if attempt_no == 1:
                    # Definitely not sent: release this logical
                    # call's reservation and persist released audit.
                    self.budget.release(
                        reservation, reason="total_timeout")
                    self.budget._finish_audit(reservation)
                # Attempt >= 2: current row is reserved but unsent;
                # release() would free prior sent reservations, so
                # leave it reserved/network_sent=False for TTL
                # recovery (scheme A), prior settlements untouched.
                raise BudgetExceeded(
                    "total_timeout",
                    "LLM 业务运行总时限已耗尽，走确定性回退")
            kwargs = {}
            if accepts_kwargs or "max_output_tokens" in params:
                kwargs["max_output_tokens"] = policy.max_output_tokens
            if accepts_kwargs or "timeout_s" in params:
                kwargs["timeout_s"] = min(
                    policy.request_timeout_s, remaining)
            try:
                self.budget.mark_network_sent(reservation)
            except Exception:
                # Scheme A (approved): audit cannot record the send,
                # so do not send at all and stop. The unsent row
                # stays reserved/network_sent=False for startup TTL
                # recovery; prior sent attempts keep their settled
                # conservative reservations (never released here).
                reservation.record.audit_status = "settlement_failed"
                reservation.record.duration_ms = round(
                    (time.monotonic() - started) * 1000, 3)
                raise
            remaining = self.budget.remaining_s()
            if remaining <= 0:
                # Marking consumed the last of the deadline: do not
                # start HTTP. Row is reserved/network_sent=True, so
                # TTL recovery conservatively turns it unknown and
                # never releases a possibly-sent reservation.
                reservation.record.duration_ms = round(
                    (time.monotonic() - started) * 1000, 3)
                raise BudgetExceeded(
                    "total_timeout",
                    "LLM 业务运行总时限已耗尽，走确定性回退")
            if "timeout_s" in kwargs:
                kwargs["timeout_s"] = min(
                    policy.request_timeout_s, remaining)
            try:
                result = self.inner.complete_structured(
                    task=task, messages=messages,
                    schema_name=schema_name, **kwargs)
            except LLMUnavailable as exc:
                reservation.record.duration_ms = round(
                    (time.monotonic() - started) * 1000, 3)
                if attempt_no == 1:
                    self.budget.release(
                        reservation, reason="provider_unavailable")
                    self.budget._finish_audit(reservation)
                    raise
                # Attempt >= 2: the existing interface cannot cleanly
                # express prior-sent + current-unsent. release()
                # would free prior conservative reservations, and
                # settle_attempt_error/settle_error would falsely
                # mark this unsent attempt network_sent=True. Same
                # scheme-A semantics as mark failure: stop, keep
                # prior settlements, leave the row reserved for TTL
                # recovery (it was already marked network_sent
                # before the call, so recovery conservatively turns
                # it unknown, never releases it). Known limitation.
                raise
            except LLMError as exc:
                retryable, outcome_unknown, reason = retry_decision(exc)
                retries_used = attempt_no - 1
                if not retryable or retries_used >= \
                        policy.max_retries_per_logical_call:
                    reservation.record.duration_ms = round(
                        (time.monotonic() - started) * 1000, 3)
                    self._terminal(
                        reservation, error_code=exc.code,
                        outcome_unknown=outcome_unknown)
                    raise
                # Settle this attempt independently and immediately.
                # Audit settlement failure raises here: no retry, no
                # second request; the sent row stays reserved for
                # TTL recovery to unknown.
                self.budget.settle_attempt_error(
                    reservation, attempt_no, error_code=exc.code,
                    outcome_unknown=outcome_unknown)
                delay = compute_retry_delay(
                    policy, retries_used + 1,
                    retry_after_s=exc.retry_after_s, rng=self._rng)
                if delay >= self.budget.remaining_s():
                    # Retry-After is never shortened; if the wait
                    # does not fit the remaining total deadline,
                    # stop without sleeping/reserving/sending and
                    # surface the original provider error.
                    reservation.record.duration_ms = round(
                        (time.monotonic() - started) * 1000, 3)
                    self._terminal(
                        reservation, error_code=exc.code,
                        outcome_unknown=outcome_unknown,
                        rejection_reason="retry_delay_exceeds_deadline")
                    raise
                if reason == "quota_unknown_bounded":
                    # Bounded attempt under unrecognized provider
                    # rate-limit semantics (429 without a controlled
                    # quota signal). No prompt/key/body is logged.
                    logger.warning(
                        "429 quota_status=unknown: bounded retry "
                        "attempt %d/%d under unrecognized provider "
                        "rate-limit semantics",
                        attempt_no + 1,
                        policy.max_retries_per_logical_call + 1)
                self._sleep(delay)
                try:
                    attempt_no = self.budget.reserve_attempt(
                        reservation)
                except BudgetExceeded as budget_exc:
                    # Midway rejection: prior attempts stay settled,
                    # no new row, no request, sent reservations are
                    # not released; logical call ends in error and
                    # the caller sees BudgetExceeded.
                    reservation.record.duration_ms = round(
                        (time.monotonic() - started) * 1000, 3)
                    self._terminal(
                        reservation, error_code=exc.code,
                        outcome_unknown=outcome_unknown,
                        rejection_reason=budget_exc.reason)
                    raise budget_exc
                except Exception:
                    # Audit write failure reserving the next attempt:
                    # no request is sent; end the logical call on
                    # the last provider error, then surface it.
                    reservation.record.duration_ms = round(
                        (time.monotonic() - started) * 1000, 3)
                    self._terminal(
                        reservation, error_code=exc.code,
                        outcome_unknown=outcome_unknown)
                    raise
                continue
            except Exception as exc:  # never swallow; book as unknown
                reservation.record.duration_ms = round(
                    (time.monotonic() - started) * 1000, 3)
                self._terminal(
                    reservation, error_code=type(exc).__name__,
                    outcome_unknown=True)
                raise
            reservation.record.duration_ms = round(
                (time.monotonic() - started) * 1000, 3)
            self.budget.settle_success(reservation, result.usage)
            # Audit settlement failure raises AuditPersistenceError
            # instead of disguising the outcome; the reserved row
            # remains traceable in the audit table.
            self.budget._finish_audit(reservation)
            self._logical_settled_correction(reservation)
            if self.budget.remaining_s() <= 0:
                # Late success: usage/audit above are settled
                # truthfully, but the result arrived after the
                # shared deadline and must not drive the business
                # path; caller falls back deterministically. No
                # extra attempt is created and nothing is released.
                raise BudgetExceeded(
                    "total_timeout",
                    "LLM 响应在业务运行总时限后返回，走确定性回退")
            return result


def governed_provider(provider, budget: RuntimeBudget | None = None,
                      policy: BudgetPolicy | None = None,
                      audit_sink=None, sleep=None, rng=None):
    """Wrap a provider once; re-wrapping returns the same object so
    a shared budget is never silently split."""
    if isinstance(provider, BudgetedProvider):
        return provider
    if budget is None and audit_sink is not None:
        budget = RuntimeBudget(policy, audit_sink=audit_sink)
    return BudgetedProvider(provider, budget=budget, policy=policy,
                            sleep=sleep, rng=rng)
