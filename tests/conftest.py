# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixtures shared by module behavior tests and integration scenarios."""

import pytest


@pytest.fixture(autouse=True)
def isolated_proxy_environment(monkeypatch):
    """Local fake providers must not inherit the developer's outbound proxy."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def local_component_checks(monkeypatch):
    """Validate trusted test components without a process per reference.

    Opt in only when testing configuration semantics or downstream behavior.
    Process isolation, timeout and checker recovery tests use the real executor.
    Assembly/runtime executors and the process self-check remain real.
    """
    from corsi.kernel import recipe
    from corsi.kernel.dispatch.worker import decode, encode

    class ComponentChecks(recipe.ProcessExecutor):
        def execute(self, execution_id, operator, method, args, *, timeout, cancelled):
            if not (operator == dict(module=recipe.__name__, name="ComponentCheck")):
                raise AssertionError
            if not (method == "check"):
                raise AssertionError
            if not (not cancelled()):
                raise AssertionError("Cancellation requires a real process test")
            value = recipe.ComponentCheck().check(*decode(encode(args)))
            return dict(status="completed", value=encode(value))

    monkeypatch.setattr(recipe, "ProcessExecutor", ComponentChecks)


@pytest.fixture
def direct_evaluation(monkeypatch, local_component_checks):
    """Use Evaluator's real direct-call path for HTTP/retry/scoring rules.

    Keep adapters, HTTP, recording and metering real. This fixture cannot prove
    process ownership, interrupted-call recovery, or supervisor error transport.
    Opt in only for rules; full-chain and process-lifecycle tests keep supervision.
    """
    from corsi.kernel import runtime
    from corsi.kernel.evaluation.evaluator import Evaluator

    def evaluator(*args, call_runner, **kwargs):
        if not (call_runner is not None):
            raise AssertionError
        return Evaluator(*args, call_runner=None, **kwargs)

    monkeypatch.setattr(runtime, "Evaluator", evaluator)


@pytest.fixture
def recipe_config(tmp_path):
    from tests.support.recipe import make_config

    return make_config(tmp_path)
