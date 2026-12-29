# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pairing keys follow Task conditions and audited initial transfer resources."""

import json

import pytest
import yaml

from corsi.contracts.models import FileState
from corsi.report import catalog as catalog
from corsi.report import comparison as comparison
from corsi.report import publication
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.unit_tests.reports.pair_conditions import (
    commit_preparation,
    config,
    finished,
    identities,
    prepared,
    transfer_fixture,
)

pytestmark = pytest.mark.unit


def read_catalog(root, reports, monkeypatch):
    by_run = {}
    for experiment, report in reports.items():
        run = experiment / "run"
        store = SnapshotStore(run, FileRules(lambda _: True, "catalog fixture"))
        source = (experiment / "input/source/prompts/system.md").read_bytes()
        initial = store.save(build_snapshot({"prompts/system.md": FileState(source)}))
        selected = initial
        if report["selected_version"] != report["root_id"]:
            selected = store.save(build_snapshot({"prompts/system.md": FileState(b"edited")}, parent=initial))
        by_run[run] = dict(
            report,
            root_id=initial.snapshot_id,
            selected_version=selected.snapshot_id,
            evaluations=[dict(evaluation, snapshot_id=selected.snapshot_id) for evaluation in report["evaluations"]],
        )
    monkeypatch.setattr(publication, "read_report", by_run.__getitem__)
    result = catalog.catalog_index(root)
    assert not result["unreadable"], result["unreadable"]
    assert result["experiments"] == len(reports)
    return (root / "README.md").read_text(encoding="utf-8"), result["comparisons"]


def test_two_output_budgets_find_their_own_baseline(tmp_path, monkeypatch):
    identities(monkeypatch)
    reports = {}
    for tokens in (16384, 32768):
        for kind, attempts in (("baseline", 0), ("evolution", 1)):
            value = config(tokens, name=f"{kind}-{tokens}", attempts=attempts)
            root = prepared(tmp_path / value["name"], value)
            reports[root] = finished(0.5 if not attempts else 0.75, frozen=not attempts)
    text, proofs = read_catalog(tmp_path, reports, monkeypatch)
    assert len(proofs) == 2 and all(p["passed"] for p in proofs)
    assert {(p["baseline"], p["candidate"]) for p in proofs} == {
        ("baseline-16384", "evolution-16384"),
        ("baseline-32768", "evolution-32768"),
    }
    assert "基线不唯一" not in text


@pytest.mark.parametrize(
    ("has_runtime_evidence", "image_match", "reason"),
    [
        (True, "different", "image-experiment / image-retry"),
        (False, "unknown", "缺少逐题证据"),
    ],
)
def test_recipe_branch_compare_requires_matching_scored_task_images(
    tmp_path, monkeypatch, has_runtime_evidence, image_match, reason
):
    from corsi.report import recipe_comparison

    baseline, candidate = tmp_path / "experiment", tmp_path / "retry"
    for receipt, image in (
        (baseline / "reports/local-broker.json", "baseline-broker"),
        (candidate / "runtime/local-broker.json", "retry-broker"),
    ):
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps({"broker_image": image}), encoding="utf-8")
    (candidate / "archive.jsonl").touch()
    lineage = {"branched_from": {"source_run_id": "baseline", "checkpoint_id": "round:3"}}
    reports = {}
    for path, identity in ((baseline, "baseline"), (candidate, "retry")):
        report = finished()
        report["run_id"] = identity
        report["evaluations"][0]["evaluation_id"] = "test-audit"
        report["evaluations"][0]["conditions"]["grader"] = "swebench:4.1.0"
        reports[path] = report
    reports[candidate]["branch"] = lineage

    def scored(root, report, evaluation_id):
        if not has_runtime_evidence:
            return None
        trace = [
            dict(type="task_container", image_id="image-" + root.name),
            dict(type="trusted_model_gateway", records=[dict(model="model")]),
        ]
        item = dict(
            status="graded",
            score_source="graded",
            calls=[dict(stage="execute", result=dict(output=dict(trace=trace))), dict(stage="grade", result={})],
        )
        return dict(split="test", items=[item])

    monkeypatch.setattr(recipe_comparison, "committed_evaluation", scored)
    result = catalog.compare(baseline, candidate, reports)
    assert result["candidate"]["branch"] == lineage
    if has_runtime_evidence:
        assert result["baseline"]["task_runtime"]["broker_image"] == "baseline-broker"
        assert result["candidate"]["task_runtime"]["broker_image"] == "retry-broker"
    assert result["task_images_match"] == image_match
    assert not result["passed"] and reason in result["message"]
    assert "delta" not in result


