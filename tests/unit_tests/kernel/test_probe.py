# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import time
from types import SimpleNamespace

import pytest

from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.dispatch.worker import publish, read
from corsi.kernel.evaluation.probe import ProbeService
from corsi.substrate.metering.llm_meter import BudgetExhausted
from tests.support.rollout_report import report


class MemoryJournal:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def put(self, key, value):
        self.values[key] = value
        return value


class Kernel:
    def __init__(self):
        self.tasks = [
            SimpleNamespace(task_id="t0", split="train"),
            SimpleNamespace(task_id="t1", split="train"),
            SimpleNamespace(task_id="secret", split="val"),
        ]
        self.journal = MemoryJournal()
        self.calls = []
        self.stop = None

    def stop_reason(self):
        return self.stop

    def checkpoint(self, name):
        pass

    def evaluate(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return report(args[1])


def send(directory, name, request):
    (directory / "probe").mkdir(exist_ok=True)
    path = directory / "probe" / f"{name}.request.json"
    publish(path, request)
    return path.with_name(f"{name}.response.json")


def test_probe_rejects_ungranted_scope_without_evaluation(tmp_path):
    kernel = Kernel()
    for idx, (snapshot, tasks) in enumerate(
        (("foreign", ["t0"]), ("parent", ["secret"]), ("parent", []), ("parent", ["t0", "t0"]))
    ):
        response = send(tmp_path, f"req-{idx}", dict(snapshot_id=snapshot, task_ids=tasks))
        ProbeService(kernel, "attempt", "parent", "child", time.time() + 10)(tmp_path)
        assert read(response)["status"] == "failed"
    assert not kernel.calls


def test_completed_probe_reuses_durable_result_after_response_loss(tmp_path):
    kernel = Kernel()
    response = send(tmp_path, "one", dict(snapshot_id="parent", task_ids=["t0", "t1"]))
    deadline = time.time() + 10
    service = ProbeService(kernel, "attempt", "parent", "child", deadline)
    service(tmp_path)
    expected = read(response)
    response.unlink()
    service(tmp_path)
    assert read(response) == expected
    assert len(kernel.calls) == 1
    assert kernel.calls[0][1]["deadline"] == deadline
    # The same task set in another order is one logical request.
    other = send(tmp_path, "two", dict(snapshot_id="parent", task_ids=["t1", "t0"]))
    service(tmp_path)
    assert read(other) == expected
    assert len(kernel.calls) == 1


def test_probe_stop_is_not_a_fake_low_score(tmp_path):
    for stop in ("budget_exhausted", "cancelled", "deadline"):
        work = tmp_path / stop
        work.mkdir()
        kernel = Kernel()
        kernel.stop = stop
        response = send(work, "one", dict(snapshot_id="parent", task_ids=["t0"]))
        with pytest.raises(BudgetExhausted, match=stop):
            ProbeService(kernel, "attempt", "parent", "child", time.time() + 10)(work)
        assert not response.exists()
        assert not kernel.calls


def test_expired_stage_does_not_start_evaluation(tmp_path):
    kernel = Kernel()
    send(tmp_path, "one", dict(snapshot_id="parent", task_ids=["t0"]))
    with pytest.raises(InvalidEvaluationResult, match="deadline"):
        ProbeService(kernel, "attempt", "parent", "child", time.time() - 1)(tmp_path)
    assert not kernel.calls


@pytest.mark.parametrize("tasks", [["t0"], ["t0", "t1"]])
def test_probe_allows_partial_or_full_authorized_train(tmp_path, tasks):
    kernel = Kernel()
    response = send(tmp_path, "one", dict(snapshot_id="child", task_ids=tasks))
    ProbeService(kernel, "attempt", "parent", "child", time.time() + 10)(tmp_path)
    assert read(response)["status"] == "completed"
    assert len(kernel.calls) == 1
    assert kernel.calls[0][0][1:5] == ("child", "train", "attempt", tuple(tasks))
