# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exception retry classification, cancel tokens, and bounded drain helpers."""

from __future__ import annotations

import threading
import time
import weakref
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

TRANSIENT_HTTP_CODES: frozenset[int] = frozenset({408, 425, 429, 500, 502, 503, 504})

DEFAULT_RETRY_EXCLUDE_KINDS: frozenset[str] = frozenset(
    {
        "CompilationError",
        "ScopeViolation",
        "SurfaceViolation",
        "WorkingTimeoutError",
        "InvalidOperatorOutput",
        "InvalidEvaluationResult",
        "InfeasibleRequestError",
        "SecurityProbeError",
        "ProbeError",
        "StaleFenceError",
        "ValueError",
        "TypeError",
        "ConfigurationError",
        "BudgetExhausted",
    }
)

DEFAULT_RETRY_EXCLUDE_PHRASES: tuple[str, ...] = (
    "compilation failed",
    "working_limit",
    "scope violation",
    "surface violation",
    "infeasible",
    "security probe",
)


class InfeasibleRequestError(RuntimeError):
    """Raised immediately when physical capacity can never satisfy the request."""

    wait_reason = "infeasible"


class DeterministicFailureError(RuntimeError):
    """Marker exception for non-retryable deterministic failures."""


@dataclass(frozen=True)
class RetryDecision:
    """Outcome of classifying an exception or execution result for retry eligibility."""

    retryable: bool
    reason: str
    backoff_sec: float = 0.0
    is_rate_limit: bool = False


def _matches_excluded_phrase(text: str, phrases: Sequence[str]) -> bool:
    lowered = text.lower()
    return any(phrase in lowered for phrase in phrases)


class RetryPolicy:
    """Separates transient infrastructure failures from deterministic non-retryable errors."""

    def __init__(
        self,
        *,
        max_retries: int = 2,
        initial_delay_sec: float = 1.0,
        max_delay_sec: float = 30.0,
        retry_exclude_exceptions: tuple[type[BaseException], ...] = (
            InfeasibleRequestError,
            DeterministicFailureError,
            ValueError,
            TypeError,
        ),
        retry_exclude_kinds: frozenset[str] = DEFAULT_RETRY_EXCLUDE_KINDS,
        retry_exclude_phrases: tuple[str, ...] = DEFAULT_RETRY_EXCLUDE_PHRASES,
    ) -> None:
        self.max_retries = max_retries
        self.initial_delay_sec = initial_delay_sec
        self.max_delay_sec = max_delay_sec
        self.retry_exclude_exceptions = retry_exclude_exceptions
        self.retry_exclude_kinds = retry_exclude_kinds
        self.retry_exclude_phrases = retry_exclude_phrases

    def _backoff(self, attempt: int, *, wait_hint: float | None = None) -> float:
        computed = min(self.max_delay_sec, self.initial_delay_sec * (2 ** min(attempt, 16)))
        if wait_hint is not None and wait_hint > 0:
            return max(float(wait_hint), computed)
        return float(computed)

    def is_excluded_kind(self, failure_kind: str | None, reason: str | None = None) -> bool:
        if failure_kind and failure_kind in self.retry_exclude_kinds:
            return True
        if reason and _matches_excluded_phrase(reason, self.retry_exclude_phrases):
            return True
        return False

    def classify_exception(
        self,
        exc: BaseException,
        *,
        attempt: int = 0,
        status_code: int | None = None,
    ) -> RetryDecision:
        kind = type(exc).__name__
        message = str(exc)
        if isinstance(exc, self.retry_exclude_exceptions) or self.is_excluded_kind(kind, message):
            return RetryDecision(retryable=False, reason=f"excluded:{kind}")
        if attempt >= self.max_retries:
            return RetryDecision(retryable=False, reason="retry_exhausted")
        code = status_code if status_code is not None else getattr(exc, "status_code", None)
        if code in TRANSIENT_HTTP_CODES:
            wait = getattr(exc, "wait", None)
            return RetryDecision(
                retryable=True,
                reason=f"transient_http_{code}",
                backoff_sec=self._backoff(attempt, wait_hint=wait),
                is_rate_limit=(code == 429),
            )
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return RetryDecision(
                retryable=True,
                reason=f"transient_network:{kind}",
                backoff_sec=self._backoff(attempt),
            )
        if getattr(exc, "retryable", False):
            wait = getattr(exc, "wait", None)
            return RetryDecision(
                retryable=True,
                reason=f"retryable:{kind}",
                backoff_sec=self._backoff(attempt, wait_hint=wait),
                is_rate_limit=bool(getattr(exc, "rate_limited", False)),
            )
        return RetryDecision(retryable=False, reason=f"non_retryable:{kind}")

    def classify_result(self, result: Mapping[str, object], *, attempt: int = 0) -> RetryDecision:
        status = str(result.get("status") or "")
        if status == "completed":
            return RetryDecision(retryable=False, reason="completed")
        failure_kind = result.get("failure_kind")
        reason = str(result.get("reason") or status)
        if self.is_excluded_kind(str(failure_kind) if failure_kind else None, reason):
            return RetryDecision(retryable=False, reason=f"excluded:{failure_kind or status}")
        if result.get("fatal") or result.get("cancelled") or result.get("budget_exhausted"):
            return RetryDecision(retryable=False, reason="terminal_flag")
        if status in ("timeout", "timed_out") and "working_limit" in reason:
            return RetryDecision(retryable=False, reason="working_limit")
        if attempt >= self.max_retries:
            return RetryDecision(retryable=False, reason="retry_exhausted")
        http_status = result.get("http_status")
        if isinstance(http_status, int) and http_status in TRANSIENT_HTTP_CODES:
            wait = result.get("wait")
            hint = float(wait) if isinstance(wait, (int, float)) else None
            return RetryDecision(
                retryable=True,
                reason=f"transient_http_{http_status}",
                backoff_sec=self._backoff(attempt, wait_hint=hint),
                is_rate_limit=(http_status == 429),
            )
        if result.get("retryable"):
            wait = result.get("wait")
            hint = float(wait) if isinstance(wait, (int, float)) else None
            return RetryDecision(
                retryable=True,
                reason="retryable_result",
                backoff_sec=self._backoff(attempt, wait_hint=hint),
            )
        return RetryDecision(retryable=False, reason=f"non_retryable:{status}")


