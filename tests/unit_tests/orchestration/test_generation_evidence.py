# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generation references and full evaluation conditions at formal boundaries."""

from dataclasses import replace

import pytest

from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.state.candidates import CandidateTree
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage.archive import EventValidationError
from tests.unit_tests.kernel.runtime_scenarios import make_kernel


def setup_run(tmp_path):
    kernel, root = make_kernel(tmp_path, primary_metric="score")
    runtime = OrchestrationRuntime(kernel)
    kernel.journal.put("run", dict(root_id=root.snapshot_id, config=kernel.config))
    kernel.journal.event("root", "snapshot_recorded", snapshot=kernel.snapshot_reference(root.snapshot_id))
    return kernel, root, runtime


def edit(kernel, runtime, attempt, parent, content):
    runtime.start(attempt, parent=parent.snapshot_id)
    with kernel.snapshots.edit(parent, kernel.scope) as workspace:
        workspace.write_bytes("main.py", content)
        result = kernel.snapshots.create_candidate(parent, workspace)
    return result.snapshot, dict(snapshot_id=result.snapshot.snapshot_id, diff=encode(result.diff))


def test_generation_separates_base_sources_and_evidence_for_identical_candidates(tmp_path):
    kernel, root, runtime = setup_run(tmp_path)
    training = runtime.evaluate("initial-train", root.snapshot_id, "train")
    a, mutation = edit(kernel, runtime, "A", root, b"base\n")
    runtime.record_candidate("A", root.snapshot_id, mutation, training)
    b, mutation = edit(kernel, runtime, "B", root, b"other source\n")
    runtime.record_candidate("B", root.snapshot_id, mutation, training)
    d, mutation = edit(kernel, runtime, "D", root, b"reference\n")
    runtime.record_candidate("D", root.snapshot_id, mutation, training)
    evidence = runtime.evaluate("reference-train", d.snapshot_id, "train")
    val = runtime.evaluate("reference-val", d.snapshot_id, "val")
    generations = {}
    for attempt, source in (("C1", "B"), ("C2", "D")):  # test-lint: allow-loop (shared run compares C1 and C2 identical candidates)
        runtime.start(attempt, parent=a.snapshot_id)
        cand_snap, _receipt = runtime.edit(
            f"{attempt}:optimize",
            a.snapshot_id,
            runtime.operator_spec("optimize"),
            request=DiagnosisReport(a.snapshot_id, "Improve"),
            origin_parent_id=a.snapshot_id,
            slot="optimize",
        )
        mutation = {"snapshot_id": cand_snap.snapshot_id, "diff": ()}
        # Rejected evidence must leave this attempt available for a valid record.
        with pytest.raises(EventValidationError, match="non-manual Train"):
            runtime.record_candidate(
                attempt,
                a.snapshot_id,
                mutation,
                training,
                additional_sources=[source],
                reference_evaluations=[val["evaluation_id"]],
            )
        with pytest.raises(InvalidOperatorOutput, match="edit base"):
            runtime.record_candidate(attempt, b.snapshot_id, mutation, training)
        runtime.record_candidate(
            attempt,
            a.snapshot_id,
            mutation,
            training,
            additional_sources=[source],
            reference_evaluations=[evidence["evaluation_id"]],
        )
        generations[attempt] = mutation["snapshot_id"]

    assert generations["C1"] == generations["C2"]
    kernel.archive.reload()
    nodes = {n["node_id"]: n for n in CandidateTree(kernel.archive).summary()["nodes"]}
    for attempt, source_id, source in (("C1", "B", b), ("C2", "D", d)):  # test-lint: allow-loop (verifies tree metadata for shared C1/C2 run)
        assert nodes[attempt]["parent_node_id"] == "A"
        assert nodes[attempt]["generation"] == dict(
            edit_base=kernel.snapshot_reference(a.snapshot_id),
            additional_sources=[dict(attempt_id=source_id, snapshot=kernel.snapshot_reference(source.snapshot_id))],
            reference_evaluations=[dict(run_id=runtime.run_id, evaluation_id="reference-train")],
        )
    assert kernel.snapshots.load(generations["C1"]).parent_id == a.snapshot_id


