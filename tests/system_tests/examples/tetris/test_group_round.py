# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run one official Tetris group round with deterministic CPU training Workers."""

import hashlib
import io
import json
import math
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT

pytestmark = pytest.mark.live_env

CASE = PROJECT / "examples/tetris_group"
ROLES = ("expectimax", "monte-carlo", "tactics", "adaptive", "distillation", "self-play")
TRAINING_ROLES = {"distillation": "distill", "self-play": "self-play"}


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _scored_evaluation(archive, evaluation_id, split, snapshot):
    event = archive.evaluation(evaluation_id)["event"]
    assert event["purpose"] == split
    assert event["snapshot"]["snapshot_id"] == snapshot
    report_path = event["metadata"]["report_path"]
    [ref] = [ref for ref in event["artifacts"] if ref["path"] == report_path]
    data = (archive.directory / report_path).read_bytes()
    assert _sha256(data) == ref["sha256"]
    report = json.loads(data)["report"]
    assert report["snapshot_id"] == snapshot
    assert report["complete"]
    assert len(report["items"]) == len(ROLES)
    assert all(item["status"] == "graded" for item in report["items"])
    assert set(report["metrics"]) == {f"{role}.{metric}" for role in ROLES for metric in ("rank", "survival_ticks")}
    return event


def _assert_training(torch, role, parent_policy, candidate, archived_source):
    def read(relative):
        path = f"agents/{role}/{relative}"
        data = candidate.files[path].content
        assert data == (archived_source / relative).read_bytes()
        return data

    report = json.loads(read("training/train/report.json"))
    probe = json.loads(read("training/probe/report.json"))
    policy = read("policy.mjs")
    assert report["mode"] == TRAINING_ROLES[role]
    assert report["complete"] is True
    assert report["losses"] and all(type(loss) in (int, float) and math.isfinite(loss) for loss in report["losses"])
    assert report["episodes"] and report["episodes"][0]["seed"] == 17001
    assert report["policy_sha256"] == _sha256(parent_policy)
    if role == "distillation":
        assert report["examples"] > 0
        assert report["teacher_sha256"] == report["policy_sha256"]
    assert policy != parent_policy
    assert policy == read("training/train/policy.mjs")
    assert probe["mode"] == "probe"
    assert probe["complete"] is True
    assert probe["episodes"] and probe["episodes"][0]["seed"] == 17002
    assert probe["policy_sha256"] == _sha256(policy)

    checkpoint = torch.load(io.BytesIO(read("training/train/model.pt")), weights_only=True, map_location="cpu")
    assert all(torch.isfinite(weight).all() for weight in checkpoint["weights"].values())
    assert checkpoint["weights"]["head"].norm().item() > 0
    assert {int(state["step"]) for state in checkpoint["optimizer"]["state"].values()} == {1}
    return report, probe


@pytest.mark.skipif(shutil.which("node") is None, reason="Tetris matches require Node")
@pytest.mark.skipif(
    sys.platform != "linux" or os.getuid() != 0 or not Path("/.dockerenv").is_file(),
    reason="Private Tetris Workers require the managed Linux root supervisor",
)
def test_official_tetris_group_round_archives_training_and_formal_results(tmp_path):
    torch = pytest.importorskip("torch")
    config = yaml.safe_load((CASE / "recipe-container.yaml").read_text(encoding="utf-8"))
    command = tmp_path / "tetris-training-worker"
    command.write_text(
        f"#!{sys.executable}\n" + Path(__file__).with_name("group_round_worker.py").read_text(),
        encoding="utf-8",
    )
    command.chmod(0o700)
    history = tmp_path / "history"
    optimize = config["orchestrator"]["operators"]["optimize"]["config"]
    optimize["history_directory"] = str(history)
    optimize["agent"]["command"] = str(command)
    group = config["orchestrator"]["config"]
    group.update(showcase=False, report_train=False)
    # One seed per split keeps each six-seat formal evaluation bounded.
    config["evaluation"]["benchmark"]["config"] = {"seed_sets": {"val": [101], "test": [1009]}}
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=CASE), run_dir=directory) as run:
        root = run.root_id
        result = run.run()
        selected = result["selected_version"]
        run.audit(selected)

    run_id = result["run_id"]
    store = SnapshotStore(directory, FileRules(lambda _: True, "tetris-audit"), create=False)
    archive = Archive(directory, run_id, snapshots={run_id: store}, read_only=True)
    baseline = _scored_evaluation(archive, "baseline", "val", root)
    _scored_evaluation(archive, "test-audit", "test", selected)

    parent, final = store.load(root), store.load(selected)
    for role in TRAINING_ROLES:
        attempt_id = f"attempt-0-agent-{role}"
        [terminal] = archive.query(kind="attempt_finished", attempt_id=attempt_id)
        event = terminal["event"]
        candidate_id = event["candidate"]["snapshot_id"]
        validation = _scored_evaluation(archive, attempt_id + ":group-val", "val", candidate_id)
        assert validation["conditions"] == baseline["conditions"]

        role_history = history / run_id / role
        archived_source = role_history / attempt_id / "source/agents" / role
        candidate = store.load(candidate_id)
        path = f"agents/{role}/policy.mjs"
        parent_policy, candidate_policy = parent.files[path].content, candidate.files[path].content
        training, probe = _assert_training(torch, role, parent_policy, candidate, archived_source)
        practice = {
            event["seed"]: event
            for event in (json.loads(path.read_bytes()) for path in (role_history / "practice").glob("*.json"))
        }
        assert set(practice) == {17001, 17002}
        for report in (training, probe):
            [episode] = report["episodes"]
            played = practice[episode["seed"]]
            assert played["role"] == role and played["complete"] and played["decisions"]
            for metric in ("rank", "survival_ticks"):
                assert played["standing"][metric] == episode[metric]
        assert practice[17002]["policy_sha256"] == _sha256(candidate_policy)

        assert event["status"] in {"promoted", "rejected_gate"}
        expected_policy = candidate_policy if event["status"] == "promoted" else parent_policy
        assert final.files[path].content == expected_policy
