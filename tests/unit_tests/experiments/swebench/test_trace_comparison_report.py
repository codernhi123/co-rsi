# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
from copy import deepcopy
from pathlib import Path

import pytest

from corsi.adapters.benchmark.swebench.reports import comparison as swebench_comparison


@pytest.fixture
def comparison(monkeypatch, tmp_path):
    condition = dict(grader="swebench:4.1.0", tasks=[["task", "content"]])
    usage = dict(
        known_calls=5,
        known_tokens=100,
        incomplete_usage=0,
        unknown_call_counts=0,
        incomplete_cost=0,
        currency="USD",
        cost_basis="estimate",
        known_cost="1.19",
        cost_unavailable=False,
    )
    arms = {}
    for name in ("baseline", "autonomous", "paired", "dsh-reference"):
        directory = tmp_path / name
        if name == "dsh-reference":
            directory = tmp_path / "paired" / name
        (directory / "reports").mkdir(parents=True)
        (directory / "reports/local-broker.json").write_text(
            json.dumps({"broker_image": "broker-id"}),
            encoding="utf-8",
        )
        trace = [
            dict(type="task_container", image_id="image-id"),
            dict(type="trusted_model_gateway", records=[dict(model="target-model")]),
        ]
        item = dict(
            task_id="task",
            status="graded",
            score_source="graded",
            repetition=0,
            scores={
                "resolved": int(name in ("paired", "dsh-reference")),
                "tokens": 100,
            },
            calls=[dict(stage="execute", result=dict(output=dict(trace=trace)))],
        )
        view = dict(root_id="root", run_id=name, usage=usage.copy(), evaluations=[])
        evaluation_id = "frozen-test" if name in ("baseline", "dsh-reference") else "test-audit"
        report = dict(
            split="test",
            complete=True,
            items=[item],
            conditions=condition,
            evaluation_id=evaluation_id,
            snapshot_id=name,
            metrics={},
        )
        arms[name] = directory, view, report

    reference_item = dict(
        task_id="task",
        content_id="content",
        repetition=0,
        evidence=dict(
            resolved=1,
            patch_sha256="patch-hash",
            trace=dict(path="trace", sha256="trace-hash"),
            grade=dict(path="grade", sha256="grade-hash"),
        ),
    )
    _, dsh_view, dsh_report = arms["dsh-reference"]
    dsh_view["reference_items"] = [reference_item]

    def read_reference(directory, expected_tasks, *, allow_subset=False):
        assert directory == arms["dsh-reference"][0]
        assert expected_tasks == {"task"}
        return dict(
            run_id=dsh_view["run_id"],
            evaluation_id=dsh_report["evaluation_id"],
            snapshot_id=dsh_report["snapshot_id"],
            items=dsh_view["reference_items"],
        )

    bound = deepcopy(read_reference(arms["dsh-reference"][0], {"task"}))
    arms["paired"][1]["operators"] = dict(diagnose=dict(config=dict(reference=bound)))

    def read_evaluation(directory, evaluation_id):
        arm = arms[Path(directory).name]
        if arm[2]["evaluation_id"] != evaluation_id:
            return arm[0], arm[1], arm[1]["validation_reports"][evaluation_id]
        return arm

    monkeypatch.setattr(swebench_comparison, "read_evaluation", read_evaluation)
    monkeypatch.setattr(swebench_comparison, "read_reference", read_reference)
    gate = dict(config=dict(maximum_token_ratio=2.0))
    config = dict(orchestrator=dict(operators=dict(gate=gate)))
    monkeypatch.setattr(swebench_comparison, "metadata", lambda _: dict(experiment=dict(config=config)))

    def compare(**options):
        return swebench_comparison.compare(*(arms[key][0] for key in ("baseline", "autonomous", "paired")), **options)

    return arms, compare


def test_score_variation_at_same_snapshot_is_not_an_evolution_gain(comparison):
    arms, compare = comparison
    arms["paired"][2]["snapshot_id"] = arms["autonomous"][2]["snapshot_id"]
    result = compare()
    assert result["paired_gains"] == 1
    assert result["same_selected_snapshot"]
    assert not result["observed_gain"]


def test_comparison_checks_actual_runtime_and_keeps_scores_visible(comparison):
    changed = "image"
    arms, compare = comparison
    directory, _, report = arms["paired"]
    trace = report["items"][0]["calls"][0]["result"]["output"]["trace"]
    if changed == "image":
        trace[0]["image_id"] = "different-image"
    elif changed == "missing":
        trace.pop()
    result = compare()
    expected = "unverified" if changed == "missing" else ("different" if changed else "matching_recorded_identities")
    assert result["test_runtime_match"] == expected
    assert result["paired_gains"] == 1
    assert result["observed_gain"] is (changed is None)
    assert result["comparison_scope"] == "method_package"


def test_comparison_aggregates_child_usage_without_zeroing_unknown_cost(comparison):
    arms, compare = comparison
    assert compare()["method_usage"]["paired_including_dsh_reference"]["cost"] == "2.38"
    arms["dsh-reference"][1]["usage"].update(incomplete_cost=1, cost_unavailable=True)
    result = compare()
    assert result["method_usage"]["paired_including_dsh_reference"] == dict(
        known_calls=10,
        known_tokens=200,
        incomplete_usage=0,
        unknown_call_counts=0,
        incomplete_cost=1,
        cost=None,
        currency=None,
        cost_basis=None,
    )
    assert result["dsh_reference"]["run_id"] == "dsh-reference"
    assert result["dsh_reference"]["snapshot_id"] == "dsh-reference"
    assert result["dsh_reference"]["source"] == "verified_archive"


