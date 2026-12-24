# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Judge clients, error types and token accounting. Stdlib only.

Clients implement ``complete(messages, timeout) -> (text, attempt_usage)`` and raise
``JudgeTimeout`` on timeout. ``attempt_usage`` holds int counts or ``"unknown"``.

Accounting (design D-13, fixes prototype bug B1): an attempt whose count is unknown only
increments ``n_unknown``; known counts from other attempts are still summed, never zeroed.
"""

import json
import os
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

DEFAULT_MAX_TOKENS = 32000  # B4: reasoning judges spend most of the budget before answering (E1)
UNKNOWN = "unknown"
USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_tokens",
    "requests",
    "n_unknown",
    "cache_unknown",
)


class JudgeTimeout(Exception):
    pass


class JudgeOutputError(Exception):
    pass


class JudgeTruncated(JudgeOutputError):
    """Reply cut at max_tokens; carries the billed usage of that attempt."""

    def __init__(self, msg, usage):
        super().__init__(msg)
        self.usage = usage


class JudgeTransportError(Exception):
    """HTTP / network failure after the client's own bounded retries."""


# ---------------------------------------------------------------- usage


def attempt_usage(input_tokens, output_tokens, cache_tokens):
    return {
        "input_tokens": _tok(input_tokens),
        "output_tokens": _tok(output_tokens),
        "cache_tokens": _tok(cache_tokens),
    }


def unknown_attempt():
    return attempt_usage(UNKNOWN, UNKNOWN, UNKNOWN)


def _tok(v):
    return v if (isinstance(v, int) and not isinstance(v, bool)) and v >= 0 else UNKNOWN


def empty_usage():
    return {k: 0 for k in USAGE_KEYS}


def add_usage(total: dict, attempt: dict) -> dict:
    """Add one request and count missing token and cache usage separately."""
    out = dict(total)
    out["requests"] += 1
    for k in ("input_tokens", "output_tokens", "cache_tokens"):
        if isinstance(attempt[k], int) and not isinstance(attempt[k], bool):
            out[k] += attempt[k]
    if attempt["input_tokens"] == UNKNOWN or attempt["output_tokens"] == UNKNOWN:
        out["n_unknown"] += 1
    if attempt["cache_tokens"] == UNKNOWN:
        out["cache_unknown"] += 1
    return out


def merge_usage(a: dict, b: dict) -> dict:
    return {k: a[k] + b[k] for k in USAGE_KEYS}


def validate_usage(u: dict) -> None:
    if (
        not isinstance(u, dict)
        or set(u) != set(USAGE_KEYS)
        or any(not (isinstance(u[k], int) and not isinstance(u[k], bool)) or u[k] < 0 for k in USAGE_KEYS)
    ):
        raise ValueError("Usage requires non-negative integer counts for " + ", ".join(USAGE_KEYS))
    if u["n_unknown"] > u["requests"] or u["cache_unknown"] > u["requests"]:
        raise ValueError("Unknown counts exceed requests")


def billed_usage(calls) -> dict:
    """Usage actually spent in this process: cache hits were billed when first recorded."""
    total = empty_usage()
    for c in calls:
        if not c.get("cache_hit"):
            total = merge_usage(total, c["usage"])
    return total


def token_usage(usage: dict, *, provider: str, model: str) -> dict:
    """CO-RSI meter structure (evaluator grade branch -> purpose grading_usage)."""
    validate_usage(usage)
    raw = {
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "cache_write_tokens": 0,
    }
    if usage["cache_unknown"] == 0:
        raw["cache_read_tokens"] = usage["cache_tokens"]
    return {
        "provider": provider,
        "model": model,
        "usage": raw,
        "complete": usage["n_unknown"] == 0,
        "call_count": usage["requests"],
        "granularity": "aggregate",
    }


# ---------------------------------------------------------------- OpenAI-compatible client