@pytest.mark.parametrize(
    "change",
    [None, "max_tokens", "max_calls", "max_turns", "timeout", "source_build_identity"],
)
def test_recipe_branch_compare_uses_the_committed_target_binding(tmp_path, monkeypatch, change):
    value = config()
    baseline, branch_root = (prepared(tmp_path / name, value, commit=False) for name in ("experiment", "recipe"))
    for root in (baseline, branch_root):
        path = root / "input/recipe.yaml"
        recipe = yaml.safe_load(path.read_text())
        recipe["target"]["source"] = str(root / "input/source")
        adapter = recipe["target"]["adapter"]
        if root == branch_root:
            adapter.update(module="corsi.adapters.target.local", name="LocalTarget")
        adapter["config"].update(
            backend="jiuwenswarm-source",
            max_calls=10,
            source_environment=str(root / "setup"),
            source_build_identity={"files_sha256": "fixed"},
        )
        if root == branch_root and change:
            old = adapter["config"][change]
            adapter["config"][change] = old + 1 if isinstance(old, int) else {"files_sha256": "changed"}
        path.write_text(yaml.safe_dump(recipe))
        commit_preparation(root, value["benchmark"]["config"]["counts"])

    # The generated YAML can change after the run without changing the committed execution binding.
    (branch_root / "input/recipe.yaml").write_bytes((baseline / "input/recipe.yaml").read_bytes())
    branch = branch_root / "run"
    reports = {baseline: finished(frozen=True), branch: finished(0.75)}
    for report in reports.values():
        report["evaluations"][0]["evaluation_id"] = "test-audit"
    monkeypatch.setattr(comparison, "actual_target_models", lambda *_: {("fixture", "same")})
    result = catalog.compare(baseline, branch, reports)
    if change is None:
        assert result["passed"] and result["delta"] == 0.25
    else:
        assert not result["passed"] and "冻结的 Target 执行配置不同" in result["message"]
        assert "delta" not in result


@pytest.mark.parametrize(
    "change",
    ["resources", "prepared_target"],
)
def test_conditions_do_not_merge_distinct_execution_inputs(tmp_path, monkeypatch, change):
    identities(monkeypatch)
    left, right = config(), config(attempts=1)
    baseline, candidate = (
        prepared(tmp_path / "baseline", left),
        prepared(tmp_path / "candidate", right, change=change),
    )
    a, b = finished(frozen=True), finished(0.75)
    if change == "resources":
        (candidate / "input/source/prompts/system.md").write_bytes(b"other initial")
    elif change == "model":
        b["model"] = "different"
    elif change == "prepared_target":
        recipe = yaml.safe_load((candidate / "input/recipe.yaml").read_text())
        recipe["target"]["adapter"]["config"]["max_tokens"] = 7
        (candidate / "input/recipe.yaml").write_text(yaml.safe_dump(recipe))
        assert catalog.pair_condition(baseline, left, a) != catalog.pair_condition(candidate, right, b)
        result = catalog.compare(baseline, candidate, {baseline: a, candidate: b})
        assert not result["passed"] and "delta_percentage_points" not in result
        return
    assert catalog.pair_condition(baseline, left, a) != catalog.pair_condition(candidate, right, b)


def test_frozen_transfer_groups_with_audited_source_initial_resources(tmp_path, monkeypatch):
    from corsi.application import verify_experiment_pair

    baseline, candidate, left, right, source_report, provenance = transfer_fixture(tmp_path, monkeypatch)
    from corsi.report import reporting

    def read_transfer(path):
        report = reporting.read_report(path)
        return dict(report, selected_version=report["root_id"])

    monkeypatch.setattr(verify_experiment_pair, "read_report", read_transfer)
    result = verify_experiment_pair.verify(baseline, candidate, source_run=tmp_path / "source/run")
    assert result["passed"] and result["mode"] == "frozen_transfer"
    assert result["model_calls"] == 0
    assert result["source_selected_version"] == provenance["selected_version"]
    assert result["source_selected_initial"] is False
    assert result["changed_input_files"] == sorted(provenance["files"])
    a, b = finished(frozen=True), finished(0.75, frozen=True)
    assert catalog.pair_condition(baseline, left, a) == catalog.pair_condition(candidate, right, b)
    assert comparison.tree(baseline / "input/source") != comparison.tree(candidate / "input/source")
    _, proofs = read_catalog(tmp_path, {baseline: a, candidate: b}, monkeypatch)
    assert len(proofs) == 1 and proofs[0]["passed"] and proofs[0]["mode"] == "frozen_transfer"


