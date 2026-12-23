# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Archive projections preserve legacy chains and atomic frontier publication."""

import json
import os
from types import SimpleNamespace

import pytest

from corsi.kernel.state.candidates import CandidateTree
from corsi.kernel.state.versions import version_state


def facts():
    events = [dict(kind="snapshot_recorded", record_id="root", snapshot={"snapshot_id": "s0"})]
    for i, parent, child, status in [
        (0, "s0", "s1", "promoted"),
        (1, "s1", "s2", "admitted"),
        (2, "s0", None, "failed"),
    ]:
        events.append(
            dict(
                kind="attempt_finished",
                record_id=f"a{i}",
                attempt_id=f"a{i}",
                parent={"snapshot_id": parent},
                candidate={"snapshot_id": child},
                status=status,
                reason="reason",
            )
        )
    for i in range(3):
        events.append(
            dict(
                kind="evaluation_recorded",
                record_id=f"v{i}",
                evaluation_id=f"v{i}",
                purpose="val",
                snapshot={"snapshot_id": f"s{i}"},
                metrics={"score": i + 1},
                metadata={"complete": True},
                **({"attempt_id": f"a{i - 1}"} if i else {}),
            )
        )
    events.append(
        dict(
            kind="evaluation_recorded",
            record_id="test",
            purpose="test",
            evaluation_id="secret",
            snapshot={"snapshot_id": "s0"},
            metrics={"secret": 999},
        )
    )
    return events


def test_legacy_tree_depth_breadth_scores_and_no_private_evidence():
    events = facts()
    archive = SimpleNamespace(history=lambda: [{"event": e} for e in events])
    summary = CandidateTree(archive).summary(primary_metric="score", eligible_ids=["s0", "s1"])
    root, a0, a1, failed = summary["nodes"]
    assert root["children_count"] == 2 and root["failed_children"] == 1
    assert a0["depth"] == 1 and a1["depth"] == 2
    assert a1["score"] == 3 and a1["improvement"] == 1
    assert a0["eligible"] and not a1["eligible"]
    assert "secret" not in json.dumps(summary)
    assert CandidateTree(archive).summary(primary_metric="score", eligible_ids=["s0", "s1"]) == summary


def test_pending_round_is_hidden_and_commit_publishes_tree_and_pool(tmp_path):
    events = facts()
    events[2]["metadata"] = {"evolution_round": "r0"}
    events.append(dict(kind="attempt_started", record_id="control", attempt_id="selection", metadata={"control": True}))
    archive = SimpleNamespace(directory=tmp_path, history=lambda: [{"event": e} for e in events], get=lambda _: None)
    assert "s2" not in version_state(archive)["population"]
    assert "a1" not in [n["node_id"] for n in CandidateTree(archive).summary()["nodes"]]
    assert "a1" in [n["node_id"] for n in CandidateTree(archive).summary(committed_only=False)["nodes"]]
    path = tmp_path / "commit.json"
    path.write_text(json.dumps({"retained": ["s2"], "selected": "s1"}))
    events.append(
        dict(
            kind="runtime_recorded",
            record_id="commit",
            metadata={"key": "evolution-round:r0:commit"},
            artifacts=[{"path": "commit.json"}],
        )
    )
    state = version_state(archive)
    assert state["population"] == ["s0", "s1", "s2"] and state["selected_version"] == "s1"
    assert "a1" in [n["node_id"] for n in CandidateTree(archive).summary()["nodes"]]
    assert "selection" not in [n["node_id"] for n in CandidateTree(archive).summary()["nodes"]]


@pytest.mark.skipif(os.name != "posix", reason="Archive directory fsync requires POSIX")
def test_real_archive_reports_and_acceptance_share_the_commit_marker(tmp_path):
    from corsi.contracts.models import FileState
    from corsi.kernel.state.journal import Journal
    from corsi.kernel.state.run import publish
    from corsi.report.reporting import read_report
    from corsi.substrate.storage.archive import Archive
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
    from tests.support.paths import PROJECT
    from tests.support.rollout_report import report

    publish(tmp_path)
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "all"))
    root = store.save(build_snapshot({"main.py": FileState(b"old")}))
    child = store.save(build_snapshot({"main.py": FileState(b"new")}, parent=root))
    archive = Archive(tmp_path, "run", snapshots={"run": store})
    journal = Journal(archive)
    journal.put(
        "recipe:identity",
        dict(
            run_id="run",
            implementations={},
            config=dict(
                schema_version=1,
                orchestrator=dict(use="rrsi", operators={}),
                loop=dict(budget=dict(currency="USD", cost_basis="estimate")),
                evaluation=dict(primary_metric="score"),
            ),
        ),
    )
    preparation = tmp_path / "preparation"
    preparation.mkdir()
    (preparation / "prices.yaml").write_bytes((PROJECT / "corsi/substrate/model/model_prices.example.yaml").read_bytes())

    def ref(s):
        return {"run_id": "run", "snapshot_id": s.snapshot_id}

    journal.event("root", "snapshot_recorded", snapshot=ref(root))
    journal.event(
        "branch:start", "attempt_started", attempt_id="branch", parent=ref(root), metadata={"evolution_round": "r"}
    )
    journal.event("candidate", "snapshot_recorded", attempt_id="branch", snapshot=ref(child))
    evaluations = []
    for index, snapshot in enumerate((root, child)):
        evaluation_id = f"v{index}"
        evaluation = report(snapshot.snapshot_id, scores=(index + 1,) * 2, split="val")
        evaluation["evaluation_id"] = evaluation_id
        report_path = f"evidence/{index}.json"
        artifact = archive.write_json_artifact(report_path, dict(kind="report", report=evaluation))
        journal.event(
            evaluation_id,
            "evaluation_recorded",
            evaluation_id=evaluation_id,
            purpose="val",
            snapshot=ref(snapshot),
            conditions=dict(split="val", task_ids=["t0", "t1"], task_set_id="suite", grader_id="g", runtime_id="r"),
            artifacts=[artifact],
            metrics=evaluation["metrics"],
            metadata=dict(complete=True, report_path=report_path),
            **({"attempt_id": "branch"} if index else {}),
        )
        evaluations.append(dict(run_id="run", evaluation_id=evaluation_id))
    journal.event(
        "branch:terminal",
        "attempt_finished",
        attempt_id="branch",
        parent=ref(root),
        candidate=ref(child),
        status="admitted",
        reason="correct",
        metadata={"evolution_round": "r"},
        evaluation_refs=evaluations,
    )
    assert version_state(archive)["population"] == [root.snapshot_id]
    assert archive.accepted_versions() == []
    assert len(read_report(tmp_path)["evolution_tree"]["nodes"]) == 1
    journal.put("evolution-round:r:commit", dict(retained=[child.snapshot_id], selected=child.snapshot_id))
    public = read_report(tmp_path)
    assert archive.accepted_versions() == [ref(child)]
    assert public["evolution_tree"]["nodes"][1]["parent_snapshot_id"] == root.snapshot_id
    assert public["evolution_tree"]["nodes"][1]["eligible"]
    assert public["evolution_tree"]["nodes"][1]["generation"] == dict(
        edit_base=ref(root), additional_sources=[], reference_evaluations=[]
    )
    assert public["evolution_tree"]["nodes"][1]["decision_evaluations"] == evaluations
    assert "generation" not in archive.get("candidate")["event"]
    assert [(item["evaluation_id"], item["valid"]) for item in public["evaluations"]] == [
        ("v0", 2),
        ("v1", 2),
    ]
