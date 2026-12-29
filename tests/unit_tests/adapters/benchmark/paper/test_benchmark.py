# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task preparation, grading, and pairwise caching for Paper benchmarks."""

import hashlib
import json

import pytest

from corsi.adapters.benchmark.paper.benchmark import PaperJudgeBenchmark
from corsi.adapters.benchmark.paper.judge import pairwise, rubric
from corsi.adapters.benchmark.paper.pairwise_evaluator import PaperPairwiseEvaluator
from corsi.adapters.target.paper import PaperSnapshotTarget
from corsi.contracts.benchmark import AdapterError, aggregate_scores, validate_metrics
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.configuration import ConfigurationError
from corsi.substrate.preparation import ScoringContext
from tests.unit_tests.adapters.benchmark.paper.prepared_run import CASE, RUN_ID, make_paper_run

SECTIONS = [f"sections/{n}.tex" for n in ("introduction", "related", "method", "experiments", "conclusion")]
EXECUTION_ID = "paper-judge-tests"


pytestmark = pytest.mark.unit


class Recording:
    """Wraps a fake client and records every prompt it receives."""

    def __init__(self, inner):
        self.inner, self.prompts = inner, []
        self.provider, self.model = inner.provider, inner.model

    def decoding(self):
        return self.inner.decoding()

    def complete(self, messages, timeout):
        self.prompts.append("\n".join(m["content"] for m in messages))
        return self.inner.complete(messages, timeout)


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_EXECUTION_ID", EXECUTION_ID)
    return make_paper_run(tmp_path)


def scoring_context(run, **changes):
    config = dict(run["config"], **changes)
    return ScoringContext(
        run["prepared"],
        config,
        directory=run["dir"],
        run_id=RUN_ID,
        root_id=run["root"].snapshot_id,
    )


def bench(run, rubric_client=None, pairwise_client=None):
    rc = rubric_client or Recording(rubric.FakeRubricJudge("length"))
    pc = pairwise_client or Recording(pairwise.FakePairwiseJudge("longer"))
    g = run["prepared"]["conditions"]["grading"]
    b = PaperJudgeBenchmark(
        scoring_context(run),
        g,
        clients={"gate": (rc, pc), "sealed": (rc, pc)},
    )
    return b, rc, pc


def compare(b, run, parent=None, candidate=None):
    parent, candidate = parent or run["root"], candidate or run["child"]
    return PaperPairwiseEvaluator(b).compare(
        parent.snapshot_id,
        candidate.snapshot_id,
        context=dict(run_id=RUN_ID, attempt_id="attempt-0", split="gate", seed=0),
    )


def grade(b, run, task_id, snapshot):
    task = run["tasks"][task_id]
    target = PaperSnapshotTarget(run["dir"])
    out = target.execute(snapshot.snapshot_id, task, timeout=30)
    return b.grade(task, _execution_result(out, task, snapshot.snapshot_id, target), timeout=600)


def report_prefix(kind):
    scope = hashlib.sha256(EXECUTION_ID.encode()).hexdigest()
    return f"grading-evidence/{scope}/paper-judge/{kind}-"


def test_prepare_tasks_and_contract(run):
    p = run["prepared"]
    assert [t["task_id"] for t in p["tasks"]] == [f"train:{s}" for s in SECTIONS] + [
        "gate:paper",
        "sealed:paper",
    ]
    assert all(t["repetition"] == 0 for t in p["tasks"])
    c = p["conditions"]
    assert [task["split"] for task in p["tasks"]] == ["train"] * len(SECTIONS) + ["val", "test"]
    assert set(c["metrics"]) == set(PaperJudgeBenchmark.metrics)
    validate_metrics(c["metrics"])
    assert {key: metric["failure_score"] for key, metric in c["metrics"].items()} == dict(
        l1_composite=0,
        l1_general=0,
        l1_experiment=0,
        l1_dispersion_flag=1,
        l1_valid=0,
    )
    assert c["primary_metric"] == "l1_composite"
    assert c["grading"]["conditions"]["train"]["rubric"]["settings"]["rubric_samples"] == 1
    assert c["grading"]["settings"]["rubric_samples"] == 2
    again = PaperJudgeBenchmark.prepare(run["config"], None)
    assert again["conditions"]["runtime_id"] == c["runtime_id"]  # deterministic preparation
    b = PaperJudgeBenchmark.create(run["prepared"], scoring_context(run))
    assert b.grading == run["prepared"]["conditions"]["grading"]
    with pytest.raises(ValueError, match="l1_samples"):
        PaperJudgeBenchmark.create(run["prepared"], scoring_context(run, l1_samples=3))


