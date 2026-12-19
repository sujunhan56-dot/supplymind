"""LLM provider abstraction.

No provider is required for core operation. Without an API key the
factory returns NullProvider and callers fall back to deterministic
behaviour. Keys are read from the environment, sent only in the
Authorization header, and never logged or returned.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol


class LLMError(RuntimeError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


class LLMUnavailable(LLMError):
    def __init__(self, detail: str = "LLM provider unavailable"):
        super().__init__("LLM_UNAVAILABLE", detail)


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
    or callables receiving (task, messages, schema_name)."""
    name = "mock"
    available = True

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

    def complete_structured(self, *, task, messages, schema_name):
        self.calls.append({"task": task, "messages": messages,
                           "schema_name": schema_name})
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
        return LLMResult(payload=item, provider=self.name, model=self.model,
                         usage={"prompt_tokens": 0, "completion_tokens": 0,
                                "estimated": True})


class OpenAICompatibleProvider:
    """Minimal OpenAI-compatible chat-completions client (stdlib only).

    Implemented for env-configured use; stage 3A does not claim a real
    model call was tested without a key.
    """
    name = "openai-compatible"
    available = True

    def __init__(self, *, api_key: str, base_url: str, model: str,
                 timeout_s: float = 15.0, max_retries: int = 2,
                 opener=None, sleep=time.sleep):
        if not api_key:
            raise ValueError("api_key is required")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._opener = opener or urllib.request.urlopen
        self._sleep = sleep

    def complete_structured(self, *, task, messages, schema_name):
        body = json.dumps({
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }).encode()
        last_error: Exception | None = None
        started = time.monotonic()
        for attempt in range(self.max_retries + 1):
            request = urllib.request.Request(
                f"{self.base_url}/chat/completions", data=body, method="POST",
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {self._api_key}"})
            try:
                with self._opener(request, timeout=self.timeout_s) as response:
                    raw = response.read().decode()
                data = json.loads(raw)
                content = data["choices"][0]["message"]["content"]
                payload = json.loads(content)
                if not isinstance(payload, dict):
                    raise LLMError("INVALID_OUTPUT", "模型输出不是 JSON 对象")
                return LLMResult(
                    payload=payload, provider=self.name, model=self.model,
                    usage=data.get("usage") or {},
                    latency_ms=(time.monotonic() - started) * 1000)
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code not in (429, 500, 502, 503, 504) \
                        or attempt >= self.max_retries:
                    raise LLMError(
                        "PROVIDER_HTTP_ERROR",
                        f"LLM provider HTTP {exc.code}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    raise LLMError("PROVIDER_NETWORK_ERROR",
                                   "LLM provider 网络或超时错误") from exc
            except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
                raise LLMError("INVALID_OUTPUT",
                               "LLM provider 返回结构不合法") from exc
            self._sleep(0.25 * (2 ** attempt))
        raise LLMError("PROVIDER_NETWORK_ERROR",
                       "LLM provider 调用失败") from last_error


def provider_from_env(env: dict | None = None) -> LLMProvider:
    env = os.environ if env is None else env
    api_key = (env.get("SUPPLYMIND_LLM_API_KEY") or "").strip()
    if not api_key:
        return NullProvider()
    return OpenAICompatibleProvider(
        api_key=api_key,
        base_url=env.get("SUPPLYMIND_LLM_BASE_URL",
                         "https://api.deepseek.com/v1"),
        model=env.get("SUPPLYMIND_LLM_MODEL", "deepseek-chat"),
        timeout_s=float(env.get("SUPPLYMIND_LLM_TIMEOUT_S", "15")))
