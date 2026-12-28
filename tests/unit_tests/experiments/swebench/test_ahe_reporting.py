# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import json

import pytest

from corsi.algorithm.ahe.swebench.trace import evaluation_observations
from corsi.report import evolution_evidence, swebench_evidence
from corsi.report.swebench_reading import _dsh_sources, _trace_checks


def test_ahe_report_keeps_the_official_zero_with_or_without_the_patch_trace():
    task_id = "pytest-dev__pytest-5413"
    identity = dict(task_id=task_id, repetition=0, content_id="test-input", snapshot_id="candidate")
    trace = [
        dict(
            type="upstream_record",
            record=dict(
                event_type="chat.tool_call",
                payload=dict(tool_call=dict(tool_call_id="edit", name="write_file", arguments="{}")),
            ),
        ),
        dict(
            type="upstream_record",
            record=dict(
                event_type="chat.tool_result",
                payload=dict(tool_call_id="edit", success=True, rendered_result="Written."),
            ),
        ),
    ]
    item = dict(
        task_id=task_id,
        repetition=0,
        status="graded",
        score_source="graded",
        scores=dict(resolved=0),
        calls=[
            dict(stage="execute", result=dict(output=dict(identity, model_patch="nonempty patch", trace=trace))),
            dict(stage="grade", result=dict(scores=dict(resolved=0))),
        ],
    )
    report = dict(
        items=[item],
        conditions=dict(tasks=[[task_id, "test-input"]]),
        snapshot_id="candidate",
        complete=True,
    )
    (observed,) = evaluation_observations(report)["tasks"]
    assert observed["official_score"] == 0 and observed["nonempty_patch"] is True
    assert observed["first_successful_write"]["call_position"] == 1

    item["calls"][0]["result"]["output"]["trace"] = []
    (empty_trace,) = evaluation_observations(report)["tasks"]
    assert empty_trace["official_score"] == 0 and empty_trace["nonempty_patch"] is True
    assert all(empty_trace[field] is None for field in ("first_successful_write", "write_rejections", "turn_limit"))

    del item["calls"][0]
    (grade_only,) = evaluation_observations(report)["tasks"]
    assert grade_only["official_score"] == 0 and grade_only["nonempty_patch"] is None
    assert all(grade_only[field] is None for field in ("first_successful_write", "write_rejections", "turn_limit"))

    item.update(status="error", score_source="failure", calls=[])
    (fallback,) = evaluation_observations(report)["tasks"]
    assert fallback["official_score"] is None


