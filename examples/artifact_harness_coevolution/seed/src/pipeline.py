# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Baseline structured-log batch summarizer with intentional memory and CPU bottlenecks."""

from __future__ import annotations

import re
from collections.abc import Iterable


def _p95(values: list[int]) -> int:
    ordered = sorted(values)
    index = min(len(ordered) - 1, (95 * len(ordered) - 1) // 100)
    return ordered[index]


def summarize_logs(lines: Iterable[str]) -> dict:
    """Summarize structured log lines into per-service counts and p95 latency."""
    # Bottleneck 1: multiple redundant full-materialized copies of the input stream.
    raw_lines = list(lines)
    stripped_lines = [line.strip() for line in raw_lines if line.strip()]
    copied_lines = [str(line) for line in stripped_lines]

    parsed_rows = []
    for line in copied_lines:
        # Bottleneck 2: recompiling regular expressions on every single line.
        level_match = re.search(r"level=([A-Z]+)", line)
        service_match = re.search(r"service=([a-z0-9_-]+)", line)
        latency_match = re.search(r"latency_ms=(\d+)", line)
        if not (level_match and service_match and latency_match):
            continue
        parsed_rows.append(
            {
                "raw": line,
                "level": level_match.group(1),
                "service": service_match.group(1),
                "latency_ms": int(latency_match.group(1)),
            }
        )

    service_names = sorted({row["service"] for row in parsed_rows})
    services: dict[str, dict[str, int]] = {}
    for name in service_names:
        # Bottleneck 3: repeated full scans over parsed_rows for each service.
        rows = [row for row in parsed_rows if row["service"] == name]
        latencies = [row["latency_ms"] for row in rows]
        errors = sum(1 for row in rows if row["level"] == "ERROR")
        services[name] = {
            "total": len(rows),
            "errors": errors,
            "p95_latency_ms": _p95(latencies),
        }

    slowest = sorted(
        services.keys(),
        key=lambda name: (-services[name]["p95_latency_ms"], name),
    )[:3]

    return {
        "total_lines": len(parsed_rows),
        "error_lines": sum(1 for row in parsed_rows if row["level"] == "ERROR"),
        "services": services,
        "slowest_services": slowest,
    }
