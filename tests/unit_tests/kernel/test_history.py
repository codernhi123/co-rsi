# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for read-only evidence projection; no evolution or evaluation runs."""

import copy
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import OptimizeContext
from corsi.contracts.models import DiagnosisReport, FileState, OperatorContext, ScopeSpec
from corsi.kernel.dispatch.worker import ProcessExecutor, decode, encode
from corsi.kernel.state.history import HistoryService, WorkerHistory
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage._archive_storage import artifact_digest
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.rollout_report import report
from tests.unit_tests.kernel.runtime_scenarios import make_kernel


@pytest.fixture
def history(tmp_path):
    store = SnapshotStore(tmp_path / "store", FileRules(lambda _: True, "test"))
    before = store.save(
        build_snapshot(
            {
                "main.py": FileState(b"return 1\n"),
                "removed.py": FileState(b"old\n"),
                "secret.txt": FileState(b"hidden source"),
            }
        )
    )
    after = store.save(
        build_snapshot(
            {
                "main.py": FileState(b"return 2\n"),
                "new.py": FileState(b"new\n"),
                "secret.txt": FileState(b"hidden source"),
            },
            parent=before,
        )
    )
    events = [dict(kind="snapshot_recorded", snapshot=dict(snapshot_id=s.snapshot_id)) for s in (before, after)]
    for split in ("train", "val", "test"):
        measured = report(before.snapshot_id, split=split)
        measured["evaluation_id"] = split
        measured["items"][0]["calls"].append(dict(stage="grade", result="private grading secret"))
        token = hashlib.sha256(repr(("run", split)).encode()).hexdigest()
        path = f"evaluations/{token}/0.json"
        output = tmp_path / path
        output.parent.mkdir(parents=True)
        output.write_text(json.dumps(dict(kind="report", report=measured)))
        events.append(
            dict(
                kind="evaluation_recorded",
                evaluation_id=split,
                purpose=split,
                snapshot=dict(snapshot_id=before.snapshot_id),
                artifacts=[dict(path=path, sha256=artifact_digest(tmp_path, path))],
            )
        )
    events += [
        dict(
            kind="attempt_finished",
            attempt_id="a0",
            status="rejected_gate",
            parent=dict(snapshot_id=before.snapshot_id),
            candidate=dict(snapshot_id=after.snapshot_id),
            reason="private decision details",
        ),
        dict(
            kind="experience_recorded",
            attempt_id="a0",
            experience=dict(
                attempt_id="a0",
                summary="Earlier change regressed",
                summary_source="operator",
                evidence="internal/path",
            ),
        ),
    ]
    archive = SimpleNamespace(
        directory=tmp_path,
        run_id="run",
        history=lambda: copy.deepcopy(
            [dict(sequence=i, event=dict(e, record_id=str(i))) for i, e in enumerate(events, 1)]
        ),
    )
    kernel = SimpleNamespace(
        journal={},
        archive=archive,
        snapshots=store,
        scope=ScopeGuard(ScopeSpec(("*.py",))),
        operators=dict(diagnose=dict(config=dict(history_max_queries=32))),
    )
    return HistoryService(kernel), before.snapshot_id, after.snapshot_id, events


def test_visible_sources_diffs_and_experience(history):
    service, before, after, _ = history
    catalogue = json.loads(service.query(dict(kind="list"))["content"])
    assert len(catalogue["snapshots"]) == 2
    assert {e["purpose"] for e in catalogue["evaluations"]} == {"train", "val"}
    assert "private decision" not in json.dumps(catalogue)
    files = json.loads(service.query(dict(kind="files", snapshot_id=after))["content"])
    assert files == ["main.py", "new.py"]
    assert service.query(dict(kind="artifact", snapshot_id=before, path="main.py"))["content"] == "return 1\n"
    for path, expected in (("main.py", "+return 2"), ("removed.py", "-old"), ("new.py", "+new")):
        assert expected in service.query(dict(kind="diff", before=before, after=after, path=path))["content"]
    experience = service.query(dict(kind="experience", attempt_id="a0"))["content"]
    assert "Earlier change regressed" in experience and "internal/path" not in experience


def test_evaluation_projection_is_read_only_and_excludes_private_data(history):
    service, _, _, _ = history
    directory = service.kernel.archive.directory
    before = {str(p): p.read_bytes() for p in directory.rglob("*.json")}
    train = json.loads(service.query(dict(kind="evaluation", evaluation_id="train"))["content"])
    gate = json.loads(service.query(dict(kind="evaluation", evaluation_id="val"))["content"])
    assert all(c["stage"] == "execute" for item in train["items"] for c in item["calls"])
    assert "items" not in gate and "conditions" not in gate
    assert "private grading secret" not in json.dumps([train, gate])
    assert "error" in service.query(dict(kind="evaluation", evaluation_id="test"))
    assert before == {str(p): p.read_bytes() for p in directory.rglob("*.json")}


