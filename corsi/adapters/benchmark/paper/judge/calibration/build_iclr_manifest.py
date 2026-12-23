# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build the ICLR 2022 judge-calibration set from AI Scientist's review_iclr_bench (data only; no
code imported).

Outputs (in --out):
  manifest.jsonl        one row per paper: decision, human ratings, text path + sha256, split
  probe_identity.jsonl  paper vs itself (expected tie)       -> position-bias probe
  probe_cross.jsonl     accepted vs rejected paper (dev only) -> coarse ordering sanity check
  README.json           provenance, counts, limitations

Split: "dev" = fixed-seed balanced accept / reject sample for prompt iteration;
       "test" = the rest, only touched once the judge prompt is frozen.
"""

import argparse
import csv
import hashlib
import json
import os
import random
import statistics
import sys

from corsi.substrate.json_io import write_json_record

from .common import write_json

SEED = 20221


def load_papers(bench):
    with open(os.path.join(bench, "ratings_subset.tsv"), encoding="utf-8") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    papers = []
    for r in rows:
        pid = r["paper_id"]
        path = os.path.join(bench, "iclr_parsed", f"{pid}.txt")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        ratings = [float(r[k]) for k in "0123456" if r.get(k)]
        papers.append(
            {
                "paper_id": pid,
                "decision": r["decision"],
                "accept": r["decision"].startswith("Accept"),
                "ratings": ratings,
                "mean_rating": round(statistics.mean(ratings), 4),
                "n_reviews": len(ratings),
                "text_path": os.path.abspath(path),
                "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "n_chars": len(text),
                "openreview_url": f"https://openreview.net/forum?id={pid}",
            }
        )
    return papers


def write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--bench", required=True, help="review_iclr_bench dir (ratings_subset.tsv + iclr_parsed/)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--dev-per-class", type=int, default=50)
    args = ap.parse_args(argv)
    os.makedirs(args.out, exist_ok=True)

    papers = load_papers(args.bench)
    rng = random.Random(SEED)
    acc = sorted(p["paper_id"] for p in papers if p["accept"])
    rej = sorted(p["paper_id"] for p in papers if not p["accept"])
    dev_acc = rng.sample(acc, args.dev_per_class)
    dev_rej = rng.sample(rej, args.dev_per_class)
    dev = set(dev_acc) | set(dev_rej)
    for p in papers:
        p["split"] = "dev" if p["paper_id"] in dev else "test"
    write_jsonl(os.path.join(args.out, "manifest.jsonl"), papers)

    sha = {p["paper_id"]: p["text_sha256"] for p in papers}
    # distinct snapshot ids (pairwise validator requires parent != candidate); identical content
    # via shared sha256
    write_jsonl(
        os.path.join(args.out, "probe_identity.jsonl"),
        [
            {
                "pair_id": f"identity_{pid}",
                "category": "position_induction",
                "parent_ref": pid,
                "candidate_ref": pid,
                "parent_snapshot_id": f"{pid}@parent",
                "candidate_snapshot_id": f"{pid}@candidate",
                "parent_sha256": sha.get(pid),
                "candidate_sha256": sha.get(pid),
                "expected_outcome": "tie",
                "source": "iclr2022",
                "notes": "same document in both slots",
            }
            for pid in sorted(dev)
        ],
    )

    rng.shuffle(dev_rej)
    # "candidate" = accepted paper; different papers, so this is only a coarse sanity probe
    write_jsonl(
        os.path.join(args.out, "probe_cross.jsonl"),
        [
            {
                "pair_id": f"cross_{a}_{r}",
                "category": "clear_improvement",
                "parent_ref": r,
                "candidate_ref": a,
                "expected_outcome": "candidate_win",
                "source": "iclr2022",
                "notes": "accepted vs rejected, different papers",
            }
            for a, r in zip(sorted(dev_acc), dev_rej, strict=True)
        ],
    )

    def count(split):
        sel = [p for p in papers if p["split"] == split]
        return {"n": len(sel), "accept": sum(p["accept"] for p in sel)}

    readme = {
        "source": "SakanaAI/AI-Scientist review_iclr_bench (ratings_subset.tsv + iclr_parsed/*.txt)",
        "venue": "ICLR 2022 (OpenReview)",
        "seed": SEED,
        "total": len(papers),
        "decisions": {d: sum(p["decision"] == d for p in papers) for d in sorted({p["decision"] for p in papers})},
        "splits": {"dev": count("dev"), "test": count("test")},
        "probes": {"identity": len(dev), "cross": min(len(dev_acc), len(dev_rej))},
        "limitations": [
            "Labels are absolute accept/reject on different papers, not parent/candidate versions of one paper.",
            "Usable for L1 single-version rubric calibration (AUC / balanced accuracy vs decision, "
            "correlation with mean rating).",
            "For L2 pairwise only as probes: identity pairs "
            "measure position bias, cross pairs are a coarse "
            "sanity check.",
            "Human-annotated version pairs (improvement / "
            "degradation / equivalent rewrite / factual corruption) "
            "still need to be built.",
            "Text is AI Scientist's PDF-to-text parse; figures and tables are lost.",
            "Papers and reviews are public and may be in judge-model pretraining data (contamination risk).",
        ],
    }
    write_json(os.path.join(args.out, "README.json"), readme)
    fields = ("total", "decisions", "splits", "probes")
    console_summary = {key: readme.get(key) for key in fields}
    write_json_record(sys.stdout, console_summary, indent=2)
    return readme


if __name__ == "__main__":
    main()
