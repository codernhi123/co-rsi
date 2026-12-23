# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bidirectional blind pairwise judging over a pair file (calibration probes or human version
pairs).

Pair rows: pair_id, category, parent_ref, candidate_ref, expected_outcome (optional),
parent_snapshot_id / candidate_snapshot_id (optional, default to the refs).
Manifest rows: paper_id, text_path.

Outputs in --out:
  conditions.json  run id, conditions id and full conditions
  reports.jsonl    validated pairwise reports (append; reruns skip finished non-invalid pairs)
  meter.jsonl      one row per judge call: role, cache_hit, attempts, latency, usage
  summary.json     outcome rates, length baseline (B3), per-category agreement, slot preference,
  calls, token_usage
  cache/           judge cache (ok calls only)
"""

import argparse
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from corsi.substrate.json_io import write_json_record
from corsi.substrate.telemetry.runtime_logging import progress_logger

from ..blind import BLIND_VERSION
from ..cache import JudgeCache
from ..pairwise import (
    OUTCOMES,
    RUBRIC_V1,
    FakePairwiseJudge,
    compare,
    conditions_id,
    pairwise_conditions,
    summarize,
)
from .common import (
    JudgeSelectionError,
    add_common_args,
    append_jsonl,
    calls_summary,
    meter_row,
    openai_client,
    prepare,
    read_jsonl,
    write_json,
)


def make_client(args):
    if args.judge.startswith("fake:"):
        return FakePairwiseJudge(args.judge.split(":", 1)[1], seed=args.seed)
    if args.judge == "openai":
        return openai_client(args)
    raise JudgeSelectionError(f"unknown judge {args.judge}")


def main(argv=None):
    progress = progress_logger(__name__, sys.stderr)
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs", required=True, nargs="+")
    ap.add_argument("--manifest", required=True, help="paper_id -> text_path")
    ap.add_argument("--split", default="calibration")
    ap.add_argument(
        "--probe-model-on-identical",
        action="store_true",
        help="Bypass exact-text rule to measure model bias on identical texts",
    )
    ap.add_argument("--max-attempts", type=int, default=3)
    add_common_args(
        ap,
        judge_default="fake:longer",
        judge_help="fake:<longer|first|tie|invalid|timeout|random> | openai",
        temperature=0.0,
        timeout=900.0,
    )
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    client = make_client(args)
    if client.provider == "fake":
        args.backoff = 0.0
    texts = {p["paper_id"]: p["text_path"] for p in read_jsonl(args.manifest)}
    pairs = [p for f in args.pairs for p in read_jsonl(f)]
    if args.limit:
        pairs = pairs[: args.limit]

    seen = set()
    for p in pairs:
        if p["pair_id"] in seen:
            raise ValueError("Duplicate pair_id")
        seen.add(p["pair_id"])
        if p.get("parent_snapshot_id", p["parent_ref"]) == p.get("candidate_snapshot_id", p["candidate_ref"]):
            raise ValueError("Parent and candidate must differ")
        for ref in (p["parent_ref"], p["candidate_ref"]):
            text_path = texts.get(ref)
            if text_path is None:
                raise KeyError(ref)
            with open(text_path, encoding="utf-8") as source:
                source.read()

    conditions = pairwise_conditions(
        client,
        RUBRIC_V1,
        {
            "blind": BLIND_VERSION,
            "iclr_blind": args.iclr_blind,
            "max_chars": args.max_chars,
            "exact_text_rule": not args.probe_model_on_identical,
        },
    )
    cid = conditions_id(conditions)
    run_id = args.run_id or f"l2_{cid[5:13]}_s{args.seed}"
    write_json(
        os.path.join(args.out, "conditions.json"),
        {"run_id": run_id, "conditions_id": cid, "conditions": conditions, "pairs": args.pairs},
    )

    rep_path, meter_path = (
        os.path.join(args.out, "reports.jsonl"),
        os.path.join(args.out, "meter.jsonl"),
    )
    done = {r["task_id"] for r in read_jsonl(rep_path) if r["conditions_id"] == cid and r["outcome"] != "invalid"}
    todo = [p for p in pairs if p["pair_id"] not in done]
    progress.info(f"run_id={run_id} judge={client.model} pairs={len(pairs)} already_done={len(pairs) - len(todo)}")

    cache = JudgeCache(os.path.join(args.out, "cache"))
    lock = threading.Lock()
    doc_cache = {}

    def doc(pid):
        if pid not in doc_cache:
            with open(texts[pid], encoding="utf-8") as f:
                doc_cache[pid] = prepare(f.read(), args, redact=(pid, texts[pid]))
        return doc_cache[pid]

    def one(p):
        report = compare(
            client,
            run_id=run_id,
            split=args.split,
            task_id=p["pair_id"],
            parent_doc=doc(p["parent_ref"]),
            candidate_doc=doc(p["candidate_ref"]),
            parent_snapshot_id=p.get("parent_snapshot_id", p["parent_ref"]),
            candidate_snapshot_id=p.get("candidate_snapshot_id", p["candidate_ref"]),
            conditions=conditions,
            cache=cache,
            seed=args.seed,
            max_attempts=args.max_attempts,
            timeout=args.timeout,
            backoff_s=args.backoff,
        )
        with lock:
            append_jsonl(rep_path, [report])
            append_jsonl(meter_path, [meter_row(report, c, ts=time.time()) for c in report["calls"]])
        return report

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        for n, fut in enumerate(as_completed([ex.submit(one, p) for p in todo]), 1):
            r = fut.result()
            if n % 10 == 0 or n == len(todo):
                progress.info("  %d/%d last=%s outcome=%s", n, len(todo), r["task_id"], r["outcome"])

    summary = build_summary(rep_path, meter_path, pairs, cid, client)
    summary["this_invocation_wall_s"] = round(time.monotonic() - t0, 2)
    write_json(os.path.join(args.out, "summary.json"), summary)
    write_json_record(
        sys.stdout,
        {k: summary[k] for k in ("n", "rates", "length_baseline", "by_category", "calls")},
        indent=2,
    )
    return summary


def build_summary(rep_path, meter_path, pairs, cid, client):
    by_id = {p["pair_id"]: p for p in pairs}
    latest = {r["task_id"]: r for r in read_jsonl(rep_path) if r["conditions_id"] == cid and r["task_id"] in by_id}
    reports = list(latest.values())
    s = summarize(reports, expected=[(by_id.get(r["task_id"]) or {}).get("expected_outcome") for r in reports])

    cats = {}
    for r in reports:
        p = by_id.get(r["task_id"], {})
        c = cats.setdefault(
            p.get("category", "unlabelled"),
            {
                "n": 0,
                "expected": p.get("expected_outcome"),
                "match": 0,
                "counts": dict.fromkeys(OUTCOMES, 0),
            },
        )
        c["n"] += 1
        c["counts"][r["outcome"]] += 1
        c["match"] += r["outcome"] == p.get("expected_outcome")
    for c in cats.values():
        c["agreement_with_expected"] = round(c["match"] / c["n"], 4) if c["expected"] else None

    # slot preference: does the judge pick a slot (A/B) regardless of content?
    raw = {"A": 0, "B": 0, "tie": 0}
    same_slot = 0
    model_reports = [r for r in reports if r.get("decision_basis") != "exact_text"]
    for r in model_reports:
        f, v = (c["raw_winner"] for c in r["calls"])
        for w in (f, v):
            if w in raw:
                raw[w] += 1
        same_slot += f in ("A", "B") and f == v
    ok_calls = sum(raw.values())

    report_ids = {r["report_id"] for r in reports}
    meters = [m for m in read_jsonl(meter_path) if m["report_id"] in report_ids]
    return {
        "conditions_id": cid,
        "exact_text_decisions": len(reports) - len(model_reports),
        "model_comparisons": len(model_reports),
        **s,
        "by_category": cats,
        "slot_preference": {
            "ok_calls": ok_calls,
            "raw_winner_rate": {k: round(v / ok_calls, 4) if ok_calls else 0.0 for k, v in raw.items()},
            "same_slot_both_calls_rate": round(same_slot / len(model_reports), 4) if model_reports else 0.0,
        },
        "dimension_position_conflict_rate": {
            d: round(
                sum(r["dimension_outcomes"][d] == "position_conflict" for r in reports) / len(reports),
                4,
            )
            if reports
            else 0.0
            for d in RUBRIC_V1
        },
        **calls_summary(meters, client),
    }


if __name__ == "__main__":
    try:
        main()
    except JudgeSelectionError as exc:
        raise SystemExit(str(exc)) from None