def test_proposal_threshold_and_sampled_leader_evidence(history, monkeypatch):
    service, before, after, _ = history
    service.kernel.config = dict(primary_metric="score")
    service.kernel.tasks = [
        SimpleNamespace(task_id=f"t{i}", split="train", public_input=dict(question=f"q{i}")) for i in range(2)
    ]
    low = report(before, scores=(0, 1))
    high = report(after, scores=(1, 1))
    for measured in (low, high):
        for item in measured["items"]:
            item["calls"][0]["result"] = dict(output="actual target answer")
    service.evaluations["candidate"] = dict(purpose="train", snapshot=dict(snapshot_id=after))
    monkeypatch.setattr(service, "_report", lambda e: high if e["snapshot"]["snapshot_id"] == after else low)
    monkeypatch.setattr(
        service,
        "_candidates",
        lambda r: [
            dict(node_id="root", snapshot_id=before, status="root"),
            dict(node_id="a", snapshot_id=after, status="rejected_gate"),
        ],
    )
    request = dict(
        kind="proposals",
        paths=["main.py"],
        compare_to="train",
        min_score=0.6,
        few_shot_size=3,
        max_evidence_chars=24000,
        seed=42,
        display_order="ascending",
    )
    result = json.loads(service.query(request)["content"])
    assert [r["score"] for r in result["proposals"]] == [1]
    examples = json.loads(result["evidence"])
    assert len(examples) == 2 and all(e["output"] == "actual target answer" for e in examples)
    assert result["evidence_snapshot_id"] == after
    assert service.query(request)["content"] == json.dumps(result, ensure_ascii=False)
    empty = json.loads(service.query(dict(request, min_score=2, max_evidence_chars=8))["content"])
    assert empty["proposals"] == [] and empty["evidence_snapshot_id"] == after
    assert empty["evidence_truncated"] and len(empty["evidence"]) == 8


def test_rejects_hidden_paths_unknown_ids_and_invalid_queries(history):
    service, before, after, _ = history
    for query in (
        dict(kind="artifact", snapshot_id="outside", path="main.py"),
        dict(kind="artifact", snapshot_id="BEFORE", path="secret.txt"),
        dict(kind="artifact", snapshot_id="BEFORE", path="../../secret.txt"),
        dict(kind="diff", before="BEFORE", after="AFTER", path="secret.txt"),
        dict(kind="list", unexpected=True),
        dict(kind="list", offset=-1),
        dict(kind="list", limit=True),
    ):
        resolved = {k: before if v == "BEFORE" else after if v == "AFTER" else v for k, v in query.items()}
        assert "error" in service.query(resolved)


def test_pagination_budget_and_frozen_catalogue(history):
    service, before, _, events = history
    one = service.query(dict(kind="artifact", snapshot_id=before, path="main.py", limit=4))
    two = service.query(dict(kind="artifact", snapshot_id=before, path="main.py", offset=one["next_offset"]))
    assert one["content"] + two["content"] == "return 1\n"
    assert two["next_offset"] is None
    events.append(dict(kind="snapshot_recorded", snapshot=dict(snapshot_id="later")))
    assert "later" not in service.query(dict(kind="list"))["content"]
    service.max_queries = service.calls
    assert "budget exhausted" in service.query(dict(kind="list"))["error"]


def test_worker_mailbox_uses_history_service_only(history, tmp_path):
    service, _, _, _ = history
    (tmp_path / "worker").mkdir()
    worker = WorkerHistory(tmp_path / "worker", time.time() + 5)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker.query, dict(kind="list"))
        while not future.done():
            service(tmp_path / "worker")
            time.sleep(0.01)
        assert "snapshots" in future.result()["content"]


