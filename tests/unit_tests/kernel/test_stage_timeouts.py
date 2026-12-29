# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed logical deadlines and retry authorization through subprocess_exec dispatch."""

import time

import pytest

from corsi.contracts.models import OperatorContext, ScopeView
from corsi.kernel.dispatch.worker import ExecutionFailed, ExecutionUncertain
from corsi.kernel.recipe import RecipeError
from corsi.orchestration.subprocess_exec import execute_read_subprocess_steps
from tests.support.recipe import resolve
from tests.unit_tests.kernel.runtime_scenarios import make_kernel


def intercept_dispatch(kernel, execute):
    def iterate(*args, **kwargs):
        yield from ()
        return execute(*args, **kwargs)

    kernel.executor.iterate = iterate


def _run_read(kernel, key, slot, *, args_req=None, timeout_s=None):
    eff_timeout = kernel.hooks.resolve_timeout("compute", slot) if timeout_s is None else timeout_s
    spec = kernel.operators[slot]
    method = {
        "select": "select",
        "rollout": "plan_rollout",
        "diagnose": "diagnose",
        "filter": "check",
        "gate": "decide",
    }[slot]
    return kernel.coordinator.run_calls(
        [
            lambda: execute_read_subprocess_steps(
                kernel,
                key,
                spec,
                method=method,
                request=args_req,
                ctx=OperatorContext(call_id=key),
                role=slot,
                slot=slot,
                timeout_s=eff_timeout,
            )
        ]
    )[0]


@pytest.mark.parametrize(
    ("value", "path"),
    [
        (None, "stage_overrides"),
        ({"unknown": {"timeout": 1}}, "unknown"),
        ({"optimize": {}}, "optimize.timeout"),
        ({"optimize": {"timeout": True}}, "optimize.timeout"),
        ({"optimize": {"timeout": 0}}, "optimize.timeout"),
        ({"optimize": {"timeout": float("inf")}}, "optimize.timeout"),
        ({"optimize": {"timeout": 1, "retry": 2}}, "optimize.retry"),
    ],
)
def test_recipe_rejects_invalid_overrides(recipe_config, tmp_path, value, path):
    recipe_config["loop"]["stage_overrides"] = value
    with pytest.raises(RecipeError, match=path):
        resolve(recipe_config, tmp_path)
    assert not (tmp_path / "prepare.log").exists()


@pytest.mark.usefixtures("configuration_checks")
def test_equivalent_override_identity(recipe_config, tmp_path):
    original = resolve(recipe_config, tmp_path).config
    recipe_config["loop"]["stage_overrides"] = {"optimize": {"timeout": original["loop"]["stage_timeout"]}}
    assert resolve(recipe_config, tmp_path).config == original
    recipe_config["loop"]["stage_overrides"]["optimize"]["timeout"] = 123
    assert resolve(recipe_config, tmp_path).config["loop"]["stage_overrides"] == {"optimize": {"timeout": 123}}


@pytest.mark.parametrize(("safe", "count"), [(True, 3), (False, 1)])
def test_retry_preserves_deadline_and_requires_safe(tmp_path, safe, count):
    kernel, _ = make_kernel(tmp_path, stage_overrides={"select": {"timeout": 15}})
    kernel.operators["select"]["retry_safe"] = safe
    calls = []

    def execute(*args, **kwargs):
        timing = kernel.journal.get("attempt:select:deadline")
        assert timing["effective_timeout"] == 15
        assert kwargs["timeout"] == 15
        assert kwargs["deadline"] == timing["deadline"]
        calls.append(kwargs["deadline"])
        return dict(status="failed", retryable=True, reason="temporary")

    intercept_dispatch(kernel, execute)
    with pytest.raises(ExecutionFailed):
        _run_read(kernel, "attempt:select", "select")
    assert len(calls) == count and len(set(calls)) == 1


def test_expired_stage_does_not_dispatch_or_refresh(tmp_path):
    kernel, _ = make_kernel(tmp_path)
    deadline = time.time() - 1
    kernel.journal.put("attempt:select:deadline", dict(deadline=deadline))

    def reject_expired_dispatch(*a, **kw):
        return pytest.fail("Expired execution dispatched")

    kernel.executor.iterate = reject_expired_dispatch
    with pytest.raises(TimeoutError, match="deadline"):
        _run_read(kernel, "attempt:select", "select")
    assert kernel.journal.get("attempt:select:deadline")["deadline"] == deadline
    assert kernel.journal.get("attempt:select:start:0") is None


def test_old_start_without_timestamp_fails_closed(tmp_path):
    kernel, _ = make_kernel(tmp_path)
    kernel.journal.put("attempt:select:start:0", dict(execution_id="run:attempt:select:0", workspace=None))

    def missing_execution(identity):
        return None

    kernel.executor.recover = missing_execution
    with pytest.raises(ExecutionUncertain):
        _run_read(kernel, "attempt:select", "select")
    assert kernel.journal.get("attempt:select:deadline") is None


def test_timeout_never_retries(tmp_path):
    kernel, _ = make_kernel(tmp_path)
    kernel.operators["select"]["retry_safe"] = True
    calls = []

    def execute(*args, **kwargs):
        calls.append(args)
        return dict(status="timeout", retryable=True, reason="timeout")

    intercept_dispatch(kernel, execute)
    with pytest.raises(TimeoutError):
        _run_read(kernel, "attempt:select", "select")
    assert len(calls) == 1


@pytest.mark.parametrize("stage", ["select", "rollout", "diagnose", "filter", "gate"])
def test_all_stages_persist_timing_before_dispatch(tmp_path, stage):
    kernel, _root = make_kernel(tmp_path / stage, stage_timeout=30, stage_overrides={stage: {"timeout": 20}})
    kernel.deadline = time.time() + 10

    def execute(*args, **kwargs):
        timing = kernel.journal.get(f"attempt:{stage}:deadline")
        assert timing["effective_timeout"] == 20
        assert timing["deadline"] == kernel.deadline == kwargs["deadline"]
        return dict(status="timeout", reason="timeout", retryable=False)

    intercept_dispatch(kernel, execute)
    req = ScopeView("candidate", {}) if stage == "filter" else None
    with pytest.raises(TimeoutError):
        _run_read(kernel, f"attempt:{stage}", stage, args_req=req)


def test_timing_write_failure_prevents_execution(tmp_path):
    kernel, _ = make_kernel(tmp_path)

    def failed(*args):
        raise OSError("disk unavailable")

    kernel.journal.put = failed

    def reject_untimed_dispatch(*a, **kw):
        return pytest.fail("Dispatched without timing")

    kernel.executor.iterate = reject_untimed_dispatch
    with pytest.raises(OSError, match="disk unavailable"):
        _run_read(kernel, "attempt:select", "select")


def test_completed_legacy_result_can_commit_without_start_timestamp(tmp_path):
    from corsi.kernel.dispatch.worker import encode

    kernel, _ = make_kernel(tmp_path)
    kernel.journal.put("attempt:select:start:0", dict(execution_id="run:attempt:select:0", workspace=None))

    def recover_saved(identity):
        return dict(status="completed", value=encode("saved"))

    kernel.executor.recover = recover_saved

    def reject_repeat_dispatch(*a, **kw):
        return pytest.fail("Completed result dispatched again")

    kernel.executor.iterate = reject_repeat_dispatch
    assert _run_read(kernel, "attempt:select", "select") == "saved"
    assert kernel.journal.get("attempt:select:deadline") is None