class OpenAICompatJudge:
    """POST {base_url}/chat/completions. The key is read from the environment and never logged.

    HTTP 429 / 5xx and connection errors are retried here (bounded, fixed backoff; E2). Rejected
    requests carry no usage; anything that may have been billed is counted as unknown.
    """

    provider = "openai_compatible"

    def __init__(
        self,
        model: str,
        base_url=None,
        api_key_env: str = "OPENAI_API_KEY",
        temperature: float | None = 0.0,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        json_mode: bool = True,
        transport_retries: int = 4,
        transport_backoff_s: float = 15.0,
        sleep=time.sleep,
    ):
        self.model = model
        self.base_url = (
            base_url or os.environ.get("OPENAI_BASE_URL") or os.environ.get("OPENAI_API_BASE") or ""
        ).rstrip("/")
        if not self.base_url:
            raise ValueError("Judge base URL is not configured")
        self._key = os.environ.get(api_key_env, "")
        self.temperature, self.max_tokens, self.json_mode = temperature, max_tokens, json_mode
        self.transport_retries, self.transport_backoff_s, self._sleep = (
            transport_retries,
            transport_backoff_s,
            sleep,
        )

    def decoding(self) -> dict:
        return {
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "json_mode": self.json_mode,
        }

    def with_temperature(self, temperature: float | None) -> "OpenAICompatJudge":
        clone = object.__new__(type(self))
        clone.__dict__.update(self.__dict__, temperature=temperature)
        return clone

    def _post(self, body: bytes, timeout: float) -> dict:
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self._key}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def complete(self, messages, timeout: float):
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
        }
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        payload = json.dumps(body).encode("utf-8")
        for attempt in range(self.transport_retries + 1):
            try:
                data = self._post(payload, timeout)
                break
            except TimeoutError as e:
                raise JudgeTimeout(str(e)) from e
            except urllib.error.HTTPError as e:
                if e.code != 429 and e.code < 500 or attempt == self.transport_retries:
                    raise JudgeTransportError(f"HTTP {e.code}") from e
            except urllib.error.URLError as e:
                if isinstance(getattr(e, "reason", None), (socket.timeout, TimeoutError)):
                    raise JudgeTimeout(str(e.reason)) from e
                if attempt == self.transport_retries:
                    raise JudgeTransportError(f"URLError: {e.reason}") from e
            self._sleep(self.transport_backoff_s)
        u = data.get("usage") or {}
        cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
        usage = attempt_usage(u.get("prompt_tokens"), u.get("completion_tokens"), cached)
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise JudgeTruncated(f"truncated at max_tokens={self.max_tokens} (finish_reason=length)", usage)
        return choice["message"].get("content") or "", usage


@dataclass(frozen=True)
class JudgeCallPolicy:
    """Bound attempts, per-attempt timeout and linear retry backoff."""

    max_attempts: int = 3
    timeout: float = 900.0
    backoff_s: float = 2.0
    sleep: Callable[[float], None] = time.sleep


def run_attempts(
    client,
    build_messages,
    parse,
    *,
    max_attempts: int,
    timeout: float,
    backoff_s: float,
    repair_hint=None,
    sleep=time.sleep,
):
    """Run the Judge with individually supplied retry parameters."""
    return run_with_policy(
        client,
        build_messages,
        parse,
        JudgeCallPolicy(max_attempts, timeout, backoff_s, sleep),
        repair_hint=repair_hint,
    )


def run_with_policy(client, build_messages, parse, policy: JudgeCallPolicy, *, repair_hint=None):
    """Run the bounded retry loop shared by L1 and L2 judging.

    Return a dict with status, verdict, attempts, latency_s, usage, error, and
    attempt_errors. Count timeouts as unknown usage because the request may
    have been billed.
    """
    usage = empty_usage()
    latency, status, error, verdict, repair = 0.0, "invalid", None, None, ""
    attempt_errors, attempts = [], 0
    for attempts in range(1, policy.max_attempts + 1):
        t0 = time.monotonic()
        try:
            text, u = client.complete(build_messages(repair), policy.timeout)
            usage = add_usage(usage, u)
            verdict = parse(text)
            status, error = "ok", None
        except JudgeTimeout as e:
            status, error = "timeout", f"timeout: {e}"[:300]
            usage = add_usage(usage, unknown_attempt())
        except JudgeTruncated as e:
            status, error = "invalid", f"output: {e}"[:300]
            usage = add_usage(usage, e.usage)
        except JudgeOutputError as e:
            status, error = "invalid", f"output: {e}"[:300]
            if repair_hint is not None:
                repair = repair_hint(e)
        except JudgeTransportError as e:
            status, error = "invalid", f"transport: {e}"[:300]
        except Exception as e:  # unexpected client failure: bounded retry, then invalid
            status, error = "invalid", f"{type(e).__name__}: {e}"[:300]
            usage = add_usage(usage, unknown_attempt())
        latency += time.monotonic() - t0
        if status == "ok":
            break
        attempt_errors.append(error)
        if attempts < policy.max_attempts and policy.backoff_s:
            policy.sleep(policy.backoff_s * attempts)
    return {
        "status": status,
        "verdict": verdict if status == "ok" else None,
        "attempts": attempts,
        "latency_s": round(latency, 3),
        "usage": usage,
        "error": error,
        "attempt_errors": attempt_errors,
    }
