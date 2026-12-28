# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline comparison of candidate rewards with paired reference scores."""

import argparse
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

from .checks import strict_json


def _ratio(n, d):
    return n / d if d else None


def _ranks(values):
    ranks = {}
    offset = 0
    for value, count in sorted(Counter(values).items()):
        ranks[value] = offset + (count + 1) / 2
        offset += count
    return [ranks[value] for value in values]


def _summary(values, missing):
    n = len(values) + missing
    full = values.count(1)
    return dict(mean=_ratio(math.fsum(values), n), pass_rate=_ratio(full, n),
                full=full, saturation=_ratio(full, len(values)), distinct=len(set(values)))


def _ordering(groups):
    correct = tied = reversed_count = 0
    for values in groups.values():
        for (a, x), (b, y) in combinations(values, 2):
            if a == b:
                continue
            if x == y:
                tied += 1
            elif (a < b) == (x < y):
                correct += 1
            else:
                reversed_count += 1
    decided = correct + reversed_count
    total = decided + tied
    return dict(comparable=total, correct=correct, tied=tied, reversed=reversed_count,
                discriminability=_ratio(decided, total), correct_fraction=_ratio(correct, total),
                decided_accuracy=_ratio(correct, decided))


def diagnose(rows):
    """Consume one frozen cohort. Missing outputs count as zero only in performance."""
    counts = Counter()
    seen = set()
    groups = defaultdict(list)
    reference, reward, disagreements = [], [], []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Expected an object per assessment")
        key = row.get("task_id"), row.get("candidate_id")
        if not all(isinstance(v, str) and v.strip() for v in key) or key in seen:
            raise ValueError("Expected unique nonempty task_id and candidate_id pairs")
        seen.add(key)
        status = row.get("status", "graded")
        if status not in ("graded", "missing", "unavailable"):
            raise ValueError("Unknown grading status")
        counts[status] += 1
        a, b = row.get("reference"), row.get("reward")
        if status != "graded":
            if a is not None or b is not None:
                raise ValueError("Missing or unavailable rows cannot carry scores")
            continue
        if not all(type(v) in (int, float) and 0 <= v <= 1 for v in (a, b)):
            raise ValueError("Expected two finite scores in [0,1]")
        reference.append(a)
        reward.append(b)
        groups[key[0]].append((a, b))
        if (a == 1) != (b == 1):
            disagreements.append(dict(task_id=key[0], candidate_id=key[1], reference=a, reward=b,
                                      kind="false_full" if b == 1 else "missed_full"))

    n, missing = counts["graded"], counts["missing"]
    rho = None
    if len(set(reference)) > 1 and len(set(reward)) > 1:
        rho = statistics.correlation(_ranks(reference), _ranks(reward))
    missed = sum(d["kind"] == "missed_full" for d in disagreements)
    full = reference.count(1)
    return dict(
        total=len(seen), graded=n, missing=missing, unavailable=counts["unavailable"],
        coverage=_ratio(n + missing, len(seen)), delivery_rate=_ratio(n, n + missing),
        reference=_summary(reference, missing), reward=_summary(reward, missing),
        mae=_ratio(math.fsum(abs(a - b) for a, b in zip(reference, reward)), n),
        spearman=rho, within_task=_ordering(groups),
        false_full=len(disagreements) - missed, missed_full=missed,
        full_retention=_ratio(full - missed, full), disagreements=disagreements,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="UTF-8 JSONL, one paired observation per line")
    args = parser.parse_args()
    with args.input.open(encoding="utf-8") as source:
        report = diagnose(strict_json(line) for line in source if line.strip())
    json.dump(report, sys.stdout, ensure_ascii=False, allow_nan=False, indent=2)


if __name__ == "__main__":
    main()
