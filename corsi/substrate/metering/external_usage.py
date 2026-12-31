# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate external model usage counters."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, is_dataclass


@dataclass
class UsageStats:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_ms: float = 0.0
    llm_calls: int = 0
    missing_usage_calls: int = 0
    usage_unknown: bool = False


def _token_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def reported_token_counts(reported):
    """Normalize one aggregate report, checking all supplied aliases and totals."""
    if not isinstance(reported, Mapping) or reported.get("usage_unknown") or reported.get("missing_usage_calls"):
        return None
    prompt = reported.get("prompt_tokens", reported.get("input_tokens"))
    completion = reported.get("completion_tokens", reported.get("output_tokens"))
    if not _token_count(prompt) or not _token_count(completion):
        return None
    total = prompt + completion
    for key, expected in (("input_tokens", prompt), ("output_tokens", completion), ("total_tokens", total)):
        if key in reported and (not _token_count(reported[key]) or reported[key] != expected):
            return None
    return dict(prompt_tokens=prompt, completion_tokens=completion, total_tokens=total)


def collect_usage(calls):
    """Retain valid counters, but never certify malformed or inconsistent usage."""
    if not isinstance(calls, (list, tuple)):
        return UsageStats(missing_usage_calls=1, usage_unknown=True)
    usage = UsageStats(llm_calls=len(calls), usage_unknown=not calls)
    fields = ("prompt_tokens", "completion_tokens", "total_tokens")
    for call in calls:
        billed = call.get("usage") if isinstance(call, Mapping) else None
        if not isinstance(billed, Mapping):
            usage.missing_usage_calls += 1
            continue
        valid = {}
        for key in fields:
            value = billed.get(key)
            if _token_count(value):
                valid[key] = value
        prompt, completion, total = (valid.get(key) for key in fields)
        aliases = (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"))
        aliases_match = all(
            _token_count(billed.get(source)) and billed.get(source) == valid.get(target)
            for source, target in aliases
            if source in billed
        )
        balanced = None not in (prompt, completion, total) and total == prompt + completion
        if not balanced or not aliases_match:
            usage.missing_usage_calls += 1
        for key, value in valid.items():
            setattr(usage, key, getattr(usage, key) + value)
    usage.usage_unknown |= usage.missing_usage_calls > 0
    return usage


def _usage_record(value):
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value if isinstance(value, Mapping) else {}


def usage_is_complete(value):
    """Validate a bill from these LLM-backed prototypes, including zero tokens."""
    value = _usage_record(value)
    fields = (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "llm_calls",
        "missing_usage_calls",
    )
    return (
        all(_token_count(value.get(key)) for key in fields)
        and value.get("usage_unknown") is False
        and value["missing_usage_calls"] == 0
        and value["llm_calls"] > 0
        and value["total_tokens"] == value["prompt_tokens"] + value["completion_tokens"]
    )