def test_public_experience_detail_uses_stage_visibility_and_pagination(history):
    service, before, _, events = history
    event = events[-1]
    summary = event["experience"]
    summary.update(
        status="rejected_gate",
        parent_id=before,
        execution_id="private-execution",
        evaluations=[
            dict(evaluation_id="train", split="train"),
            dict(evaluation_id="val", split="val"),
        ],
    )
    events.append(dict(kind="experience_recorded", attempt_id="manual", metadata=dict(invocation="manual")))
    service = HistoryService(
        service.kernel,
        experiences=(summary, dict(attempt_id="manual")),
        config=dict(history_max_chars=1024),
    )
    assert json.loads(service.query(dict(kind="experience_list"))["content"]) == [
        dict(attempt_id="a0", status="rejected_gate")
    ]
    assert "error" in service.query(dict(kind="experience_list", limit=12001))
    assert json.loads(service.query(dict(kind="experience_list", status="rejected_gate"))["content"]) == [
        dict(attempt_id="a0", status="rejected_gate")
    ]
    assert json.loads(service.query(dict(kind="experience_list", status="promoted"))["content"]) == []
    assert "error" in service.query(dict(kind="experience_detail", attempt_id="manual"))
    assert "error" in service.query(dict(kind="experience_detail", attempt_id="../../private"))
    request = dict(kind="experience_detail", attempt_id="a0")
    first = service.query(dict(request, limit=100))
    rest = service.query(dict(request, offset=first["next_offset"]))
    text = first["content"] + rest["content"]
    detail = json.loads(text)
    assert len(text) == first["total_chars"] and rest["next_offset"] is None
    assert len(detail["evaluations"][0]["items"]) > 0
    assert "private grading secret" not in text
    assert "private-execution" not in text and "internal/path" not in text


class ReadOptimizeHistory:
    def optimize(self, ctx):
        query = ctx.history_query.query
        return [
            query(dict(kind="candidates", status="rejected_gate")),
            query(dict(kind="evaluation", evaluation_id="train")),
            query(dict(kind="evaluation", evaluation_id="val")),
            query(dict(kind="evaluation", evaluation_id="test")),
            query(dict(kind="artifact", snapshot_id="sealed", path="known/path")),
            query(dict(kind="evaluation", evaluation_id="later")),
        ]


def test_optimize_train_visibility_matches_isolated_worker_after_archive_growth(history, tmp_path):
    original, parent, other_candidate, events = history
    train = events[2]
    train.update(attempt_id="a0", snapshot=dict(snapshot_id=other_candidate))
    ref = train["artifacts"][0]
    directory = original.kernel.archive.directory
    path = directory / ref["path"]
    stored = json.loads(path.read_text())
    stored["report"]["snapshot_id"] = other_candidate
    stored["report"]["items"][0].update(
        public_feedback={"reason": "format mismatch"},
        failure_facts={"artifact": "private execution log"},
    )
    path.write_text(json.dumps(stored))
    ref["sha256"] = artifact_digest(directory, ref["path"])
    boundary = len(events)
    service_args = dict(
        parent_id=parent,
        config={},
        train_feedback_only=True,
        through_sequence=boundary,
    )
    local_service = HistoryService(original.kernel, **service_args)
    context = OptimizeContext(call_id="edit-A", config={})
    local = ReadOptimizeHistory().optimize(replace(context, history_query=local_service))
    events.append(dict(train, evaluation_id="later"))
    executor = ProcessExecutor(tmp_path / "executions")
    result = executor.execute(
        "edit-A",
        dict(module=__name__, name="ReadOptimizeHistory"),
        "optimize",
        [context],
        timeout=10,
        history_service=HistoryService(original.kernel, **service_args),
    )
    assert result["status"] == "completed", result
    isolated = decode(result["value"])
    assert isolated == local
    (candidate,) = json.loads(isolated[0]["content"])
    assert candidate["snapshot_id"] == other_candidate != parent
    assert [row["evaluation_id"] for row in candidate["evaluations"]] == ["train"]
    public = json.loads(isolated[1]["content"])
    assert public["items"][0]["public_feedback"] == {"reason": "format mismatch"}
    assert "private" not in isolated[1]["content"] and "calls" not in public["items"][0]
    assert all("error" in response for response in isolated[2:])


class BoundHistoryOptimize:
    def __init__(self, history_enabled):
        self.enabled = history_enabled

    def optimize(self, candidate, diagnosis, ctx):
        assert self.enabled
        query = ctx.history_query.query
        train = json.loads(query(dict(kind="evaluation", evaluation_id="other-train"))["content"])
        assert train["snapshot_id"] != candidate.parent_id and train["split"] == "train"
        assert "error" in query(dict(kind="evaluation", evaluation_id="other-val"))
        candidate.write_bytes("main.py", b"# used non-parent Train\n")