def test_config_validation(tmp_path, monkeypatch):
    with pytest.raises(ConfigurationError):
        PaperJudgeBenchmark.resolve_config({}, base_dir=tmp_path)
    with pytest.raises(ConfigurationError):
        PaperJudgeBenchmark.resolve_config(dict(paper="p", typo=1), base_dir=tmp_path)
    with pytest.raises(ConfigurationError):
        PaperJudgeBenchmark.resolve_config(dict(paper="p", pairwise_anchor=True), base_dir=tmp_path)
    cfg = PaperJudgeBenchmark.resolve_config(dict(paper="case"), base_dir=tmp_path)
    assert cfg["paper"] == str((tmp_path / "case").resolve()) and cfg["l1_samples"] == 5
    monkeypatch.delenv("CORSI_JUDGE_MODEL", raising=False)
    with pytest.raises(ValueError, match="CORSI_JUDGE_MODEL"):
        PaperJudgeBenchmark.prepare(dict(cfg, paper=str(CASE)), None)
    monkeypatch.setenv("CORSI_JUDGE_MODEL", "some-model")
    monkeypatch.setenv("CORSI_JUDGE_BASE_URL", "http://judge.invalid/v1")
    judges = PaperJudgeBenchmark.prepare(dict(cfg, paper=str(CASE)), None)["conditions"]["grading"]["judges"]
    assert judges["gate"]["model"] == "some-model" and judges["sealed"] == judges["gate"]
    assert "judge.invalid" not in json.dumps(judges)  # only env-variable names are recorded


def test_gate_l1_scores_and_artifact_without_pairwise_calls(run):
    b, rc, pc = bench(run)
    r = grade(b, run, "gate:paper", run["child"])
    s = r["scores"]
    assert set(s) == set(PaperJudgeBenchmark.metrics)
    assert s["l1_valid"] == 1 and s["l1_dispersion_flag"] == 0
    assert s["l1_composite"] > 0 and s["l1_general"] > 0 and s["l1_experiment"] > 0
    assert len(rc.prompts) == 4 and pc.prompts == []  # 2 samples x 2 families; L2 is the pairwise port's job
    assert len(r["artifacts"]) == 1
    ref = r["artifacts"][0]
    assert set(ref) == {"path", "sha256"} and ref["path"].startswith(report_prefix("rubric"))
    assert hashlib.sha256((run["dir"] / ref["path"]).read_bytes()).hexdigest() == ref["sha256"]
    usage = r["token_usage"]
    assert {"usage", "provider", "model"} <= set(usage) and usage["call_count"] == 4 and usage["complete"]
    assert "public_feedback" not in r  # gate/sealed reports stay private


