"""LLM provider abstraction.

No provider is required for core operation. Without an API key the
factory returns NullProvider and callers fall back to deterministic
behaviour. Keys are read from the environment, sent only in the
Authorization header, and never logged or returned.
"""
from __future__ import annotations

import datetime as dt
import errno
import json
import math
import os
import socket
import time
from email.utils import parsedate_to_datetime
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol


class LLMError(RuntimeError):
    """Structured provider error.

    Classification fields are controlled values only: they never carry
    a response body, prompt, API key, or other sensitive raw text.
    ``quota_status`` is ``exhausted`` only on an explicit provider
    quota/billing signal, ``rate_limited`` on an explicit rate-limit
    signal, and ``unknown`` otherwise (HTTP 429 alone proves neither).
    """

    def __init__(self, code: str, detail: str, *,
                 http_status: int | None = None,
                 retry_after_s: float | None = None,
                 error_kind: str | None = None,
                 quota_status: str = "unknown"):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status
        self.retry_after_s = retry_after_s
        self.error_kind = error_kind
        self.quota_status = quota_status


def parse_retry_after(value, *, now: dt.datetime | None = None) -> float | None:
    """Parse Retry-After as delay-seconds or HTTP-date.

    ``now`` is injectable for deterministic tests. Negative results
    clamp to zero; missing/illegal values return None.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        return max(0.0, seconds) if math.isfinite(seconds) else None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if when is None:
        return None
    current = now or dt.datetime.now(dt.timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    return max(0.0, (when - current).total_seconds())


_QUOTA_EXHAUSTED_SIGNALS = frozenset({
    "insufficient_quota", "quota_exceeded", "quota_exhausted",
    "billing_hard_limit_reached", "billing_limit_reached",
    "credit_balance_exhausted", "insufficient_credits",
    "insufficient_balance",
})
_RATE_LIMIT_SIGNALS = frozenset({
    "rate_limit_exceeded", "rate_limited", "too_many_requests",
    "requests_per_minute_exceeded", "tokens_per_minute_exceeded",
})
_ERROR_BODY_LIMIT_BYTES = 16 * 1024


def _quota_status_from_http_error(exc) -> str:
    """Extract only a controlled quota classification from <=16 KiB.

    The body itself is discarded. Only allow-listed code/type/status
    tokens can classify quota; arbitrary message text is not trusted
    or retained.
    """
    try:
        raw = exc.read(_ERROR_BODY_LIMIT_BYTES)
    except Exception:
        return "unknown"
    if not raw:
        return "unknown"
    try:
        data = json.loads(raw[:_ERROR_BODY_LIMIT_BYTES].decode(
            "utf-8", errors="ignore"))
    except (ValueError, TypeError):
        return "unknown"
    candidates = []
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            candidates.extend(error.get(k) for k in ("code", "type", "status"))
        candidates.extend(data.get(k) for k in ("code", "type", "status"))
    normalized = {
        str(v).strip().lower().replace("-", "_").replace(" ", "_")
        for v in candidates if isinstance(v, (str, int))}
    if normalized & _QUOTA_EXHAUSTED_SIGNALS:
        return "exhausted"
    if normalized & _RATE_LIMIT_SIGNALS:
        return "rate_limited"
    return "unknown"


def _is_timeout_error(exc: BaseException | None) -> bool:
    """Recognize timeouts, including urllib/socket wrappers.

    A generic URLError is *not* a timeout unless its reason/cause
    chain explicitly is one (or carries ETIMEDOUT).
    """
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (TimeoutError, socket.timeout)):
            return True
        if isinstance(current, OSError) and current.errno == errno.ETIMEDOUT:
            return True
        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException) and _is_timeout_error(reason):
            return True
        current = current.__cause__ or current.__context__
    return False


class LLMUnavailable(LLMError):
    def __init__(self, detail: str = "LLM provider unavailable"):
        super().__init__("LLM_UNAVAILABLE", detail, error_kind="unavailable")


@dataclass
class LLMResult:
    payload: dict
    provider: str
    model: str
    usage: dict = field(default_factory=dict)
    latency_ms: float = 0.0
    raw_status: str = "success"


class LLMProvider(Protocol):
    name: str
    model: str
    available: bool

    def complete_structured(self, *, task: str, messages: list[dict],
                            schema_name: str) -> LLMResult:
        ...


class NullProvider:
    """No-key provider: explicit unavailability, never fake output."""
    name = "null"
    model = ""
    available = False

    def complete_structured(self, *, task, messages, schema_name):
        raise LLMUnavailable("未配置 LLM API Key，使用确定性回退")


class MockProvider:
    """Scripted provider for CI. Responses may be dicts, exceptions,
    or callables receiving (task, messages, schema_name).

    Usage is a labelled local estimate (never zero-filled, never
    real billing data); Mock is exempt from real-cost limits only.
    """
    name = "mock"
    available = True
    cost_exempt = True

    def __init__(self, responses=None, *, model: str = "mock-model",
                 responses_by_task: dict | None = None):
        self._by_task = ({k: (list(v) if isinstance(v, list) else v)
                          for k, v in responses_by_task.items()}
                         if responses_by_task else None)
        if isinstance(responses, list):
            self._queue = list(responses)
        elif responses is None:
            self._queue = []
        else:
            self._queue = [responses]
        self.model = model
        self.calls: list[dict] = []

    def complete_structured(self, *, task, messages, schema_name,
                            max_output_tokens=None, timeout_s=None):
        self.calls.append({"task": task, "messages": messages,
                           "schema_name": schema_name,
                           "max_output_tokens": max_output_tokens,
                           "timeout_s": timeout_s})
        if self._by_task is not None:
            if task not in self._by_task:
                raise LLMError("MOCK_NO_RESPONSE", f"Mock 未配置任务: {task}")
            item = self._by_task[task]
            if isinstance(item, list):
                if not item:
                    raise LLMError("MOCK_NO_RESPONSE", f"Mock 响应已耗尽: {task}")
                item = item.pop(0)
        else:
            if not self._queue:
                raise LLMError("MOCK_NO_RESPONSE", "Mock 响应已耗尽")
            item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(task, messages, schema_name)
        if isinstance(item, LLMResult):
            return item
        if not isinstance(item, dict):
            raise LLMError("INVALID_OUTPUT", "Mock 输出不是 JSON 对象")
        from .usage import estimate_input_tokens
        prompt = estimate_input_tokens(messages, 0.6)
        completion = max(1, int(len(json.dumps(
            item, ensure_ascii=False)) * 0.6))
        return LLMResult(
            payload=item, provider=self.name, model=self.model,
            usage={"prompt_tokens": prompt,
                   "completion_tokens": completion,
                   "total_tokens": prompt + completion,
                   "estimated": True})


class OpenAICompatibleProvider:
    """Minimal OpenAI-compatible chat-completions client (stdlib only).

    Implemented for env-configured use; stage 3A does not claim a real
    model call was tested without a key.
    """
    name = "openai-compatible"
    available = True

    def __init__(self, *, api_key: str, base_url: str, model: str,
                 timeout_s: float = 15.0,
                 opener=None, now_fn=None):
        if not api_key:
            raise ValueError("api_key is required")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self._opener = opener or urllib.request.urlopen
        self._now_fn = now_fn or (
            lambda: dt.datetime.now(dt.timezone.utc))

    def complete_structured(self, *, task, messages, schema_name,
                            max_output_tokens=None, timeout_s=None):
        request_body = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        if max_output_tokens is not None:
            # Governance output cap is sent to the provider, not
            # merely checked locally.
            request_body["max_tokens"] = int(max_output_tokens)
        body = json.dumps(request_body).encode()
        effective_timeout = self.timeout_s if timeout_s is None \
            else min(self.timeout_s, timeout_s)
        started = time.monotonic()
        # Single-transport provider: exactly one HTTP request per call.
        # Retry decisions belong solely to the governance layer (step 2);
        # this provider only constructs, sends once, parses, classifies.
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self._api_key}"})
        try:
            with self._opener(request, timeout=effective_timeout) as response:
                raw = response.read().decode()
            data = json.loads(raw)
            content = data["choices"][0]["message"]["content"]
            payload = json.loads(content)
            if not isinstance(payload, dict):
                raise LLMError("INVALID_OUTPUT", "模型输出不是 JSON 对象",
                               error_kind="invalid_output")
            return LLMResult(
                payload=payload, provider=self.name, model=self.model,
                usage=data.get("usage") or {},
                latency_ms=(time.monotonic() - started) * 1000)
        except LLMError:
            raise
        except urllib.error.HTTPError as exc:
            headers = exc.headers or {}
            try:
                retry_after = headers.get("Retry-After")
            except AttributeError:
                retry_after = None
            raise LLMError(
                "PROVIDER_HTTP_ERROR",
                f"LLM provider HTTP {exc.code}",
                http_status=int(exc.code),
                retry_after_s=parse_retry_after(
                    retry_after, now=self._now_fn()),
                error_kind="http",
                quota_status=_quota_status_from_http_error(exc),
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if _is_timeout_error(exc):
                raise LLMError(
                    "PROVIDER_TIMEOUT", "LLM provider 请求超时",
                    error_kind="timeout") from exc
            raise LLMError(
                "PROVIDER_NETWORK_ERROR", "LLM provider 网络错误",
                error_kind="network") from exc
        except (KeyError, IndexError, TypeError,
                json.JSONDecodeError) as exc:
            raise LLMError("INVALID_OUTPUT",
                           "LLM provider 返回结构不合法",
                           error_kind="invalid_output") from exc


def provider_from_env(env: dict | None = None,
                      session_factory=None) -> LLMProvider:
    env = os.environ if env is None else env
    api_key = (env.get("SUPPLYMIND_LLM_API_KEY") or "").strip()
    if not api_key:
        return NullProvider()
    # Real-provider calls always go through the budget framework;
    # each factory call creates one run budget, so sharing the
    # returned provider shares the budget (decision suggestion +
    # explanation) while separate operations stay isolated.
    from .budget import BudgetPolicy, BudgetedProvider, RuntimeBudget
    policy = BudgetPolicy.from_env(env)
    inner = OpenAICompatibleProvider(
        api_key=api_key,
        base_url=env.get("SUPPLYMIND_LLM_BASE_URL",
                         "https://api.deepseek.com/v1"),
        model=env.get("SUPPLYMIND_LLM_MODEL", "deepseek-chat"),
        timeout_s=policy.request_timeout_s)
    audit_sink = None
    if session_factory is not None:
        # Persistent per-attempt audit + daily-cap ledger. Callers
        # with a DB session pass its factory; audit writes use
        # their own sessions, never the business transaction.
        from .audit import SqlAlchemyAuditSink
        audit_sink = SqlAlchemyAuditSink(session_factory)
    return BudgetedProvider(
        inner, budget=RuntimeBudget(policy, audit_sink=audit_sink))
