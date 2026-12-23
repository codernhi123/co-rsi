# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""L1 dual-rubric calibration over ICLR papers: score each paper, then compare composite scores with
accept / reject and the mean human rating, next to a length-only baseline (D-14, E6).

Manifest rows: paper_id, split, accept, mean_rating, text_path, text_sha256.
Outputs in --out: conditions.json, reports.jsonl (resumable), meter.jsonl, summary.json, cache/.
"""

import argparse
import os
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from corsi.substrate.json_io import write_json_record
from corsi.substrate.telemetry.runtime_logging import progress_logger

from .. import rubric
from ..blind import BLIND_VERSION
from ..cache import JudgeCache
from ..pairwise import conditions_id
from .common import (
    JudgeSelectionError,
    add_common_args,
    append_jsonl,
    auc,
    balanced_acc_at_median,
    calls_summary,
    meter_row,
    openai_client,
    pearson,
    prepare,
    read_jsonl,
    spearman,
    write_json,
)


def make_client(args):
    if args.judge.startswith("fake:"):
        return rubric.FakeRubricJudge(args.judge.split(":", 1)[1], seed=args.seed)
    if args.judge == "openai":
        return openai_client(args)
    raise JudgeSelectionError(f"unknown judge {args.judge}")


def main(argv=None):
    progress = progress_logger(__name__, sys.stderr)
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--subset", default="dev", help="manifest 'split' value to score (test is single-use)")
    add_common_args(
        ap,
        judge_default="fake:length",
        judge_help="fake:<length|constant|noisy|invalid|timeout|repair> | openai",
        temperature=rubric.DEFAULT_SETTINGS["temperature"],
        timeout=900.0,
    )
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    client = make_client(args)
    if client.provider == "fake":
        args.backoff = 0.0
    papers = [p for p in read_jsonl(args.manifest) if p["split"] == args.subset]
    if args.limit:
        papers = papers[: args.limit]

    conditions = rubric.rubric_conditions(
        client,
        extra={"blind": BLIND_VERSION, "iclr_blind": args.iclr_blind, "max_chars": args.max_chars},
    )
    cid = conditions_id(conditions)
    run_id = args.run_id or f"l1_{cid[5:13]}_s{args.seed}"
    write_json(
        os.path.join(args.out, "conditions.json"),
        {"run_id": run_id, "conditions_id": cid, "conditions": conditions, "subset": args.subset},
    )

    rep_path, meter_path = (
        os.path.join(args.out, "reports.jsonl"),
        os.path.join(args.out, "meter.jsonl"),
    )
    done = {r["task_id"] for r in read_jsonl(rep_path) if r["conditions_id"] == cid and r["status"] == "scored"}
    todo = [p for p in papers if p["paper_id"] not in done]
    progress.info(f"run_id={run_id} judge={client.model} papers={len(papers)} already_done={len(papers) - len(todo)}")

    cache = JudgeCache(os.path.join(args.out, "cache"))
    lock = threading.Lock()

    def one(p):
        with open(p["text_path"], encoding="utf-8") as f:
            doc = prepare(f.read(), args, redact=(p["paper_id"], p["text_path"]))
        report = rubric.score(
            client,
            run_id=run_id,
            split="calibration",
            task_id=p["paper_id"],
            snapshot_id=p["text_sha256"][:16],
            doc=doc,
            conditions=conditions,
            cache=cache,
            timeout=args.timeout,
            backoff_s=args.backoff,
        )
        report["doc_chars"] = len(doc)
        with lock:
            append_jsonl(rep_path, [report])
            append_jsonl(
                meter_path,
                [meter_row(report, c, sample=c["sample"], ts=time.time()) for c in report["calls"]],
            )
        return report

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        for n, fut in enumerate(as_completed([ex.submit(one, p) for p in todo]), 1):
            r = fut.result()
            if n % 10 == 0 or n == len(todo):
                progress.info(
                    "  %d/%d last=%s status=%s composite=%s",
                    n,
                    len(todo),
                    r["task_id"],
                    r["status"],
                    r["composite_score"],
                )

    summary = build_summary(rep_path, meter_path, papers, cid, client)
    summary["this_invocation_wall_s"] = round(time.monotonic() - t0, 2)
    write_json(os.path.join(args.out, "summary.json"), summary)
    write_json_record(
        sys.stdout,
        {k: summary[k] for k in ("n", "n_scored", "metrics", "length_baseline", "dispersion", "calls")},
        indent=2,
    )
    return summary


def build_summary(rep_path, meter_path, papers, cid, client):
    by_id = {p["paper_id"]: p for p in papers}
    latest = {r["task_id"]: r for r in read_jsonl(rep_path) if r["conditions_id"] == cid and r["task_id"] in by_id}
    reports = list(latest.values())
    scored = [r for r in reports if r["status"] == "scored"]
    labels = [bool((by_id.get(r["task_id"]) or {})["accept"]) for r in scored]
    human = [(by_id.get(r["task_id"]) or {})["mean_rating"] for r in scored]

    def metrics(xs):
        return {
            "auc_accept": auc(xs, labels),
            "balanced_acc_at_median": balanced_acc_at_median(xs, labels),
            "pearson_mean_rating": pearson(xs, human),
            "spearman_mean_rating": spearman(xs, human),
        }

    flags = [f for r in scored for f in r["dispersion_flags"]]
    report_ids = {r["report_id"] for r in reports}
    meters = [m for m in read_jsonl(meter_path) if m["report_id"] in report_ids]
    n_flagged = sum(bool(r["dispersion_flags"]) for r in scored)
    return {
        "conditions_id": cid,
        "n": len(reports),
        "n_scored": len(scored),
        "n_accept": sum(labels),
        "n_reject": len(labels) - sum(labels),
        "metrics": {
            "composite": metrics([r["composite_score"] for r in scored]),
            **{f: metrics([r[f]["score"] for r in scored]) for f in rubric.FAMILIES},
        },
        "length_baseline": metrics([r["doc_chars"] for r in scored]),
        "dispersion": {
            "papers_with_any_flag": n_flagged,
            "flag_rate_per_paper": round(n_flagged / len(scored), 4) if scored else None,
            "by_dimension": {d: flags.count(d) for d in sorted(set(flags))},
            "mean_sample_range": {
                f: round(
                    statistics.mean(r[f]["dimensions"][d]["score_range"] for r in scored for d in rubric.FAMILIES[f]),
                    4,
                )
                if scored
                else None
                for f in rubric.FAMILIES
            },
        },
        **calls_summary(meters, client),
    }


if __name__ == "__main__":
    try:
        main()
    except JudgeSelectionError as exc:
        raise SystemExit(str(exc)) from None
