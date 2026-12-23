# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared calibration helpers for credentials, clients, documents, metering, and metrics."""

import json
import os
import statistics

from ..blind import blind
from ..client import DEFAULT_MAX_TOKENS, OpenAICompatJudge, empty_usage, merge_usage, token_usage


def load_env_file(path):
    """KEY=VALUE lines -> os.environ (existing variables win). Values are never printed."""
    with open(os.path.expanduser(path), encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def add_common_args(ap, *, judge_default: str, judge_help: str, temperature: float, timeout: float):
    ap.add_argument("--out", required=True)
    ap.add_argument("--judge", default=judge_default, help=judge_help)
    ap.add_argument("--model")
    ap.add_argument("--env-file")
    ap.add_argument("--temperature", type=float, default=temperature)
    ap.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    ap.add_argument("--no-json-mode", action="store_true")
    ap.add_argument("--run-id")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--limit", type=int)
    ap.add_argument(
        "--iclr-blind",
        action="store_true",
        help="strip author block / acknowledgments / venue headers",
    )
    ap.add_argument("--max-chars", type=int, help="truncate each blinded document (recorded in conditions)")
    ap.add_argument("--timeout", type=float, default=timeout)
    ap.add_argument("--backoff", type=float, default=2.0)
    ap.add_argument("--workers", type=int, default=2, help="E2: 2 concurrent requests per key is stable")


class JudgeSelectionError(ValueError):
    """Invalid judge options supplied at the CLI."""


def openai_client(args):
    if args.env_file:
        load_env_file(args.env_file)
    if not args.model:
        raise JudgeSelectionError("--model is required for --judge openai")
    return OpenAICompatJudge(
        args.model,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        json_mode=not args.no_json_mode,
    )


def prepare(text: str, args, redact) -> str:
    t = blind(text, redact=redact, iclr=args.iclr_blind)
    if args.max_chars and len(t) > args.max_chars:
        t = t[: args.max_chars] + "\n[truncated]\n"
    return t


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def append_jsonl(path, rows):
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)


def calls_summary(meters: list, client) -> dict:
    """meter rows (one per judge call, all invocations) -> call stats and billed token_usage."""
    billed = [m for m in meters if not m["cache_hit"]]
    total = empty_usage()
    for m in billed:
        total = merge_usage(total, m["usage"])
    lat = sorted(m["latency_s"] for m in billed)
    return {
        "calls": {
            "total": len(meters),
            "cache_hits": len(meters) - len(billed),
            "billed": len(billed),
            "status": {st: sum(m["status"] == st for m in meters) for st in ("ok", "invalid", "timeout")},
            "retries": sum(m["attempts"] - 1 for m in billed),
            "latency_s_p50": round(statistics.median(lat), 3) if lat else None,
            "latency_s_p95": round(lat[int(0.95 * (len(lat) - 1))], 3) if lat else None,
        },
        "usage_billed": total,
        "token_usage": token_usage(total, provider=getattr(client, "provider", "unknown"), model=client.model),
    }


def meter_row(report, call, **extra) -> dict:
    return {
        "report_id": report["report_id"],
        "task_id": report["task_id"],
        "role": call["role"],
        "cache_hit": call["cache_hit"],
        "status": call["status"],
        "attempts": call["attempts"],
        "latency_s": call["latency_s"],
        "usage": call["usage"],
        "model": call["model"],
        **extra,
    }


# ---------------------------------------------------------------- metrics


def auc(scores, labels):
    """P(score_pos > score_neg) + 0.5 * P(equal)."""
    if len(scores) != len(labels):
        raise ValueError(f"Score and label counts differ: {len(scores)} and {len(labels)}")
    pos = [s for s, y in zip(scores, labels, strict=True) if y]
    neg = [s for s, y in zip(scores, labels, strict=True) if not y]
    if not pos or not neg:
        return None
    wins = sum((p > n) + 0.5 * (p == n) for p in pos for n in neg)
    return round(wins / (len(pos) * len(neg)), 4)


def _ranks(xs):
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2
        i = j + 1
    return r


def pearson(x, y):
    if len(x) != len(y):
        raise ValueError(f"Correlation lengths differ: {len(x)} and {len(y)}")
    if len(x) < 3 or len(set(x)) < 2 or len(set(y)) < 2:
        return None
    mx, my = statistics.fmean(x), statistics.fmean(y)
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True))
    sxx, syy = sum((a - mx) ** 2 for a in x), sum((b - my) ** 2 for b in y)
    return round(sxy / (sxx * syy) ** 0.5, 4)


def spearman(x, y):
    return pearson(_ranks(x), _ranks(y))


def balanced_acc_at_median(scores, labels):
    if len(scores) != len(labels):
        raise ValueError(f"Score and label counts differ: {len(scores)} and {len(labels)}")
    if not scores or all(labels) or not any(labels):
        return None
    thr = statistics.median(scores)
    pred = [s > thr for s in scores]
    tpr = sum(p and y for p, y in zip(pred, labels, strict=True)) / sum(labels)
    tnr = sum((not p) and (not y) for p, y in zip(pred, labels, strict=True)) / sum(not y for y in labels)
    return round((tpr + tnr) / 2, 4)