def test_bound_optimize_can_use_non_parent_train_feedback(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    baseline = runtime.evaluate("root-train", root.snapshot_id, "train")
    runtime.start("attempt-other", parent=root.snapshot_id)
    with kernel.snapshots.edit(root, kernel.scope) as checkout:
        checkout.write_bytes("main.py", b"# other candidate\n")
        other = kernel.snapshots.create_candidate(root, checkout)
    runtime.record_candidate(
        "attempt-other",
        root.snapshot_id,
        dict(
            snapshot_id=other.snapshot.snapshot_id,
            diff=encode(other.diff),
        ),
        baseline,
    )
    for split in ("train", "val"):
        runtime.evaluate(f"other-{split}", other.snapshot.snapshot_id, split, "attempt-other")
    binding = dict(module=__name__, name="BoundHistoryOptimize", config=dict(history_enabled=True))
    kernel.operators["optimize"] = kernel.config["operators"]["optimize"] = binding
    runtime.start("attempt-edit", parent=root.snapshot_id)
    result = runtime.call(
        runtime.operators.optimize,
        key="edit-with-history",
        stage_input=dict(
            attempt="attempt-edit",
            parent=root.snapshot_id,
            ctx=OperatorContext(call_id="attempt-edit"),
            diagnosis=DiagnosisReport(root.snapshot_id, "Improve"),
            history=(),
        ),
    )
    assert kernel.snapshots.load(result["snapshot_id"]).files["main.py"].content == b"# used non-parent Train\n"
    assert kernel.journal.get("edit-with-history:history-boundary")["sequence"] > 0


def test_optimize_history_can_read_visible_train_snapshot(history):
    service, snapshot, restricted, events = history
    from corsi.kernel.evaluation.evaluation_records import manual_evaluation_key

    for event in events:
        if "snapshot" in event:
            event["snapshot"]["run_id"] = "run"
    service = HistoryService(service.kernel, config={}, train_feedback_only=True)
    visible = service.query(dict(kind="snapshot_view", snapshot_id=snapshot))
    assert json.loads(visible["content"]) == ["main.py", "removed.py"]
    content = service.query(dict(kind="snapshot_view", snapshot_id=snapshot, path="main.py", limit=6))
    assert content["content"] == "return" and content["next_offset"] == 6
    stage = ScopeGuard(ScopeSpec(editable_globs=("**",), no_access_globs=("removed.py",)))
    events.extend(
        [
            dict(
                kind="evaluation_recorded",
                purpose="train",
                evaluation_id="older-manual",
                snapshot=dict(run_id="run", snapshot_id=restricted),
            ),
            dict(
                kind="runtime_recorded",
                metadata=dict(key=manual_evaluation_key("older-manual")),
            ),
            dict(
                kind="evaluation_recorded",
                purpose="train",
                evaluation_id="foreign",
                snapshot=dict(run_id="other-run", snapshot_id=restricted),
            ),
        ]
    )
    edited = HistoryService(service.kernel, config={}, train_feedback_only=True, snapshot_scope=stage)
    assert json.loads(edited.query(dict(kind="snapshot_view", snapshot_id=snapshot))["content"]) == ["main.py"]
    for query in [
        dict(kind="snapshot_view", snapshot_id=restricted),
        dict(kind="snapshot_view", snapshot_id=snapshot, path="removed.py"),
        dict(kind="snapshot_view", snapshot_id=snapshot, path="secret.txt"),
        dict(kind="evaluation", evaluation_id="older-manual"),
    ]:
        assert "error" in edited.query(query)


def test_execution_projection_is_available_only_to_optimize(history):
    diagnose, snapshot, _, events = history
    archive = diagnose.kernel.archive
    for event in events:
        if "snapshot" in event:
            event["snapshot"]["run_id"] = archive.run_id
    event = next(row for row in events if row.get("evaluation_id") == "train")
    ref = event["artifacts"][0]
    path = archive.directory / ref["path"]
    fact = json.loads(path.read_bytes())
    item = fact["report"]["items"][0]
    item["public_feedback"] = {
        "hint": "ordinary feedback",
        "execution_artifacts": {"summary": "bounded evidence"},
    }
    path.write_text(json.dumps(fact))
    ref["sha256"] = artifact_digest(archive.directory, ref["path"])

    query = dict(
        kind="execution_artifacts",
        evaluation_id="train",
        task_id=item["task_id"],
        repetition=item["repetition"],
        name="summary",
    )
    edit = HistoryService(diagnose.kernel, config={}, train_feedback_only=True)
    diagnose = HistoryService(diagnose.kernel)
    assert snapshot in edit.train_snapshots
    assert edit.query(query)["content"] == "bounded evidence"
    assert "error" in diagnose.query(query)
    for service in (edit, diagnose):
        feedback = service.query(dict(kind="evaluation", evaluation_id="train"))
        assert json.loads(feedback["content"])["items"][0]["public_feedback"] == {
            "hint": "ordinary feedback",
        }
