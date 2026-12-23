# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Calibration runners end to end with fake judges on a synthetic review_iclr_bench layout."""

import csv
import json

import pytest

from corsi.adapters.benchmark.paper.judge.calibration import (
    build_iclr_manifest,
    run_pairwise,
    run_rubric,
)
from corsi.adapters.benchmark.paper.judge.calibration.common import (
    auc,
    balanced_acc_at_median,
    pearson,
    spearman,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def bench(tmp_path):
    root = tmp_path / "bench"
    (root / "iclr_parsed").mkdir(parents=True)
    rows = []
    for i in range(6):
        accept = i < 3
        pid = f"P{i}"
        body = "Method and results sentence. " * (800 if accept else 50)
        (root / "iclr_parsed" / f"{pid}.txt").write_text(f"Title {i}\n\nAbstract\n{body}\n", encoding="utf-8")
        rows.append(
            {
                "paper_id": pid,
                "decision": "Accept (Poster)" if accept else "Reject",
                "0": str(6 + accept * 2),
                "1": str(5 + accept * 2),
                "2": "",
            }
        )
    with open(root / "ratings_subset.tsv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["paper_id", "decision", "0", "1", "2"], delimiter="\t")
        w.writeheader()
        w.writerows(rows)
    out = tmp_path / "data"
    build_iclr_manifest.main(["--bench", str(root), "--out", str(out), "--dev-per-class", "2"])
    return out


def _jsonl(path):
    return [json.loads(line) for line in open(path, encoding="utf-8")]


def test_manifest_split_and_probes(bench):
    papers = _jsonl(bench / "manifest.jsonl")
    assert len(papers) == 6
    dev = [p for p in papers if p["split"] == "dev"]
    assert len(dev) == 4 and sum(p["accept"] for p in dev) == 2
    assert papers[0]["mean_rating"] == 7.5 and papers[0]["n_reviews"] == 2
    ident = _jsonl(bench / "probe_identity.jsonl")
    assert len(ident) == 4
    assert all(
        p["parent_snapshot_id"] != p["candidate_snapshot_id"] and p["parent_sha256"] == p["candidate_sha256"]
        for p in ident
    )
    assert len(_jsonl(bench / "probe_cross.jsonl")) == 2
    readme = json.loads((bench / "README.json").read_text())
    assert readme["splits"] == {"dev": {"n": 4, "accept": 2}, "test": {"n": 2, "accept": 1}}


def test_rubric_runner_summary_and_resume(bench, tmp_path, capsys):
    out = tmp_path / "l1"
    argv = [
        "--manifest",
        str(bench / "manifest.jsonl"),
        "--out",
        str(out),
        "--judge",
        "fake:length",
        "--iclr-blind",
    ]
    s = run_rubric.main(argv)
    output = capsys.readouterr()
    assert json.loads(output.out)["n"] == s["n"]
    assert "run_id=" in output.err and "last=" in output.err
    assert s["n"] == s["n_scored"] == 4
    assert s["length_baseline"]["auc_accept"] == 1.0
    assert s["metrics"]["composite"]["auc_accept"] == 1.0
    assert s["calls"]["billed"] == 4 * 2 * 5 and s["calls"]["status"]["ok"] == 40
    tu = s["token_usage"]
    assert tu["provider"] == "fake" and tu["complete"] is True and tu["call_count"] == 40
    assert tu["usage"]["output_tokens"] == 40 * 200

    again = run_rubric.main(argv)
    assert again["calls"]["billed"] == 40 and again["calls"]["total"] == 40  # nothing re-run
    assert len(_jsonl(out / "reports.jsonl")) == 4
    cond = json.loads((out / "conditions.json").read_text())
    assert cond["conditions_id"] == s["conditions_id"] and cond["subset"] == "dev"


def test_pairwise_runner_probes(bench, tmp_path, capsys):
    out = tmp_path / "l2"
    s = run_pairwise.main(
        [
            "--pairs",
            str(bench / "probe_identity.jsonl"),
            str(bench / "probe_cross.jsonl"),
            "--manifest",
            str(bench / "manifest.jsonl"),
            "--out",
            str(out),
            "--judge",
            "fake:longer",
            "--probe-model-on-identical",
        ]
    )
    output = capsys.readouterr()
    assert json.loads(output.out)["n"] == s["n"]
    assert "run_id=" in output.err and "last=" in output.err
    assert s["n"] == 6 and s["agreement"] == 1.0
    assert s["by_category"]["position_induction"]["counts"]["tie"] == 4
    assert s["by_category"]["clear_improvement"]["agreement_with_expected"] == 1.0
    assert s["length_baseline"]["agreement"] == 1.0
    assert s["calls"]["billed"] == 12 and s["token_usage"]["call_count"] == 12
    assert s["slot_preference"]["ok_calls"] == 12

    bad_out = tmp_path / "l2bad"
    argv = [
        "--pairs",
        str(bench / "probe_cross.jsonl"),
        "--manifest",
        str(bench / "manifest.jsonl"),
        "--out",
        str(bad_out),
        "--max-attempts",
        "1",
    ]
    bad = run_pairwise.main(argv + ["--judge", "fake:invalid"])
    assert bad["counts"]["invalid"] == 2
    bad2 = run_pairwise.main(argv + ["--judge", "fake:invalid"])
    assert bad2["calls"]["total"] == 8  # invalid reports are retried on rerun


def test_metrics():
    assert auc([1, 2, 3, 4], [0, 0, 1, 1]) == 1.0
    assert auc([1, 1], [0, 1]) == 0.5
    assert auc([1, 2], [1, 1]) is None
    assert balanced_acc_at_median([1, 2, 3, 4], [0, 0, 1, 1]) == 1.0
    assert pearson([1, 2, 3], [2, 4, 6]) == 1.0
    assert spearman([1, 2, 3], [1, 8, 27]) == 1.0
    assert pearson([1, 1, 1], [1, 2, 3]) is None


@pytest.mark.parametrize(
    ("metric", "left", "right"),
    [
        (auc, [1, 2, 3], [0, 1]),
    ],
)
def test_metrics_require_one_label_per_observation(metric, left, right):
    with pytest.raises(ValueError, match=f"{len(left)} and {len(right)}"):
        metric(left, right)


def test_preflight_rejects_late_invalid_pair_without_any_calls(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.paper.judge.pairwise import FakePairwiseJudge

    client = FakePairwiseJudge("first")
    monkeypatch.setattr(run_pairwise, "make_client", lambda args: client)
    text = tmp_path / "doc.txt"
    text.write_text("same text")
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps(dict(paper_id="a", text_path=str(text))) + "\n")
    pairs = tmp_path / "pairs.jsonl"
    rows = [
        dict(pair_id="valid", parent_ref="a", candidate_ref="a", parent_snapshot_id="p", candidate_snapshot_id="c"),
        dict(pair_id="invalid", parent_ref="a", candidate_ref="a"),
    ]
    pairs.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(ValueError, match="must differ"):
        run_pairwise.main(["--pairs", str(pairs), "--manifest", str(manifest), "--out", str(tmp_path / "out")])
    assert client.calls == 0


def test_rule_summary_keeps_model_call_count_zero(tmp_path):
    text = tmp_path / "doc.txt"
    text.write_text("identical")
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps(dict(paper_id="a", text_path=str(text))) + "\n")
    pairs = tmp_path / "pairs.jsonl"
    pairs.write_text(
        json.dumps(
            dict(
                pair_id="same",
                parent_ref="a",
                candidate_ref="a",
                parent_snapshot_id="p",
                candidate_snapshot_id="c",
                expected_outcome="tie",
            )
        )
        + "\n"
    )
    summary = run_pairwise.main(
        ["--pairs", str(pairs), "--manifest", str(manifest), "--out", str(tmp_path / "out"), "--judge", "fake:first"]
    )
    assert summary["exact_text_decisions"] == 1
    assert summary["model_comparisons"] == 0
    assert summary["calls"]["billed"] == 0
    assert summary["slot_preference"]["ok_calls"] == 0
