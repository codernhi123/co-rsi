# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic wave/phase dispatch and frozen assignment reuse, without real backends."""

from types import SimpleNamespace

import pytest

from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.managed import plan_dispatch, plan_dispatch_steps
from corsi.kernel.runtime import Kernel


def test_waves_separate_cards_and_pair_phases_preserve_result_order(monkeypatch):
    hints = [
        dict(wave=0, phase=0, device="0"),
        dict(wave=0, phase=1, device="0"),
        dict(wave=0, phase=0, device="1"),
        dict(wave=0, phase=1, device="1"),
        dict(wave=1, phase=0, device="0"),
    ]
    monkeypatch.setattr("corsi.kernel.evaluation.managed.plan_dispatch", lambda *a: hints)
    calls = []

    def wave(requests, limit):
        assert len({r["evaluation_dispatch"]["device"] for r in requests}) == len(requests)
        assert all("dispatch_group" not in r for r in requests)
        calls.append([r["evaluation_id"] for r in requests])
        return [r["evaluation_id"] for r in requests]

    kernel = SimpleNamespace(_drive_evaluation_wave=wave)
    rows = [dict(evaluation_id=str(i), dispatch_group=str(i // 2)) for i in range(5)]
    assert Kernel._drive_evaluations(kernel, rows, 4) == list("01234")
    assert calls == [["0", "2"], ["1", "3"], ["4"]]


def test_recovery_reuses_frozen_plan_without_new_load_query():
    facts, calls = {}, []
    value = [dict(wave=0, phase=0, device="2")]

    def put(key, item):
        facts[key] = item
        return item

    def execute(*args, **kw):
        calls.append(args)
        return dict(status="completed", value=encode(value))

    kernel = SimpleNamespace(
        benchmark=dict(
            module="corsi.adapters.benchmark.cannbench.benchmark",
            name="CannBench",
            config={"eval": {"device_selection": {"policy": "least_busy"}}},
        ),
        journal=SimpleNamespace(get=facts.get, put=put),
        stop_reason=lambda: None,
        archive=SimpleNamespace(run_id="run"),
        config={"stage_timeout": 20},
        deadline=None,
        cancelled=lambda: False,
        executor=SimpleNamespace(recover=lambda _: None, execute=execute),
    )
    request = [dict(evaluation_id="one", snapshot_id="s", split="train")]
    assert plan_dispatch(kernel, request) == value
    assert plan_dispatch(kernel, request) == value
    assert len(calls) == 1

    cooperative = [dict(evaluation_id="two", snapshot_id="s", split="train")]
    steps = plan_dispatch_steps(kernel, cooperative)
    dispatch = next(steps)
    assert dispatch.args[2:] == ("plan_evaluations", [cooperative])
    with pytest.raises(StopIteration) as completed:
        steps.send(dict(status="completed", value=encode(value)))
    assert completed.value.value == value
    assert plan_dispatch(kernel, cooperative) == value
    assert len(calls) == 1


@pytest.mark.parametrize("dispatch", [None, {"device": "2", "policy": "paired"}])
def test_evaluator_binds_dispatch_to_target_and_benchmark(monkeypatch, dispatch):
    def managed(executor, target, benchmark, cancelled):
        return SimpleNamespace(target=target, benchmark=benchmark)

    monkeypatch.setattr("corsi.kernel.evaluation.managed.ManagedEvaluation", managed)
    monkeypatch.setattr("corsi.kernel.runtime.EvaluationRecorder", lambda *a, **kw: None)
    monkeypatch.setattr(
        "corsi.kernel.runtime.Evaluator", lambda tasks, target, benchmark, *a, **kw: (target, benchmark),
    )
    target = {"runtime": {"run_id": "run"}}
    benchmark = {"runtime": {"run_id": "run"}, "prepared": {}}
    kernel = SimpleNamespace(target=target, benchmark=benchmark, executor=None, tasks=(), archive=None,
                             config={"primary_metric": "score"}, meter=None)
    bound_target, bound_benchmark = Kernel._evaluation_evaluator(kernel, evaluation_dispatch=dispatch)
    assert bound_target["runtime"].get("evaluation_dispatch") == dispatch
    assert bound_benchmark["runtime"].get("evaluation_dispatch") == dispatch
    assert "evaluation_dispatch" not in target["runtime"]
    assert "evaluation_dispatch" not in benchmark["runtime"]
