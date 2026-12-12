"""Bounded structured-output runtime shared by every LangChain model call.

One place owns: native tool calling with validated JSON fallback, retry with
exponential backoff + jitter + Retry-After, recoverable/permanent error
classification, cancellation, shared budget reservation and settlement, model
concurrency limits, and exact-input response caching (memory + SQLite).
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
from collections import OrderedDict
from hashlib import sha256
from types import SimpleNamespace
from typing import Callable, Optional

from config.settings import settings

# Bump when prompts change meaning so persisted responses are not replayed.
PROMPT_VERSION = "2026-12-12.2"


class AIBudgetExhausted(RuntimeError):
    """Raised before a request that would exceed a call/token/time budget."""


class ModelRequestCancelled(RuntimeError):
    """Raised when cancellation is observed before a model request starts."""


class ModelRequestFailed(RuntimeError):
    """Raised after bounded attempts fail; ``kind`` carries the classification."""

    def __init__(self, message: str, kind: str = "permanent"):
        super().__init__(message)
        self.kind = kind


def _status(exc: BaseException) -> Optional[int]:
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def retry_after_seconds(exc: BaseException) -> Optional[float]:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        value = headers.get("retry-after") or headers.get("Retry-After")
    except AttributeError:
        return None
    try:
        return max(0.0, float(value)) if value is not None else None
    except (TypeError, ValueError):
        return None


def classify_error(exc: BaseException) -> str:
    """Return budget, cancelled, rate_limit, transient, auth, invalid_output or permanent."""
    if isinstance(exc, AIBudgetExhausted):
        return "budget"
    if isinstance(exc, ModelRequestCancelled):
        return "cancelled"
    status = _status(exc)
    if status == 429:
        return "rate_limit"
    if status in (401, 403):
        return "auth"
    if status == 402:
        return "permanent"  # insufficient credits: retrying cannot help
    if status is not None and status >= 500:
        return "transient"
    name = type(exc).__name__.lower()
    if isinstance(exc, (TimeoutError, ConnectionError)) or any(
            part in name for part in ("timeout", "connection", "temporar", "remoteprotocol", "readerror")):
        return "transient"
    if "validation" in name or isinstance(exc, (ValueError, json.JSONDecodeError)):
        return "invalid_output"
    return "permanent"


def estimate_tokens(text: str) -> int:
    """Conservative character-based estimate used only when the provider omits usage."""
    return max(1, (len(text) + 3) // 4 + 160)


_semaphore_lock = threading.Lock()
_model_semaphore: Optional[threading.BoundedSemaphore] = None


def _semaphore() -> threading.BoundedSemaphore:
    global _model_semaphore
    with _semaphore_lock:
        if _model_semaphore is None:
            limit = max(1, int(getattr(settings.get_config(), "ai_max_concurrent_model_calls", 2)))
            _model_semaphore = threading.BoundedSemaphore(limit)
        return _model_semaphore


class InMemoryAIBudget:
    """Thread-safe global budget for searches without a persisted search id (MCP, tests)."""

    def __init__(self, max_tokens: int, max_calls: int, max_seconds: Optional[float] = None):
        self.max_tokens = max(0, int(max_tokens))
        self.max_calls = max(0, int(max_calls))
        self.deadline = time.monotonic() + max_seconds if max_seconds else None
        self._lock = threading.Lock()
        self._usage = {"calls": 0, "reserved_tokens": 0, "actual_tokens": 0, "cache_hits": 0,
                       "input_tokens": 0, "output_tokens": 0, "estimated_tokens": 0,
                       "retry_calls": 0, "fallback_calls": 0}

    def time_exceeded(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def reserve(self, tokens: int):
        tokens = max(1, int(tokens))
        with self._lock:
            if self.time_exceeded() or self._usage["calls"] >= self.max_calls or \
                    self._usage["reserved_tokens"] + self._usage["actual_tokens"] + tokens > self.max_tokens:
                return None
            self._usage["calls"] += 1
            self._usage["reserved_tokens"] += tokens
            return tokens

    def settle(self, reserved: int, actual: int, input_tokens: int = 0, output_tokens: int = 0,
               estimated: bool = False, retry: bool = False, fallback: bool = False):
        with self._lock:
            self._usage["reserved_tokens"] = max(0, self._usage["reserved_tokens"] - max(0, int(reserved or 0)))
            self._usage["actual_tokens"] += max(0, int(actual))
            self._usage["input_tokens"] += max(0, int(input_tokens))
            self._usage["output_tokens"] += max(0, int(output_tokens))
            if estimated:
                self._usage["estimated_tokens"] += max(0, int(actual))
            self._usage["retry_calls"] += int(bool(retry))
            self._usage["fallback_calls"] += int(bool(fallback))

    def record_cache_hit(self):
        with self._lock:
            self._usage["cache_hits"] += 1

    def usage(self) -> dict:
        with self._lock:
            return dict(self._usage)

    def exhausted(self) -> bool:
        usage = self.usage()
        return self.time_exceeded() or usage["calls"] >= self.max_calls or \
            usage["reserved_tokens"] + usage["actual_tokens"] >= self.max_tokens


def schema_version(schema) -> str:
    return sha256(json.dumps(schema.model_json_schema(), sort_keys=True).encode("utf-8")).hexdigest()[:12]


class StructuredInvoker:
    """Invoke a LangChain chat model and return a validated Pydantic object."""

    def __init__(self, model, memory=None, budget=None, cancelled: Optional[Callable[[], bool]] = None,
                 cache_limit: int = 128, max_attempts: Optional[int] = None,
                 base_delay: float = 0.5, max_delay: float = 8.0):
        self.model = model
        self.memory = memory
        self.budget = budget
        self.cancelled = cancelled or (lambda: False)
        self.cache = OrderedDict()
        self.cache_limit = cache_limit
        cfg = settings.get_config()
        self.max_attempts = max_attempts or max(1, int(getattr(cfg, "ai_model_max_attempts", 3)))
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.native_tools_supported: Optional[bool] = None
        self.recent_calls = 0
        self.recent_tokens = 0
        self.cache_hit = False
        self.cache_hits = 0
        self.last_error_kind: Optional[str] = None
        self.totals = {"calls": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
                       "estimated_tokens": 0, "retry_calls": 0, "fallback_calls": 0,
                       "persistent_cache_hits": 0}

    @staticmethod
    def output_reserve() -> int:
        return max(1, settings.get_config().ai_navigation_output_tokens)

    def cache_key(self, schema, prompt: str, scope: str = "") -> str:
        model_name = settings.get_config().openrouter_model
        material = "|".join((model_name, PROMPT_VERSION, schema.__name__, schema_version(schema), scope, prompt))
        return sha256(material.encode("utf-8")).hexdigest()

    def _remember(self, key, value):
        self.cache[key] = value
        self.cache.move_to_end(key)
        while len(self.cache) > self.cache_limit:
            self.cache.popitem(last=False)

    def forget_last(self):
        """Drop the last response from both caches (used when a decision was rejected)."""
        key = getattr(self, "last_key", None)
        if not key:
            return
        self.cache.pop(key, None)
        if self.memory and hasattr(self.memory, "delete_response"):
            self.memory.delete_response(key)

    def _cache_lookup(self, key, schema):
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        if self.memory:
            cached = self.memory.cached_response(key)
            if cached is not None:
                try:
                    parsed = schema.model_validate(cached)
                except Exception:
                    return None  # incompatible stored schema: ignore, never replay blindly
                value = (parsed, SimpleNamespace(usage_metadata={}))
                self._remember(key, value)
                self.totals["persistent_cache_hits"] += 1
                return value
        return None

    def invoke(self, schema, prompt: str, max_calls: Optional[int] = None, page_url: str = "",
               scope: str = "", cacheable: bool = True):
        key = self.cache_key(schema, prompt, scope)
        self.last_key = key
        self.recent_calls = 0
        self.recent_tokens = 0
        self.cache_hit = False
        self.last_error_kind = None
        if cacheable:
            cached = self._cache_lookup(key, schema)
            if cached is not None:
                self.cache_hit = True
                self.cache_hits += 1
                if self.budget:
                    self.budget.record_cache_hit()
                return cached
        call_limit = max_calls if max_calls is not None else self.max_attempts * 2
        if call_limit <= 0:
            self.last_error_kind = "budget"
            raise AIBudgetExhausted("Structured model request failed: model call budget exhausted")
        if self.model is None:
            self.last_error_kind = "permanent"
            raise ModelRequestFailed("Structured model request failed: no model configured", "permanent")
        last_error = None
        for attempt in range(self.max_attempts):
            if self.cancelled():
                self.last_error_kind = "cancelled"
                raise ModelRequestCancelled("Structured model request failed: cancelled")
            try:
                parsed, response = self._attempt(schema, prompt, call_limit, retry=attempt > 0)
            except (AIBudgetExhausted, ModelRequestCancelled) as exc:
                self.last_error_kind = classify_error(exc)
                raise
            except Exception as exc:
                last_error = exc
                kind = classify_error(exc)
                self.last_error_kind = kind
                if kind not in ("transient", "rate_limit") or attempt == self.max_attempts - 1 \
                        or self.recent_calls >= call_limit:
                    break
                delay = retry_after_seconds(exc)
                if delay is None:
                    delay = min(self.max_delay, self.base_delay * (2 ** attempt)) * (0.5 + random.random() / 2)
                self._sleep(min(delay, self.max_delay * 2))
                continue
            value = (parsed, response)
            if cacheable:
                self._remember(key, value)
                if self.memory:
                    self.memory.save_response(key, page_url, schema.__name__, parsed.model_dump())
            return value
        raise ModelRequestFailed("Structured model request failed", self.last_error_kind or "permanent") from last_error

    def _sleep(self, seconds: float):
        end = time.monotonic() + max(0.0, seconds)
        while not self.cancelled():
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.25, remaining))
        raise ModelRequestCancelled("Structured model request failed: cancelled during retry backoff")

    def _attempt(self, schema, prompt: str, call_limit: int, retry: bool):
        if self.native_tools_supported is not False:
            try:
                if self.recent_calls >= call_limit:
                    raise AIBudgetExhausted("Structured model request failed: model call budget exhausted")
                response = self._call(
                    lambda: self.model.bind_tools([schema], tool_choice="required").invoke(prompt),
                    prompt, schema, retry=retry)
                tool_calls = getattr(response, "tool_calls", None) or []
                if not tool_calls:
                    raise ValueError("Provider returned no structured tool call")
                self.native_tools_supported = True
                return schema.model_validate(tool_calls[0]["args"]), response
            except (AIBudgetExhausted, ModelRequestCancelled):
                raise
            except Exception as native_error:
                if classify_error(native_error) in ("transient", "rate_limit", "auth"):
                    raise
                if isinstance(native_error, (NotImplementedError, TypeError, AttributeError)):
                    # Capability missing locally; skip the native attempt next time.
                    self.native_tools_supported = False
        if self.recent_calls >= call_limit:
            raise AIBudgetExhausted("Structured model request failed: budget exhausted before JSON fallback")
        fallback_prompt = (prompt + "\nReturn only one JSON object matching this schema:\n" +
                           json.dumps(schema.model_json_schema(), ensure_ascii=False))
        response = self._call(lambda: self.model.invoke(fallback_prompt), fallback_prompt, schema,
                              retry=retry, fallback=True)
        content = getattr(response, "content", "")
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        content = str(content).strip()
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.I)
        if not content.startswith("{"):
            found = re.search(r"\{.*\}", content, re.S)
            content = found.group(0) if found else content
        try:
            return schema.model_validate_json(content), response
        except Exception as json_error:
            raise ValueError("Model lacks usable structured output support") from json_error

    def _call(self, invoke, prompt: str, schema, retry: bool = False, fallback: bool = False):
        reservation = None
        input_estimate = (len(prompt) + len(json.dumps(schema.model_json_schema(), ensure_ascii=False)) + 767) // 3 + 256
        if self.budget:
            if getattr(self.budget, "time_exceeded", lambda: False)():
                raise AIBudgetExhausted("Structured model request failed: search time limit reached")
            reservation = self.budget.reserve(input_estimate + self.output_reserve())
            if reservation is None:
                raise AIBudgetExhausted("Structured model request failed: global search AI budget exhausted")
        self.recent_calls += 1
        self.totals["calls"] += 1
        self.totals["retry_calls"] += int(retry)
        self.totals["fallback_calls"] += int(fallback)
        semaphore = _semaphore()
        acquired = False
        try:
            while not acquired:
                if self.cancelled():
                    raise ModelRequestCancelled("Structured model request failed: cancelled")
                acquired = semaphore.acquire(timeout=0.25)
            response = invoke()
        except BaseException as exc:
            if self.budget:
                # Local capability errors never reached the provider; others may have.
                charged = 0 if isinstance(exc, (NotImplementedError, TypeError, AttributeError,
                                                ModelRequestCancelled)) else estimate_tokens(prompt)
                self.budget.settle(reservation, charged, estimated=True, retry=retry, fallback=fallback)
            if not isinstance(exc, (NotImplementedError, TypeError, AttributeError, ModelRequestCancelled)):
                self.recent_tokens += estimate_tokens(prompt)
                self.totals["estimated_tokens"] += estimate_tokens(prompt)
                self.totals["total_tokens"] += estimate_tokens(prompt)
            raise
        finally:
            if acquired:
                semaphore.release()
        usage = getattr(response, "usage_metadata", None) or {}
        reported = int(usage.get("total_tokens", 0) or 0)
        input_tokens = int(usage.get("input_tokens", 0) or 0)
        output_tokens = int(usage.get("output_tokens", 0) or 0)
        estimated = not reported
        actual = reported or estimate_tokens(prompt)
        self.recent_tokens += actual
        self.totals["total_tokens"] += actual
        self.totals["input_tokens"] += input_tokens
        self.totals["output_tokens"] += output_tokens
        if estimated:
            self.totals["estimated_tokens"] += actual
        if self.budget:
            self.budget.settle(reservation, actual, input_tokens=input_tokens, output_tokens=output_tokens,
                               estimated=estimated, retry=retry, fallback=fallback)
        return response