class CancelToken:
    """Thread-safe cooperative cancel token supporting parent propagation and bounded drain."""

    def __init__(self, *, parent: CancelToken | None = None) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._reason: str | None = None
        self._parent = parent
        self._children: weakref.WeakSet[CancelToken] = weakref.WeakSet()
        if parent is not None:
            parent.register_child(self)

    def register_child(self, child: CancelToken) -> None:
        with self._lock:
            if self._event.is_set():
                child.cancel(self._reason or "parent_cancelled")
            else:
                self._children.add(child)

    @property
    def is_cancelled(self) -> bool:
        if self._event.is_set():
            return True
        return self._parent is not None and self._parent.is_cancelled

    @property
    def reason(self) -> str | None:
        with self._lock:
            if self._reason is not None:
                return self._reason
        if self._parent is not None:
            return self._parent.reason
        return None

    def cancel(self, reason: str = "cancelled") -> bool:
        children: list[CancelToken]
        with self._lock:
            already = self._event.is_set()
            if not already:
                self._reason = reason
                self._event.set()
            children = list(self._children)
        for child in children:
            child.cancel(reason)
        return not already

    def sleep(self, seconds: float) -> bool:
        """Sleep up to ``seconds``, waking immediately on cancellation.

        Returns True if the sleep duration completed without cancellation.
        """
        if seconds <= 0:
            return not self.is_cancelled
        if self.is_cancelled:
            return False
        woke_by_cancel = self._event.wait(timeout=seconds)
        return not woke_by_cancel and not self.is_cancelled

    @staticmethod
    def bounded_drain(
        callbacks: Sequence[Callable[[float], object]],
        *,
        timeout_sec: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> tuple[bool, list[BaseException]]:
        """Run drain callbacks strictly within ``timeout_sec`` without hanging."""
        deadline = float(clock()) + max(0.0, timeout_sec)
        errors: list[BaseException] = []
        completed_all = True
        for callback in callbacks:
            remaining = deadline - float(clock())
            if remaining <= 0:
                completed_all = False
                break
            try:
                callback(remaining)
            except BaseException as exc:
                errors.append(exc)
        return completed_all, errors