@pytest.mark.parametrize("field", ["run_id", "snapshot_id", "patch_sha256", "trace", "grade"])
def test_comparison_checks_child_against_committed_recipe_reference(comparison, field):
    arms, compare = comparison
    _, view, report = arms["dsh-reference"]
    if field == "run_id":
        view["run_id"] = "different-run"
    elif field == "snapshot_id":
        report["snapshot_id"] = "different-snapshot"
    else:
        view["reference_items"][0]["evidence"][field] = "different-artifact"
    with pytest.raises(ValueError, match="differs from the reference bound to the paired Recipe"):
        compare()


def test_historical_ahe_reference_can_be_reported_without_local_child(comparison, monkeypatch):
    arms, compare = comparison
    child = arms["dsh-reference"][0]
    child.rename(child.with_name("shared-elsewhere"))
    method = dict(use="ahe", operators={})
    config = dict(orchestrator=method, trace_reference=dict(archive_env="HISTORICAL_ARCHIVE"))
    monkeypatch.setattr(swebench_comparison, "metadata", lambda _: dict(experiment=dict(config=config)))
    monkeypatch.setenv("HISTORICAL_ARCHIVE", str(child.with_name("shared-elsewhere")))
    result = compare()
    assert result["dsh_reference"] == dict(
        run_id="dsh-reference",
        evaluation_id="frozen-test",
        snapshot_id="dsh-reference",
        source="historical_binding",
        scores=None,
        usage=None,
        runtime=None,
    )
    assert result["method_usage"]["paired_including_dsh_reference"] is None
    assert result["paired"]["usage"]["known_tokens"] == 100


def test_incomplete_validation_limits_comparison(comparison):
    arms, compare = comparison
    arms["paired"][1]["evaluations"].append(
        dict(
            evaluation_id="candidate-val",
            split="val",
            complete=False,
            metrics={},
            snapshot_id="candidate",
        )
    )
    result = compare()
    assert result["incomplete_validation"] == {"autonomous": [], "paired": ["candidate-val"]}
    assert result["paired_gains"] == 1
    assert not result["observed_gain"]


@pytest.mark.parametrize(
    "change",
    [
        None,
        "old_grade_path",
        "conditions",
        "manual",
    ],
)
def test_only_verified_ahe_recovery_supersedes_incomplete_validation(comparison, change):
    arms, compare = comparison
    _, view, test = arms["paired"]
    source, destination = "ahe:validation:candidate", "ahe:validation:candidate:recovery:1"
    conditions = dict(test["conditions"], tasks=[["task", "content"], ["missing", "content-2"]], repetitions=1)
    inherited = deepcopy(test["items"][0])
    grade_directory = "grading-evidence/call/swebench-grades" if change != "old_grade_path" else "swebench-grades"
    inherited["calls"].append(
        dict(
            stage="grade",
            result=dict(
                artifacts=[dict(path=f"{grade_directory}/old.json")],
            ),
        )
    )
    replacement = deepcopy(inherited)
    replacement["task_id"] = "missing"
    replacement["calls"][-1]["result"]["artifacts"][0]["path"] = f"{grade_directory}/new.json"
    old = dict(
        run_id="paired",
        split="val",
        attempt_id=None,
        snapshot_id="candidate",
        conditions=conditions,
        conditions_id="conditions",
        metrics={},
        complete=False,
        evaluation_id=source,
        items=[inherited, dict(task_id="missing", repetition=0, status="not_started")],
    )
    new = dict(
        deepcopy(old),
        evaluation_id=destination,
        recovered_from=source,
        complete=True,
        items=[deepcopy(inherited), replacement],
    )
    if change == "conditions":
        new["conditions"]["grader"] = "another-grader"
    view["validation_reports"] = {source: old, destination: new}
    for record in (old, new):
        invocation = "manual" if record is new and change == "manual" else "kernel"
        view["evaluations"].append(dict(record, invocation=invocation))

    result = compare()
    original, recovered = result["paired"]["validation"]
    assert original["id"] == source and original["complete"] is False
    if change is None:
        assert result["incomplete_validation"]["paired"] == []
        assert original["superseded_by"] == destination and recovered["recovered_from"] == source
        assert result["observed_gain"]
    else:
        assert result["incomplete_validation"]["paired"] == [source]
        assert "superseded_by" not in original and "recovered_from" not in recovered
        assert not result["observed_gain"]


def test_ahe_comparison_reports_usage_without_a_component_gate(comparison, monkeypatch):
    _, compare = comparison
    method = dict(use="ahe", operators={})
    monkeypatch.setattr(
        swebench_comparison,
        "metadata",
        lambda _: dict(experiment=dict(config=dict(orchestrator=method))),
    )
    result = compare()
    assert result["observed_gain"]
    assert result["held_out_token_condition"] is None
    assert result["method_usage"]["paired_including_dsh_reference"]["known_tokens"] == 200
