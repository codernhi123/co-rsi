# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise frozen submissions through the Office dataset and diagnostic contracts."""

import io
import json
import tarfile

import pytest

from corsi.adapters.benchmark.judge.quality import diagnose
from examples.workbuddy_office import replay

pytest_plugins = ["tests.unit_tests.adapters.benchmark.workbuddy_office.test_data"]


@pytest.fixture
def batch(office, monkeypatch):
    monkeypatch.setitem(replay.OUTPUTS, "id-1", "output/result.xlsx")
    config = dict(archive="local.tar.gz", image="office", task_ids=["id-1"], timeout=600)
    ref = dict(use="workbuddy_office", variant="rule", config=config)
    sha = replay.digest(b"workbook")
    (office["root"] / sha).write_bytes(b"workbook")
    rows = [
        dict(task_id="id-1", candidate_id="a", sha256=sha, reward=0.7),
        dict(task_id="id-1", candidate_id="b", missing=True),
    ]
    return ref, rows, dict(base_dir=office["root"], directory=office["root"])


@pytest.mark.parametrize("change", ["digest", "duplicate", "reward", "task", "legacy", "judge"])
def test_reject_invalid_batch_before_sandbox(batch, change):
    ref, rows, paths = batch
    if change == "digest":
        (paths["directory"] / rows[0]["sha256"]).write_bytes(b"changed")
    elif change == "duplicate":
        rows[1]["candidate_id"] = "a"
    elif change == "reward":
        rows[0]["reward"] = 1.5
    elif change == "task":
        rows[1]["task_id"] = "id-2"
    elif change == "legacy":
        ref["use"] = "workbuddy_rule"
    else:
        del ref["variant"]
    with pytest.raises(ValueError):
        replay.replay(ref, rows, **paths)


class Sandbox:
    def __init__(self):
        self.closed = []

    async def preflight(self, level):
        assert level == "runc"

    async def create(self, spec):
        assert spec.network_mode == "no-network" and spec.image == "task-image"
        return {}

    async def copy_in(self, handle, payload, destination):
        assert destination == "/workspace"
        with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
            handle["file"] = archive.extractfile("output/result.xlsx").read()

    async def destroy(self, handle):
        self.closed.append(handle)
        return True


@pytest.mark.parametrize("mismatch", [False, True])
def test_replay_workbook_and_confirm_missing(batch, monkeypatch, mismatch):
    ref, rows, paths = batch
    backend = Sandbox()
    monkeypatch.setattr(replay.workspace, "acquire", lambda settings: backend)
    monkeypatch.setattr(replay.workspace, "task_image", lambda task, image: "task-image")

    async def verify(backend, handle, task, *, scoring, judge_model, timeout):
        assert task.name == "id-1" and scoring == "rules" and judge_model is None and timeout == 600
        score = 0.75 if handle else 0.0
        return dict(score=score, rules_score=score, evidence=dict(missing=not handle and not mismatch))

    monkeypatch.setattr(replay.verifier, "verify", verify)
    if mismatch:
        with pytest.raises(ValueError, match="delivery"):
            replay.replay(ref, rows, **paths)
    else:
        result = replay.replay(ref, rows, **paths)
        output = io.StringIO()
        replay.write_jsonl(output, result)
        paired = [json.loads(line) for line in output.getvalue().splitlines()]
        assert paired[0]["reference"] == 0.75 and paired[0]["reward"] == 0.7
        assert paired[1]["status"] == "missing" and "reference" not in paired[1]
        assert diagnose(paired)["reference"]["mean"] == 0.375
    assert backend.closed == [{"file": b"workbook"}, {}]
