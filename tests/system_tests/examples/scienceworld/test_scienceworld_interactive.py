# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline LiteAgent process, tool endpoint, recorded actions and kernel reporting."""

import json

import pytest

from corsi.adapters.benchmark import binding
from corsi.adapters.target.local import LocalTarget
from corsi.application.harness import apply_seed_overlay
from corsi.contracts.benchmark import Task
from corsi.harness.liteagent import materialize_benchmark
from corsi.harness.registry import harness
from corsi.kernel.assembly import PreparationCall
from corsi.kernel.evaluation.evaluator import Evaluator
from corsi.substrate.preparation import ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT
from tests.support.scienceworld import assert_skill_read, scripted_agent
from tests.support.scienceworld import lab_world as lab_world

pytestmark = pytest.mark.replay_e2e


@pytest.mark.parametrize(("actions", "turns", "expected", "wire"), [
    (["heat sample", "measure sample"], 5, 100, None),
    (["heat sample"], 5, 25, None),
    (["heat sample", "break sample"], 5, 0, None),
    (["look around"], 2, None, None),
    # LiteAgent parses model arguments into a mapping before the HTTP boundary.
    (["heat sample"], 5, 25, '{"action":"break sample","action":"heat sample"}'),
])
def test_agent_score_source_and_isolation(tmp_path, lab_world, monkeypatch, actions, turns, expected, wire):
    root = tmp_path / "run"
    root.mkdir()
    ref = binding.resolve_reference(dict(use="scienceworld", config=lab_world, metering="none"))
    cls = binding.resolve_type(ref)
    ref["config"] = cls.resolve_config(ref["config"], base_dir=tmp_path)
    prepared = PreparationCall.prepare(ref, dict(directory=root, run_id="run", execution_id="prepare", deadline=None))
    source = materialize_benchmark(tmp_path / "candidate", profile="resources")
    apply_seed_overlay(source, PROJECT / "examples/scienceworld/seed", harness("liteagent"), backend="liteagent", profile="resources")
    paths = [p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()]
    assert all("private" not in name and not name.endswith(".jar") for name in paths)
    snapshot = SnapshotStore(root, FileRules(lambda _: True, "fixture")).capture(source, paths)
    context = ScoringContext(prepared, ref["config"], directory=root, run_id="run", root_id=snapshot.snapshot_id)
    grader = binding.create_instance(cls, prepared, context)
    tasks = tuple(Task(**task) for task in prepared["tasks"])
    monkeypatch.setenv("CORSI_EXECUTION_ID", "interactive-grade")
    with scripted_agent(monkeypatch, actions, first_action_json=wire) as requests:
        target = LocalTarget.from_runtime(
            dict(backend="liteagent", max_turns=turns, timeout=30, max_tokens=128, failure_policy="score"),
            dict(directory=root, run_id="run", conditions=prepared["conditions"]["execution"]),
        )
        events = []
        evaluator = Evaluator(tasks, target, grader, events.append, prepared=prepared)
        report = evaluator.evaluate(run_id="run", evaluation_id="val", snapshot_id=snapshot.snapshot_id, split="val")
    assert events[-1]["report"] == report
    assert_skill_read(requests)
    assert report["planned"] == report["denominator"] == 1
    assert report["metrics"]["score"] == (0 if expected is None else expected)
    assert {tool["function"]["name"] for tool in requests[0]["tools"]} == {"read_skill", "scienceworld_step"}
    visible = json.dumps(requests)
    assert "Measure the heated sample" in visible
    for key in ("private-catalog-sentinel", "variationIdx", "scienceworld.json", "/finish", "raw_score", "target-outputs"):
        assert key not in visible
    item, = report["items"]
    if expected is None:
        assert report["coverage"] == report["valid"] == 0
        assert report["failure_scored"] == 1 and item["score_source"] == "failure"
        assert item["failed_stage"] == "execute"
        return
    assert report["coverage"] == report["valid"] == 1
    assert report["failure_scored"] == 0 and item["score_source"] == "graded"
    assert len(requests) == len(actions) + 2
    assert "You try to " + actions[0] in visible
    evidence, = root.rglob("scienceworld-replay.json")
    record = json.loads(evidence.read_bytes())
    assert record["replay"]["steps"] == len(actions)
    assert json.loads((root / record["episode"]["path"]).read_bytes())["actions"] == actions