def test_formal_selection_rejects_wrong_snapshot_split_suite_and_aggregation(tmp_path):
    kernel, root, runtime = setup_run(tmp_path)
    val_task = next(task for task in kernel.tasks if task.split == "val")
    kernel.tasks = (*kernel.tasks, replace(val_task, task_id="val-extra", content_id="val-extra"))
    child, _ = edit(kernel, runtime, "A", root, b"child\n")
    baseline = runtime.evaluate("baseline", root.snapshot_id, "val")
    runtime.evaluate("child-val", child.snapshot_id, "val")
    runtime.evaluate("root-train", root.snapshot_id, "train")
    runtime.evaluate("subset", root.snapshot_id, "val", tasks_override=(val_task,))
    invalid = dict(baseline, evaluation_id="forged-aggregate", metrics={"score": 123})
    EvaluationRecorder(kernel.archive)(dict(kind="report", report=invalid))

    for evaluation_id, message in (  # test-lint: allow-loop (reuses expensive evaluated run and checks finish ignores all invalid reports)
        ("child-val", "Wrong snapshot"),
        ("root-train", "Formal selection|Incomparable conditions"),
        ("subset", "Incomparable conditions"),
        ("forged-aggregate", "aggregation"),
    ):
        with pytest.raises(InvalidEvaluationResult, match=message):
            runtime.finish_selected("done", [root.snapshot_id], root.snapshot_id, selected_evaluation=evaluation_id)
        assert kernel.journal.get("run:finished") is None

    # Score-based default finish must ignore a later incompatible or forged report.
    final = runtime.finish("done", [root.snapshot_id])
    assert final["selected_evaluation"]["evaluation_id"] == baseline["evaluation_id"]
    (node,) = runtime.evolution_tree()["nodes"][:1]
    assert node["score"] == baseline["metrics"]["score"]


def test_gate_does_not_authorize_two_mutually_comparable_subset_reports(tmp_path):
    kernel, root, runtime = setup_run(tmp_path)
    val_task = next(task for task in kernel.tasks if task.split == "val")
    kernel.tasks = (*kernel.tasks, replace(val_task, task_id="val-extra", content_id="val-extra"))
    child, _ = edit(kernel, runtime, "A", root, b"candidate\n")
    pair = [
        runtime.evaluate(f"subset-{index}", snapshot.snapshot_id, "val", tasks_override=(val_task,))
        for index, snapshot in enumerate((root, child))
    ]
    from corsi.contracts.models import GateInput

    decision = runtime.compute(
        "A:gate",
        runtime.operator_spec("gate"),
        request=GateInput(
            candidate_val=pair[1],
            parent_val=pair[0],
        ),
        target_snapshot_id=child.snapshot_id,
        slot="gate",
        role="gate",
    )
    assert decision.accepted
    with pytest.raises(InvalidEvaluationResult, match="Incomparable conditions"):
        runtime.conclude_gate("A", root.snapshot_id, child.snapshot_id, decision, pair, accept=True)
    assert runtime.terminal("A") is None


def test_legacy_parent_only_generation_resumes_without_rewriting_archive(tmp_path):
    kernel, root, runtime = setup_run(tmp_path)
    report = runtime.evaluate("train", root.snapshot_id, "train")
    runtime.start("old-attempt")
    with kernel.snapshots.edit(root, kernel.scope) as workspace:
        workspace.write_bytes("main.py", b"legacy\n")
        legacy = kernel.snapshots.create_candidate(root, workspace)
    ref = kernel.snapshot_reference(legacy.snapshot.snapshot_id)
    mutation = dict(snapshot_id=ref["snapshot_id"], diff=encode(legacy.diff))
    original = kernel.journal.event(
        "old-attempt:candidate", "snapshot_recorded", attempt_id="old-attempt", snapshot=ref
    )
    reopened, _ = make_kernel(tmp_path, primary_metric="score")
    runtime = OrchestrationRuntime(reopened)
    runtime.record_candidate("old-attempt", root.snapshot_id, mutation, report)
    assert reopened.archive.get("old-attempt:candidate") == original
    generation = runtime.evolution_tree()["nodes"][1]["generation"]
    assert generation == dict(
        edit_base=kernel.snapshot_reference(root.snapshot_id),
        additional_sources=[],
        reference_evaluations=[],
    )


def test_interrupted_manual_report_stays_manual_when_reconciled(tmp_path, monkeypatch):
    kernel, root, runtime = setup_run(tmp_path)
    publish = kernel.archive.write_json_artifact

    def interrupt(path, fact):
        artifact = publish(path, fact)
        if fact.get("kind") == "report":
            raise InterruptedError("Report written before evaluation index")
        return artifact

    with monkeypatch.context() as patch:
        patch.setattr(kernel.archive, "write_json_artifact", interrupt)
        with pytest.raises(InterruptedError, match="before evaluation index"):
            kernel.evaluate_owned(root.snapshot_id, "val", evaluation_id="manual", initialization=None)

    assert kernel.archive.evaluation("manual") is None
    with pytest.raises(InvalidEvaluationResult, match="Manual evaluation"):
        runtime.finish_selected("done", [root.snapshot_id], root.snapshot_id, selected_evaluation="manual")
    assert kernel.archive.evaluation("manual")["event"]["metadata"]["invocation"] == "manual"
    assert kernel.journal.get("run:finished") is None


