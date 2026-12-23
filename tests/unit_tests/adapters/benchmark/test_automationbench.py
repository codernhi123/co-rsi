"""AutomationBench explicit splits and privacy at the Co-RSI boundary."""

import importlib.util
import sys
from pathlib import Path

import pytest

from corsi.adapters.benchmark.automationbench import benchmark
from corsi.adapters.benchmark.binding import resolve_type
from corsi.contracts.models import FileState
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

TASK = "sales.create_note_on_contact"


def _load_compare_frozen():
    path = Path(__file__).resolve().parents[4] / "examples" / "automationbench" / "cluster" / "compare-frozen.py"
    spec = importlib.util.spec_from_file_location("compare_frozen", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_members_reject_train_test_overlap(tmp_path):
    with pytest.raises(ValueError, match="Duplicate"):
        benchmark.AutomationBench.resolve_config(
            dict(automationbench_python=sys.executable, members=dict(train=[TASK], test=[TASK])),
            base_dir=tmp_path,
        )


def test_registration_prepares_public_world_and_private_grading(tmp_path, monkeypatch):
    definition = resolve_type(dict(use="automationbench"))
    assert definition is benchmark.AutomationBench
    config = definition.resolve_config(
        dict(automationbench_python=sys.executable, members=dict(val=[TASK])), base_dir=tmp_path
    )
    prompt = [dict(role="system", content="Use the simulator"), dict(role="user", content="Do the task")]
    assertion = dict(type="private_check", value="grade-only-marker")

    async def sidecar(_python, operation, payload, *, timeout, cwd):
        assert operation == "prepare"
        assert payload["names"] == [TASK]
        return {
            TASK: dict(
                execution=dict(name=TASK, prompt=prompt, world=dict(initial=True)),
                grading=dict(prompt=prompt, info=dict(task_name=TASK, assertions=[assertion])),
            )
        }

    monkeypatch.setattr(benchmark, "run_sidecar", sidecar)
    prepared = definition.prepare(config, PreparationContext(tmp_path, "run", "prepare", None))
    (task,) = prepared["tasks"]
    (public,) = prepared["public_artifacts"]
    (private,) = prepared["private_artifacts"]
    assert task["split"] == "val"
    assert task["public_input"] == dict(prompt="Do the task")
    assert task["execution_input"]["environment"]["task"] == public
    assert b"grade-only-marker" not in (tmp_path / public["path"]).read_bytes()
    assert load_json_strict((tmp_path / private["path"]).read_bytes())["info"]["assertions"] == [assertion]
    assert prepared["conditions"]["primary_metric"] == "task_completed_correctly"
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="run", root_id="root")
    assert isinstance(definition.create(prepared, context), definition)


def test_compare_frozen_matches_files_across_rerooted_snapshot_ids(tmp_path):
    compare_frozen = _load_compare_frozen()
    rules = FileRules(lambda _: True, "test")

    src_dir = tmp_path / "src"
    src_store = SnapshotStore(src_dir, rules, create=True)
    parent = src_store.save(build_snapshot({"prompts/system.md": FileState(b"base")}))
    expected = src_store.save(
        build_snapshot(
            {
                "prompts/system.md": FileState(b"evolved"),
                "tools/run.sh": FileState(b"echo ok"),
            },
            parent=parent,
        )
    )

    obs_dir = tmp_path / "obs"
    obs_store = SnapshotStore(obs_dir, rules, create=True)
    # Standalone evaluate re-roots exported snapshots with parent=None.
    rerooted = obs_store.save(
        build_snapshot(
            {
                "prompts/system.md": FileState(b"evolved"),
                "tools/run.sh": FileState(b"echo ok"),
            }
        )
    )
    assert rerooted.snapshot_id != expected.snapshot_id
    assert compare_frozen.snapshots_match_files(src_dir, expected.snapshot_id, obs_dir, rerooted.snapshot_id) is True

    changed_content = obs_store.save(
        build_snapshot(
            {
                "prompts/system.md": FileState(b"tampered"),
                "tools/run.sh": FileState(b"echo ok"),
            }
        )
    )
    assert (
        compare_frozen.snapshots_match_files(src_dir, expected.snapshot_id, obs_dir, changed_content.snapshot_id)
        is False
    )

    missing_file = obs_store.save(build_snapshot({"prompts/system.md": FileState(b"evolved")}))
    assert (
        compare_frozen.snapshots_match_files(src_dir, expected.snapshot_id, obs_dir, missing_file.snapshot_id) is False
    )

    exec_snap = src_store.save(
        build_snapshot({"tools/run.sh": FileState(b"#!/bin/sh\necho ok\n", executable=True)})
    )
    nonexec_snap = obs_store.save(
        build_snapshot({"tools/run.sh": FileState(b"#!/bin/sh\necho ok\n", executable=False)})
    )
    assert (
        compare_frozen.snapshots_match_files(src_dir, exec_snap.snapshot_id, obs_dir, nonexec_snap.snapshot_id) is False
    )


def test_compare_frozen_summarize_r4_thresholds_and_domains():
    compare_frozen = _load_compare_frozen()

    def _run(passed: int, partial: float) -> dict:
        return {"scores": {"task_completed_correctly": passed, "partial_credit": partial}}

    per_task = {
        "finance.a": [_run(1, 1.0), _run(1, 1.0), _run(1, 1.0), _run(0, 0.5)],  # 3/4 -> solved
        "finance.b": [_run(1, 1.0), _run(1, 1.0), _run(0, 0.5), _run(0, 0.5)],  # 2/4 -> not solved
        "sales.c": [_run(1, 1.0), _run(1, 1.0), _run(1, 1.0), _run(1, 1.0)],    # 4/4 -> solved
    }
    r4 = compare_frozen.summarize_r4(per_task, reps=4)
    assert r4["solved_threshold"] == 3
    assert r4["tasks"] == 3
    assert r4["solved"] == 2
    assert r4["solved_rate"] == pytest.approx(2 / 3)
    assert r4["runs_passed"] == 9
    assert r4["total_runs"] == 12
    assert r4["run_pass_rate"] == pytest.approx(0.75)
    assert r4["mean_partial_credit"] == pytest.approx((0.875 + 0.75 + 1.0) / 3)
    assert r4["per_domain"]["finance"]["solved"] == 1
    assert r4["per_domain"]["finance"]["runs_passed"] == 5
    assert r4["per_domain"]["sales"]["solved"] == 1
    assert r4["per_domain"]["sales"]["runs_passed"] == 4
    assert r4["per_task"]["finance.a"]["solved"] is True
    assert r4["per_task"]["finance.b"]["solved"] is False

    r1 = compare_frozen.summarize_r4({"finance.a": [_run(1, 1.0)], "sales.c": [_run(0, 0.5)]}, reps=1)
    assert r1["solved_threshold"] == 1
    assert r1["solved"] == 1
    assert r1["runs_passed"] == 1
    assert r1["total_runs"] == 2