def test_swebench_evidence_joins_change_hypotheses_to_the_cited_train_items(tmp_path, monkeypatch):
    class Archive:
        directory = tmp_path
        run_id = "run"

        def validate_artifacts(self, refs):
            assert refs == [{"path": "ahe-manifest.json"}]

        def query(self, *, kind):
            assert kind == "runtime_recorded"
            return []

    before = {"task_id": "train-0", "repetition": 0, "write_rejections": 1}
    after = dict(before, write_rejections=0)
    observations = {
        "before": dict(tasks=[before, dict(before, repetition=1)]),
        "after": dict(tasks=[dict(after, repetition=1, write_rejections=2), after]),
    }
    monkeypatch.setattr(
        swebench_evidence, "archive_evaluation", lambda archive, evaluation_id: observations[evaluation_id]
    )
    monkeypatch.setattr(swebench_evidence, "evaluation_observations", lambda evaluation: evaluation)

    manifest = dict(
        changes=[
            dict(
                path="sources/runtime.py",
                trace_references=[
                    dict(task_id="train-0", repetition=0, side="jiuwenswarm", trace_index=12, phase="result")
                ],
                target_behavior=dict(
                    metric="write_rejections",
                    direction="decrease",
                    tools=["write_file"],
                    mechanism="Use the write result.",
                    baselines=[dict(task_id="train-0", repetition=0, value=1)],
                ),
            )
        ]
    )
    manifest_path = tmp_path / "ahe-manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    terminal = dict(
        parent=dict(snapshot_id="parent"),
        candidate=dict(snapshot_id="candidate"),
        evaluation_refs=[dict(run_id="run", evaluation_id=name) for name in ("before", "after")],
    )
    report = dict(
        recipe=dict(orchestrator="ahe", grader="swebench:official"),
        attempts=[dict(attempt_id="attempt-0", terminal=dict(event=terminal))],
        evaluations=[
            dict(
                evaluation_id=name,
                snapshot_id=snapshot,
                complete=True,
                split="train",
                conditions={"grader": "swebench:official"},
            )
            for name, snapshot in (("before", "parent"), ("after", "candidate"))
        ],
        call_artifacts={"attempt-0:optimize": [{"path": "ahe-manifest.json"}]},
    )
    evidence = evolution_evidence.collect_evolution_evidence(Archive(), report)
    (row,) = evidence["trace_attribution"]
    (edit,) = row["changes"]
    assert edit["path"] == "sources/runtime.py"
    assert edit["checks"] == [dict(task_id="train-0", repetition=0, before=1, after=0, status="expectation_observed")]
    (comparison,) = evidence["train_observations"]
    assert (comparison["parent_evaluation_id"], comparison["candidate_evaluation_id"]) == ("before", "after")
    assert [item["candidate"]["write_rejections"] for item in comparison["tasks"]] == [0, 2]
    markdown = "\n".join(_trace_checks([row]))
    assert "sources/runtime.py" in markdown and "train-0/0 jiuwenswarm #12 result" in markdown
    assert "1 → 0（符合预期）" in markdown

    after["write_rejections"] = 1
    evidence = evolution_evidence.collect_evolution_evidence(Archive(), report)
    assert evidence["trace_attribution"][0]["changes"][0]["checks"][0]["status"] == "expectation_not_observed"
    # Missing evidence in a completed legacy trace is distinct from observing no improvement.
    after["write_rejections"] = None
    evidence = evolution_evidence.collect_evolution_evidence(Archive(), report)
    assert evidence["trace_attribution"][0]["changes"][0]["checks"][0]["status"] == "unobserved"

    manifest["changes"][0].pop("trace_references")
    manifest_path.write_text(json.dumps(manifest))
    assert "trace_attribution" not in evolution_evidence.collect_evolution_evidence(Archive(), report)

    manifest["dsh_source_evidence"] = dict(
        commit="a" * 40, files=[dict(path="runtime.py", reason="Observed write behavior")]
    )
    manifest_path.write_text(json.dumps(manifest))
    cited_sources = evolution_evidence.collect_evolution_evidence(Archive(), report)["trace_attribution"]
    assert cited_sources == [
        dict(attempt_id="attempt-0", changes=[], dsh_source_evidence=manifest["dsh_source_evidence"])
    ]
    assert _trace_checks(cited_sources) == []
    assert "runtime.py" in "\n".join(_dsh_sources(cited_sources))

    probe_id = "attempt-0:probe:guard"
    report["evaluations"].append(dict(report["evaluations"][1], evaluation_id=probe_id))
    observations[probe_id] = dict(
        snapshot_id="candidate", known_model_calls=1, known_tokens=3, tasks=[dict(after, official_score=0)]
    )
    (probe,) = evolution_evidence.collect_evolution_evidence(Archive(), report)["prompt_observations"]
    assert probe["evaluation_id"] == probe_id
    assert probe["tasks"][0]["probe"]["official_score"] == 0

    report["call_artifacts"] = {}
    assert evolution_evidence.collect_evolution_evidence(Archive(), report) == {}


@pytest.mark.parametrize("grader", ["swebench:official", "other:fixture"])
def test_unrelated_recipe_ignores_private_evidence(grader):
    report = dict(recipe=dict(orchestrator="population", grader=grader))
    assert evolution_evidence.collect_evolution_evidence(None, report) == {}
