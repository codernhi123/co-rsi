# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Slow admission/storage must not erase the independent termination check."""

from types import SimpleNamespace

import pytest

from corsi.substrate.execution import supervisor as execution
from corsi.substrate.process import process_scope


@pytest.mark.parametrize("slow_phase", ["admission", "registrations"])
def test_slow_persistence_preserves_two_real_empty_observations(monkeypatch, tmp_path, slow_phase):
    clock = [0.0]
    observed = []
    calls = []
    fake_time = SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    monkeypatch.setattr(execution, "time", fake_time)
    monkeypatch.setattr(process_scope, "time", fake_time)

    def close(root, deadline):
        assert deadline == 5
        calls.append("closed")
        if slow_phase == "admission":
            clock[0] += 6

    def registered(root):
        if slow_phase == "registrations":
            clock[0] += 6
        return [dict(pid=123, pgid=123, start="owned")]

    def observe(groups):
        observed.append(clock[0])
        return dict(complete=True, members=[])

    monkeypatch.setattr(execution, "close_admission", close)
    monkeypatch.setattr(execution, "records", registered)
    monkeypatch.setattr(execution, "_kill_group", lambda pid, identity: calls.append("signal"))
    original = process_scope.confirm_empty
    monkeypatch.setattr(
        execution,
        "confirm_empty",
        lambda groups, **kwargs: original(groups, probe=SimpleNamespace(backend="test", observe=observe), **kwargs),
    )
    worker = SimpleNamespace(pid=123, wait=lambda timeout: calls.append(("wait", timeout)))
    proof = execution._close_process_scope(worker, dict(start="owned"), tmp_path)
    assert calls == ["closed", "signal", ("wait", 5)]
    assert len(observed) == 2 and observed[0] >= 6
    assert proof["confirmed"] and proof["empty_observations"] == 2
    assert proof["admission_closed"] and proof["in_flight"] == 0


def test_incomplete_or_single_observation_never_confirms(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(
        process_scope,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _: clock.__setitem__(0, 6)),
    )
    probe = SimpleNamespace(backend="test", observe=lambda groups: dict(complete=True, members=[]))
    with pytest.raises(execution.ExecutionUncertain) as caught:
        process_scope.confirm_empty({123}, deadline=5, probe=probe)
    assert caught.value.evidence["empty_observations"] == 1
    assert caught.value.evidence["confirmed"] is False


def test_admission_failure_never_signals_or_confirms(monkeypatch, tmp_path):
    def fail(*args):
        raise execution.ExecutionUncertain("registration unresolved")

    monkeypatch.setattr(execution, "close_admission", fail)
    monkeypatch.setattr(execution, "_kill_group", lambda *args: pytest.fail("must not signal"))
    monkeypatch.setattr(execution, "confirm_empty", lambda *args, **kwargs: pytest.fail("must not confirm"))
    with pytest.raises(execution.ExecutionUncertain, match="registration unresolved"):
        execution._close_process_scope(SimpleNamespace(pid=123), {}, tmp_path)


def test_spent_shared_deadline_reproduces_zero_observations(monkeypatch):
    # The historical supervisor passed a deadline created before slow storage.
    monkeypatch.setattr(process_scope, "time", SimpleNamespace(monotonic=lambda: 6))
    probe = SimpleNamespace(backend="test", observe=lambda groups: pytest.fail("already expired"))
    with pytest.raises(execution.ExecutionUncertain) as caught:
        process_scope.confirm_empty({123}, deadline=5, probe=probe)
    assert caught.value.evidence["observations"] == 0
    assert caught.value.evidence["last_observation"] is None