def test_search_decision_rejects_unbound_sealed_and_forged_evidence(tmp_path):
    kernel, root, runtime = setup_run(tmp_path)
    parent = root.snapshot_id
    attempt = "attempt-0"
    runtime.start(attempt, parent=parent)
    cand_snap, _receipt = runtime.edit(
        f"{attempt}:optimize",
        parent,
        runtime.operator_spec("optimize"),
        request=DiagnosisReport(parent, "Improve"),
        origin_parent_id=parent,
        slot="optimize",
    )
    mutation = {"snapshot_id": cand_snap.snapshot_id, "diff": ()}
    candidate = mutation["snapshot_id"]
    base = runtime.evaluate("base-train", parent, "train")
    runtime.record_candidate(attempt, parent, mutation, base)
    valid = runtime.evaluate("triage", candidate, "train", attempt)
    report = runtime.evaluate("validation", parent, "val")
    kernel.evaluate("sealed-record", parent, "test")
    kernel.evaluate_owned(parent, "val", evaluation_id="manual", initialization=None)
    EvaluationRecorder(kernel.archive)(
        dict(
            kind="report",
            report=dict(valid, evaluation_id="synthetic-report"),
        )
    )
    EvaluationRecorder(kernel.archive)(
        dict(
            kind="report",
            report=dict(report, evaluation_id="synthetic-formal"),
        )
    )

    arguments = dict(
        candidate_id=candidate, status="specialist", reason="Useful for one case", candidate_evaluations=["triage"]
    )
    for change, error, message in [  # test-lint: allow-loop (reuses evaluated run and verifies rejected calls leave attempt open)
        (dict(candidate_id=parent), InvalidOperatorOutput, "committed Optimize"),
        (dict(candidate_evaluations=["base-train"]), EventValidationError, "different candidate"),
        (dict(candidate_evaluations=["synthetic-report"]), InvalidEvaluationResult, "facts and plan"),
        (dict(reference_evaluations=["manual"]), EventValidationError, "non-manual"),
        (dict(reference_evaluations=["sealed-record"]), EventValidationError, "non-manual"),
        (dict(reference_evaluations=["triage"]), EventValidationError, "distinct evaluations"),
        (dict(attachments={"next": "missing"}), InvalidOperatorOutput, "recorded generation"),
    ]:
        with pytest.raises(error, match=message):
            runtime.commit_candidate_decision(attempt, **(arguments | change))
        assert runtime.terminal(attempt) is None
        assert kernel.journal.get(f"event:{attempt}:terminal") is None
    with pytest.raises(InvalidEvaluationResult, match="facts and plan"):
        runtime.finish_selected("done", [parent], parent, selected_evaluation="synthetic-formal")
    with pytest.raises(InvalidEvaluationResult, match="Test is sealed"):
        runtime.evaluation_report("sealed-record")
    with pytest.raises(InvalidEvaluationResult, match="Test is sealed"):
        runtime.work_stream("sealed", [dict(kind="evaluate", key="forbidden", snapshot_id=parent, split="test")])

    result = runtime.commit_candidate_decision(attempt, **arguments, reference_evaluations=["base-train"])
    assert result["status"] == "search_decided"
    assert result["search_decision"]["status"] == "specialist"
    with pytest.raises(InvalidOperatorOutput, match="frozen record"):
        runtime.commit_candidate_decision(attempt, **(arguments | {"status": "dead"}))
    with pytest.raises(InvalidEvaluationResult, match="selected attempt"):
        runtime.finish_candidate_search(
            "done", retained_attempts=[attempt], selected_attempt=attempt, evaluation_id="base-train"
        )
    report_ref = kernel.archive.evaluation("triage")["event"]["metadata"]["report_path"]
    artifact = kernel.archive.directory / report_ref
    original = artifact.read_bytes()
    artifact.write_bytes(original + b" ")
    with pytest.raises(InvalidEvaluationResult, match="digest differs"):
        runtime.finish_candidate_search(
            "done", retained_attempts=[attempt], selected_attempt=attempt, evaluation_id="triage"
        )
    assert kernel.journal.get("run:finished") is None
    artifact.write_bytes(original)
    final = runtime.finish_candidate_search(
        "done", retained_attempts=[attempt], selected_attempt=attempt, evaluation_id="triage"
    )
    assert final["selected_version"] == candidate
