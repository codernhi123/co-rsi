# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Declarative retrieval and ranking for the offline MemEvolve recipe."""

import re
from math import isfinite

MEMORY = "memory/entries.json"
POLICY = "memory/retrieval.json"


def valid_policy(value):
    return (
        isinstance(value, dict) and set(value) == {"ranking", "limit"}
        and value.get("ranking") in ("overlap", "phrase", "recent")
        and type(value.get("limit")) is int and 1 <= value.get("limit") <= 8
    )


def valid_memory(value):
    return isinstance(value, list) and len(value) <= 32 and all(
        isinstance(entry, str) and bool(entry.strip()) and len(entry) <= 512 for entry in value
    )


def retrieve(query, entries, policy):
    words = set(re.findall(r"\w+", query.casefold()))
    mode = policy.get("ranking")
    if mode == "recent":
        return list(reversed(entries))[:policy.get("limit")]
    ranked = []
    for entry in entries:
        terms = re.findall(r"\w+", entry.casefold())
        count = len(words.intersection(terms))
        if count:
            phrase = any(f"{a} {b}" in query.casefold() for a, b in zip(terms, terms[1:], strict=False))
            ranked.append(((mode == "phrase" and phrase, count), entry))
    return [entry for _, entry in sorted(ranked, key=lambda item: item[0], reverse=True)][:policy.get("limit")]


def objective(report, metric):
    if not report.get("complete"):
        return None
    score = report.get("metrics", {}).get(metric)
    if type(score) not in (float, int) or not isfinite(score) or not 0 <= score <= 1:
        return None
    tokens = 0
    durations = []
    for item in report.get("items", ()):
        if item.get("status") != "graded":
            return None
        calls = [call for call in item.get("calls", ()) if call.get("stage") == "execute"]
        if len(calls) != 1:
            return None
        result = calls[0].get("result") or {}
        receipt = result.get("token_usage") or {}
        usage = receipt.get("usage") or {}
        counts = [usage.get(key) for key in ("input_tokens", "output_tokens")]
        duration = result.get("elapsed")
        if receipt.get("complete") is not True or any(type(n) is not int or n < 0 for n in counts):
            return None
        if type(duration) not in (int, float) or not isfinite(duration) or duration < 0:
            return None
        tokens += sum(counts)
        durations.append(duration)
    return (score, tokens, sum(durations) / len(durations)) if durations else None


def rank(values):
    """Order non-dominated fronts using the pinned implementation's tie-break."""
    def dominates(left, right):
        la, lt, ld = left
        ra, rt, rd = right
        return left != right and la >= ra and lt <= rt and ld <= rd

    def efficiency(value, index):
        samples = [item[index] for item in values.values()]
        low, high = min(samples), max(samples)
        return 1 if high == low else (high - value) / (high - low)

    def composite(item):
        acc, tokens, elapsed = values.get(item)
        return 0.60 * acc + 0.25 * efficiency(tokens, 1) + 0.15 * efficiency(elapsed, 2)

    rest = list(values)
    order = []
    while rest:
        front = [item for item in rest if not any(dominates(values.get(other), values.get(item)) for other in rest)]
        order.extend(sorted(front, key=composite, reverse=True))
        rest = [item for item in rest if item not in front]
    return order
