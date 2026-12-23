# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source identity, factual notes and recovery are owned by the platform."""

import base64
import json
from types import SimpleNamespace

import pytest

from corsi.adapters.worker.agentic.attempts import AttemptJournal
from corsi.contracts.validation import InvalidOperatorOutput


def journal(tmp_path, max_bytes=1000):
    before = {"source.py": b"parent", "readonly.txt": b"context"}
    candidate = SimpleNamespace(access=lambda p: "editable" if p == "source.py" else "readonly")
    records = {}
    return AttemptJournal(
        candidate,
        before,
        tmp_path / "checkpoints",
        lambda k, v: records.update({k: v}),
        "task:optimize",
        max_bytes=max_bytes,
    ), records


def test_same_source_multiple_probes_retains_one_checkpoint_and_all_trial_results(tmp_path):
    j, r = journal(tmp_path)
    files = {"source.py": b"version one", "readonly.txt": b"context"}
    for case in ["a", "b"]:
        e = j.begin(files, "probe", case)
        j.finish(
            e, dict(build_status="passed", correctness_status="passed", case_id=case, private_log="do not publish")
        )
    assert len(j.snapshots) == 1 and len(j.entries) == 2 and j.verified is None
    assert "private_log" not in json.dumps(j.summary())
    assert len([k for k in r if k.startswith("attempt-source-")]) == 1
    assert all(e["source_id"] == j.entries[0]["source_id"] for e in j.entries)


def test_recovery_prefers_retained_full_suite_over_later_unverified_source(tmp_path):
    j, r = journal(tmp_path)
    good = {"source.py": b"correct source", "readonly.txt": b"context"}
    e = j.begin(good, "full-suite", "test tails")
    j.finish(e, dict(build_status="passed", correctness_status="passed", complete=True, operator_matches=True))
    j.finish(j.begin(dict(good, **{"source.py": b"broken draft"}), "checkpoint"), {})
    assert j.recover() == good
    source = r["attempt-source-" + j.verified]
    assert base64.b64decode(source["files"]["source.py"]) == b"correct source"
    assert "readonly.txt" not in source["files"]


def test_storage_limit_cannot_claim_an_unstored_version_is_recoverable(tmp_path):
    j, r = journal(tmp_path, max_bytes=1)
    e = j.begin({"source.py": b"large source", "readonly.txt": b"context"}, "full-suite")
    j.finish(e, dict(build_status="passed", correctness_status="passed", complete=True, operator_matches=True))
    assert j.recover() is None and not j.snapshots[e["source_id"]]["stored"]


def test_checkpoint_cannot_turn_readonly_edit_into_deliverable_source(tmp_path):
    j, _ = journal(tmp_path)
    with pytest.raises(InvalidOperatorOutput, match="non-editable"):
        j.begin({"source.py": b"good", "readonly.txt": b"tampered"}, "checkpoint")


def test_shared_index_is_bounded_and_preserves_on_demand_details(tmp_path):
    from corsi.orchestration.workspaces import materialize, normalize_workspace

    notes = {}
    for i in range(45):
        note = dict(
            changed_paths=["source.py"],
            termination="timeout",
            trial_count=1,
            records=[dict(kind="probe", purpose="a hypothesis", status="finished", facts=dict(reason="probe_timeout"))],
        )
        notes[f"attempt-{i}/optimize"] = {
            "platform-experience.json": base64.b64encode(json.dumps(note).encode()).decode()
        }
    view = materialize(
        "bounded-index-" + str(tmp_path), "attempt-99", "diagnose", normalize_workspace({"contributions": True}), notes
    )
    from pathlib import Path

    path = Path(view["path"])
    index = json.loads((path / "EXPERIENCE_INDEX.json").read_text())
    assert len(index["records"]) == 20 and (path / "EXPERIENCE_INDEX.json").stat().st_size < 17000
    assert (path / "contributions/attempt-0/optimize/platform-experience.json").is_file()
    assert index["records"][0]["source"] == "attempt-44/optimize"
    assert "not a disproved direction" in index["instruction"]


def test_frozen_shared_index_survives_manifest_json_reordering_and_rejects_tampering(tmp_path):
    from pathlib import Path

    from corsi.orchestration.workspaces import frozen_contributions, materialize, normalize_workspace

    policy = normalize_workspace({"contributions": True})
    sources = {
        name: {
            "platform-experience.json": base64.b64encode(json.dumps(dict(records=[], trial_count=1)).encode()).decode()
        }
        for name in ["attempt-2/diagnose", "attempt-0/diagnose"]
    }
    run_id = "json-order-" + str(tmp_path)
    original = materialize(run_id, "attempt-0", "optimize", policy, sources)
    manifest = json.loads(
        json.dumps(dict(attempt="attempt-0", stage="optimize", policy=policy, contributions=sources), sort_keys=True)
    )
    wrong = materialize(run_id, "attempt-0", "optimize", policy, manifest["contributions"])
    assert wrong["view_id"] != original["view_id"]
    restored = frozen_contributions(run_id, original["view_id"], manifest)
    assert materialize(run_id, "attempt-0", "optimize", policy, restored) == original
    manifest["contribution_order"] = list(sources)
    assert list(frozen_contributions(run_id, original["view_id"], manifest)) == list(sources)
    del manifest["contribution_order"]
    path = Path(original["path"]) / "EXPERIENCE_INDEX.json"
    path.chmod(0o600)
    path.write_text("{}")
    with pytest.raises(ValueError, match="does not match"):
        frozen_contributions(run_id, original["view_id"], manifest)


def test_generic_tool_records_purpose_without_forwarding_it_to_benchmark(tmp_path):
    import time

    from corsi.adapters.worker.agentic.benchmark_tools import ToolSession
    from corsi.contracts.benchmark_tools import ToolContext, ToolResult, ToolSpec

    j, records = journal(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "source.py").write_bytes(b"new implementation")
    (workspace / "readonly.txt").write_bytes(b"context")

    def invoke(args, *, context):
        assert args == {"case": "edge"}
        return ToolResult("ok", dict(build_status="passed", correctness_status="passed", case_id="edge"))

    tool = SimpleNamespace(
        spec=ToolSpec(
            "check", "A different task test", dict(type="object", properties=dict(case=dict(type="string"))), {}
        ),
        invoke=invoke,
    )
    ctx = ToolContext(
        "task:optimize",
        workspace,
        time.monotonic() + 10,
        lambda k, v: records.update({k: v}),
        j.candidate,
        {},
        tmp_path,
        1000,
        dict(attempt_journal=j),
    )
    session = ToolSession({"check": tool}, ["check"], ctx)
    listing = session.dispatch(dict(method="tools/list"))
    assert any(t["name"] == "platform_checkpoint" for t in listing["tools"])
    session.dispatch(
        dict(
            method="tools/call",
            params=dict(name="benchmark_check", arguments=dict(case="edge", purpose="check edge semantics")),
        )
    )
    session.dispatch(dict(method="tools/call", params=dict(name="platform_checkpoint", arguments={})))
    assert len(j.snapshots) == 1 and len(j.entries) == 2
    assert j.entries[0]["purpose"] == "check edge semantics" and j.verified is None
