# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Retrieval, objective accounting, and multi-objective ranking for MemEvolve."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any

# Legacy declarative mode paths (preserved for backward compatibility)
MEMORY = "memory/entries.json"
POLICY = "memory/retrieval.json"

# LiteAgent Python Memory Rail evolution mode paths
RAIL_PATH = "rails/memory.py"
STORE_PATH = "middleware/memory_store.json"
AGENT_CONFIG_PATH = "agent.yaml"
RAIL_NAME = "memory"

DEFAULT_PARETO_WEIGHTS = (0.60, 0.25, 0.15)
ALLOWED_RANKINGS = frozenset(("overlap", "phrase", "recent"))
ALLOWED_SELECTION_MODES = frozenset(("pareto", "accuracy_token"))
ALLOWED_EVOLUTION_MODES = frozenset(("auto", "provider_code", "declarative"))


def valid_policy(value: object) -> bool:
    """Validate declarative retrieval policy JSON."""
    if not isinstance(value, dict) or set(value) != {"ranking", "limit"}:
        return False
    ranking_ok = value.get("ranking") in ALLOWED_RANKINGS
    limit = value.get("limit")
    limit_ok = type(limit) is int and 1 <= limit <= 8
    return ranking_ok and limit_ok


def valid_memory(value: object) -> bool:
    """Validate declarative memory entries list."""
    if not isinstance(value, list) or len(value) > 32:
        return False
    for entry in value:
        if not isinstance(entry, str) or not entry.strip() or len(entry) > 512:
            return False
    return True


def retrieve(query: str, entries: Sequence[str], policy: Mapping[str, Any]) -> list[str]:
    """Retrieve bounded entries according to a declarative retrieval policy."""
    words = set(re.findall(r"\w+", query.casefold()))
    mode = policy.get("ranking")
    limit = int(policy.get("limit", 1))
    if mode == "recent":
        return list(reversed(entries))[:limit]
    ranked = []
    lowered = query.casefold()
    for entry in entries:
        terms = re.findall(r"\w+", entry.casefold())
        count = len(words.intersection(terms))
        if count:
            phrase = any(f"{left} {right}" in lowered for left, right in zip(terms, terms[1:], strict=False))
            ranked.append(((mode == "phrase" and phrase, count), entry))
    return [entry for _, entry in sorted(ranked, key=lambda item: item[0], reverse=True)][:limit]


def objective(report: Mapping[str, Any] | None, metric: str) -> tuple[float, int, float] | None:
    """Extract (accuracy, total_tokens, avg_elapsed) from a complete report.

    Supports ``failure_policy: score`` (``status == "error"`` items), multi-call retries
    (aggregating all ``execute`` calls per item), and arbitrary finite numeric metrics.
    """
    if not report or not report.get("complete"):
        return None
    score = report.get("metrics", {}).get(metric)
    if type(score) not in (float, int) or not isfinite(score):
        return None
    tokens = 0
    durations: list[float] = []
    for item in report.get("items", ()):
        status = item.get("status")
        if status not in ("graded", "error"):
            return None
        calls = [call for call in item.get("calls", ()) if call.get("stage") == "execute"]
        if not calls:
            if status == "error":
                durations.append(0.0)
                continue
            return None
        item_elapsed = 0.0
        for call in calls:
            result = call.get("result")
            if not isinstance(result, Mapping):
                if status == "error":
                    continue
                return None
            receipt = result.get("token_usage") or {}
            usage = receipt.get("usage") or {}
            counts = [usage.get(key) for key in ("input_tokens", "output_tokens")]
            duration = result.get("elapsed")
            bad_tokens = receipt.get("complete") is not True or any(type(n) is not int or n < 0 for n in counts)
            bad_duration = type(duration) not in (int, float) or not isfinite(duration) or duration < 0
            if status == "graded":
                if bad_tokens or bad_duration:
                    return None
                tokens += sum(counts)
                item_elapsed += float(duration)
            else:
                if not bad_tokens:
                    tokens += sum(counts)
                if not bad_duration:
                    item_elapsed += float(duration)
        durations.append(item_elapsed)
    return (float(score), tokens, sum(durations) / len(durations)) if durations else None


def rank(
    values: Mapping[str, tuple[float, int, float]],
    *,
    selection_mode: str = "pareto",
    pareto_weights: Sequence[float] = DEFAULT_PARETO_WEIGHTS,
) -> list[str]:
    """Order candidate keys by multi-objective Pareto fronts or upstream accuracy+token order."""
    if not values:
        return []
    if selection_mode == "accuracy_token":
        indexed = list(enumerate(values.items()))
        indexed.sort(key=lambda pair: (-pair[1][1][0], pair[1][1][1], pair[0]))
        return [key for _, (key, _) in indexed]

    w_acc, w_tok, w_time = (float(pareto_weights[0]), float(pareto_weights[1]), float(pareto_weights[2]))
    total_w = w_acc + w_tok + w_time
    if total_w > 0:
        w_acc, w_tok, w_time = w_acc / total_w, w_tok / total_w, w_time / total_w

    def dominates(left: tuple[float, int, float], right: tuple[float, int, float]) -> bool:
        la, lt, ld = left
        ra, rt, rd = right
        not_worse = la >= ra and lt <= rt and ld <= rd
        return left != right and not_worse

    all_acc = [item[0] for item in values.values()]
    all_tokens = [item[1] for item in values.values()]
    all_elapsed = [item[2] for item in values.values()]
    max_acc = max(all_acc)
    min_acc = min(all_acc)
    low_tok = min(all_tokens)
    low_time = min(all_elapsed)
    has_positive_acc = max_acc > 0.0

    def norm_acc(acc: float) -> float:
        if 0.0 <= min_acc and max_acc <= 1.0:
            return acc
        if max_acc == min_acc:
            return 1.0 if acc > 0.0 else 0.0
        return (acc - min_acc) / (max_acc - min_acc)

    def ratio_efficiency(value: float, low: float) -> float:
        if value <= 0.0:
            return 1.0
        if low <= 0.0:
            return 1.0 / (1.0 + value)
        return min(1.0, low / value)

    def composite(item: str) -> tuple[int, float, float]:
        acc, tokens, elapsed = values[item]
        tok_eff = ratio_efficiency(float(tokens), float(low_tok))
        time_eff = ratio_efficiency(float(elapsed), float(low_time))
        score = w_acc * norm_acc(acc) + w_tok * tok_eff + w_time * time_eff
        positive_guard = 1 if (not has_positive_acc or acc > 0.0) else 0
        return (positive_guard, score, acc)

    rest = list(values)
    order: list[str] = []
    while rest:
        front = [item for item in rest if not any(dominates(values[other], values[item]) for other in rest)]
        order.extend(sorted(front, key=composite, reverse=True))
        rest = [item for item in rest if item not in front]
    return order