def test_pairwise_evaluator_compares_candidate_with_parent(run):
    b, rc, pc = bench(run)
    r = compare(b, run)
    assert r["outcome"] == "candidate_win"  # fake "longer" prefers the longer child
    assert r["l2_reference"] == "parent" and len(pc.prompts) == 2 and rc.prompts == []  # bidirectional, no L1
    assert set(r["dimension_outcomes"]) == set(pairwise.RUBRIC_V1)
    assert r["lengths"]["candidate"] > r["lengths"]["parent"]
    ref = r["report"]
    assert ref["path"].startswith(report_prefix("pairwise"))
    data = (run["dir"] / ref["path"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == ref["sha256"]
    pair = json.loads(data)
    assert pair["l2_reference"] == "parent" and pair["attempt_id"] == "attempt-0"
    assert (pair["parent_snapshot_id"], pair["candidate_snapshot_id"]) == (
        run["root"].snapshot_id,
        run["child"].snapshot_id,
    )
    assert pair["conditions_id"] == pairwise.conditions_id(
        run["prepared"]["conditions"]["grading"]["conditions"]["gate"]["pairwise"]
    )
    usage = r["token_usage"]
    assert {"usage", "provider", "model"} <= set(usage) and usage["call_count"] == 2 and usage["model"] == pc.model
    reverse = compare(b, run, parent=run["child"], candidate=run["root"])
    assert reverse["outcome"] == "parent_win"


def test_pairwise_evaluator_from_runtime_and_cache(run):
    runtime = dict(run["runtime"], benchmark_config=run["config"])
    assert PaperPairwiseEvaluator.normalize_config({}, base_dir=run["dir"]) == dict(
        skip_when_l1_rejects=True, l1_min_delta=0.0
    )
    ev = PaperPairwiseEvaluator.from_runtime({}, runtime)
    assert ev.benchmark.grading == run["prepared"]["conditions"]["grading"]
    with pytest.raises(ValueError, match="l1_samples"):
        PaperPairwiseEvaluator.from_runtime({}, dict(runtime, benchmark_config=dict(run["config"], l1_samples=3)))
    b, _, pc = bench(run)
    first = compare(b, run)
    b2, _, pc2 = bench(run)
    second = compare(b2, run)
    assert second["outcome"] == first["outcome"] and pc2.prompts == [] and "token_usage" not in second


@pytest.mark.parametrize("bad", [dict(x=1), dict(skip_when_l1_rejects="yes"), dict(l1_min_delta=-1)])
def test_pairwise_evaluator_rejects_invalid_config(tmp_path, bad):
    with pytest.raises(ConfigurationError):
        PaperPairwiseEvaluator.normalize_config(bad, base_dir=tmp_path)


def test_invalid_or_noisy_rubric_reports_status_and_dispersion(run):
    b, _, pc = bench(run, rubric_client=Recording(rubric.FakeRubricJudge("invalid")))
    r = grade(b, run, "gate:paper", run["child"])
    assert r["scores"] == dict(l1_composite=0.0, l1_general=0.0, l1_experiment=0.0, l1_dispersion_flag=1, l1_valid=0)
    assert pc.prompts == []
    assert r["token_usage"]["call_count"] > 0  # failed attempts are still billed

    noisy_bench, _, _ = bench(run, rubric_client=Recording(rubric.FakeRubricJudge("noisy", seed=3)))
    noisy_bench.grading = dict(
        noisy_bench.grading, settings=dict(noisy_bench.grading["settings"], rubric_samples=5)
    )
    noisy = grade(noisy_bench, run, "sealed:paper", run["child"])
    assert noisy["scores"]["l1_valid"] == 1 and noisy["scores"]["l1_dispersion_flag"] == 1


def test_train_section_feedback(run):
    b, rc, pc = bench(run)
    r = grade(b, run, "train:sections/introduction.tex", run["root"])
    s = r["scores"]
    assert s["l1_valid"] == 1 and s["l1_experiment"] == 0.0 and set(s) == set(PaperJudgeBenchmark.metrics)
    assert s["l1_composite"] == s["l1_general"] > 0
    assert len(rc.prompts) == 1 and pc.prompts == []  # general family, one sample
    fb = r["public_feedback"]
    assert fb["section"] == "sections/introduction.tex" and fb["judge_status"] == "scored"
    assert any("zhang2024prune" in w for w in fb["l0_warnings"])  # L0 soft warning (planted undefined cite)
    assert set(fb["general"]) == set(rubric.GENERAL_DIMENSIONS)
    other = grade(b, run, "train:sections/method.tex", run["root"])
    assert not any("zhang2024prune" in w for w in other["public_feedback"]["l0_warnings"])


def test_judge_inputs_carry_no_identifiers(run):  # PAPER-V20
    b, rc, pc = bench(run)
    grade(b, run, "gate:paper", run["child"])
    compare(b, run)
    grade(b, run, "train:sections/conclusion.tex", run["child"])
    forbidden = [
        run["root"].snapshot_id,
        run["child"].snapshot_id,
        RUN_ID,
        "sections/",
        "main.tex",
        "refs.bib",
        "evidence/",
        "CO-RSI",
        "corsi",
    ]
    for prompt in rc.prompts + pc.prompts:
        assert not [f for f in forbidden if f in prompt]


def test_grade_rejects_failed_or_mismatched_output(run):
    b, _, _ = bench(run)
    task = run["tasks"]["gate:paper"]
    snapshot_id = run["root"].snapshot_id
    target = PaperSnapshotTarget(run["dir"])
    failed = _execution_result(dict(status="failed", output=None, elapsed=0), task, snapshot_id, target)
    with pytest.raises(AdapterError, match="did not complete"):
        b.grade(task, failed, timeout=60)
    out = target.execute(snapshot_id, run["tasks"]["sealed:paper"], timeout=30)
    with pytest.raises(AdapterError, match="identity"):
        _execution_result(out, task, snapshot_id, target)
    a = dict(l1_composite=4, l1_general=4, l1_experiment=4, l1_dispersion_flag=0, l1_valid=1)
    z = dict(l1_composite=6, l1_general=6, l1_experiment=6, l1_dispersion_flag=1, l1_valid=0)
    out = aggregate_scores(run["prepared"]["conditions"]["metrics"], [a, z])
    assert out == dict(l1_composite=5, l1_general=5, l1_experiment=5, l1_dispersion_flag=1, l1_valid=0)


def gate_projection(composite, valid=1, flag=0):
    return dict(metrics=dict(l1_composite=composite, l1_valid=valid, l1_dispersion_flag=flag))


@pytest.mark.parametrize(
    "cand,parent,reason",
    [
        (gate_projection(5.0, flag=1), gate_projection(4.0), "reject:dispersion"),
    ],
)
def test_pairwise_skipped_when_l1_already_rejects(run, cand, parent, reason):
    from examples.paper_refinement.src.gate import admit

    b, _, pc = bench(run)
    ctx = dict(
        run_id=RUN_ID,
        attempt_id="attempt-0",
        split="gate",
        seed=0,
        candidate_gate=cand,
        parent_gate=parent,
    )
    r = PaperPairwiseEvaluator(b).compare(run["root"].snapshot_id, run["child"].snapshot_id, context=ctx)
    assert r == dict(outcome="skipped", l2_reference="parent", skipped_because=reason)
    candidate_val = dict(cand, split="val", complete=True)
    parent_val = dict(parent, split="val", complete=True)
    decision = admit(candidate_val, parent_val, pairwise=r, ctx=None)
    assert not decision.accepted and decision.reason.startswith(reason)
    assert '"l2": "skipped"' in decision.reason
    assert pc.prompts == []
    assert not list(run["dir"].glob(f"{report_prefix('pairwise')}*"))


def test_pairwise_runs_when_l1_passes_or_skip_disabled(run):
    b, _, pc = bench(run)
    ctx = dict(
        run_id=RUN_ID,
        attempt_id="attempt-0",
        split="gate",
        seed=0,
        candidate_gate=gate_projection(5.0),
        parent_gate=gate_projection(4.0),
    )
    assert (
        PaperPairwiseEvaluator(b).compare(run["root"].snapshot_id, run["child"].snapshot_id, context=ctx)["outcome"]
        == "candidate_win"
    )
    b2, _, pc2 = bench(run)
    rejected = dict(ctx, candidate_gate=gate_projection(3.0))
    off = PaperPairwiseEvaluator(b2, skip_when_l1_rejects=False)
    assert (
        off.compare(run["root"].snapshot_id, run["child"].snapshot_id, context=rejected)["outcome"] == "candidate_win"
    )
    # a looser evaluator delta lets a no-gain candidate through to L2
    loose = PaperPairwiseEvaluator(b2, l1_min_delta=0.5)
    assert (
        loose.compare(
            run["root"].snapshot_id,
            run["child"].snapshot_id,
            context=dict(ctx, candidate_gate=gate_projection(4.0)),
        )["outcome"]
        == "candidate_win"
    )
