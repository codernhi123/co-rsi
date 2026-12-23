# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated backend selection, option validation, and JiuwenSwarm transport separation contracts."""

import sys
import unittest
from unittest.mock import patch

import pytest

from corsi.adapters.shared.backends import create_target, create_worker
from corsi.adapters.target.harness.legacy import SnapshotHarness
from corsi.harness.harness_options import native_llm, native_options, normalize_native
from corsi.harness.liteagent import LiteAgent
from tests.unit_tests.adapters.jiuwenswarm_options import native


class BackendSelectionTests(unittest.TestCase):
    def test_external_backend_is_selected_without_importing_its_framework(self):
        from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter

        target = create_target({}, "jiuwenswarm", source_dir="external-source", python_executable="external-python")
        self.assertIsInstance(target, JiuwenSwarmAdapter)
        self.assertEqual(target.python_executable, "external-python")
        self.assertNotIn("jiuwenswarm", sys.modules)
        with self.assertRaises(ValueError):
            create_target({}, "unavailable")


class BackendValidationTests(unittest.TestCase):
    def test_invalid_options_fail_before_agent_process_creation(self):
        cases = [{"max_turns": value} for value in (0, -1, True, "3")]
        cases += [{"timeout": value} for value in (0, -1, False, float("inf"), float("nan"))]
        cases += [{"llm": {key: value}} for key in ("max_tokens", "llm_max_retries") for value in (0, -1, True, "5")]
        cases += [{"llm": {"model_api": value}} for value in ("invalid", None, [], True)]
        with patch("corsi.harness.liteagent.runtime.process.ProcessRun") as process:
            for config in cases:
                with self.subTest(config=config), self.assertRaises(ValueError):
                    LiteAgent(config)
            process.assert_not_called()
        for factory in (create_target, create_worker):
            for backend in ("liteagent", "jiuwenswarm"):
                options = {"source_dir": "unused"} if backend == "jiuwenswarm" else {}
                with (
                    self.subTest(factory=factory.__name__, backend=backend),
                    self.assertRaises(ValueError),
                ):
                    factory({}, backend, max_turns=0, **options)


def test_task_bridge_policy_does_not_change_fixed_native_model_api(monkeypatch):
    config = SnapshotHarness.normalize_config(
        native(
            container_image="fixture:jiuwen",
            model_only_network=True,
            trusted_model_gateway=True,
            upstream_stream=True,
            max_turns=3,
            max_calls=10,
            reasoning_effort="high",
        ),
        base_dir=None,
    )
    monkeypatch.setenv("MODEL_NAME", "fixture-model")
    llm = native_llm(config)
    assert set(llm) == {"api_key", "base_url", "model_name", "max_tokens"}
    assert config["model_api"] == "auto"
    options = native_options(config)
    assert options["max_calls"] == 10 and options["max_turns"] == 3
    assert options["gateway_reasoning_effort"] == "high"


@pytest.mark.parametrize(
    "options",
    [
        dict(model_api="chat_completions"),
        dict(upstream_stream=True, max_calls=0),
    ],
)
def test_unsupported_or_ineffective_policy_is_rejected(options):
    with pytest.raises(ValueError):
        normalize_native(native(**options), None)