@pytest.mark.parametrize("change", ["provenance", "incomplete"])
def test_frozen_transfer_without_fresh_complete_evidence_has_no_gain(tmp_path, monkeypatch, change):
    baseline, candidate, left, right, source_report, proof = transfer_fixture(tmp_path, monkeypatch)
    a, b = finished(frozen=True), finished(0.75, frozen=True)
    if change == "source_model":
        source_report["model"] = "changed source model"
    elif change == "provenance":
        recorded = dict(proof, selected_version="stale")
        (candidate / "input/transfer-provenance.json").write_text(json.dumps(recorded))
    elif change == "source_unavailable":
        from corsi.application import resource_transfer

        def unavailable(*_):
            raise ValueError("source unavailable")

        monkeypatch.setattr(resource_transfer, "selected_resources", unavailable)
        (candidate / "reports/pair-audit.json").write_text('{"passed":true}')
    elif change == "incomplete":
        b["evaluations"][0]["complete"] = False
    else:
        b["evaluations"].append(dict(split="val"))
    result = catalog.compare(baseline, candidate, {baseline: a, candidate: b})
    assert not result["passed"] and "delta_percentage_points" not in result


@pytest.mark.parametrize(
    ("changed", "diagnostic"),
    [
        ("members", "task members"),
        ("public_input", "task members"),
        ("private", "private scoring"),
        ("scoring", "scoring or execution"),
    ],
)
def test_pair_checks_members_and_private_hashes_without_materialized_dataset(tmp_path, monkeypatch, changed, diagnostic):
    identities(monkeypatch)
    baseline = prepared(tmp_path / "baseline", config())
    candidate = prepared(tmp_path / changed, config(attempts=1), change=changed)
    with pytest.raises(ValueError, match=diagnostic):
        comparison.check_inputs(baseline, candidate)


def test_ace_train_artifact_does_not_prevent_pairing_under_same_scoring(tmp_path, monkeypatch):
    identities(monkeypatch)
    baseline = prepared(tmp_path / "baseline", config())
    candidate = prepared(tmp_path / "ace", config(attempts=1), change="ace")
    unrelated = prepared(tmp_path / "unrelated", config(), change="runtime")
    reports = {
        baseline: finished(frozen=True),
        candidate: finished(runtime=comparison.benchmark_condition(candidate)["runtime"]),
        unrelated: finished(frozen=True, runtime="different-run"),
    }
    _, proofs = read_catalog(tmp_path, reports, monkeypatch)
    (proof,) = proofs
    assert proof["passed"] and proof["baseline"] == baseline.name
    reports[candidate]["evaluations"][0]["conditions"]["runtime"] = "unrelated"
    result = catalog.compare(baseline, candidate, reports)
    assert not result["passed"] and "runtime differs" in result["message"]


def test_saved_target_alias_pairs_without_rewriting_inputs(tmp_path):
    name, module, allowed = "LocalTarget", "corsi.adapters.target.local", True
    baseline = prepared(tmp_path / "baseline", config())
    candidate = prepared(tmp_path / "candidate", config(attempts=1))
    path = candidate / "input/recipe.yaml"
    recipe = yaml.safe_load(path.read_text())
    recipe["target"]["adapter"].update(module=module, name=name)
    path.write_text(yaml.safe_dump(recipe))
    before = path.read_bytes()
    if allowed:
        comparison.check_inputs(baseline, candidate)
        assert path.read_bytes() == before
        recipe["target"]["adapter"]["config"]["container_image"] = "different-image"
        path.write_text(yaml.safe_dump(recipe))
        with pytest.raises(ValueError, match="Prepared Task adapters differ"):
            comparison.check_inputs(baseline, candidate)
    else:
        with pytest.raises(ValueError, match="Prepared Task adapters differ"):
            comparison.check_inputs(baseline, candidate)
        assert path.read_bytes() == before
