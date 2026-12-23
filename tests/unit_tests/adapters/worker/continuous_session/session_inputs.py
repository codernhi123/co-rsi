# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for continuous session mutator fixtures."""

import dataclasses
import json

import pytest

from corsi.contracts.interfaces import OptimizeContext
from tests.support.paths import PROJECT


def config(tmp_path, mode="edit", **session_overrides):
    session = dict(
        enabled=True,
        directory=str(tmp_path / "conversation"),
        scope_id="0123456789abcdef",
        backend="offline-test",
        model="offline-no-model",
        input_fingerprint="a" * 64,
        adapter=dict(module="tests.fixtures.continuous_session_driver", name="OfflineSessionDriver"),
        driver=dict(mode=mode, env_names=["PYTHONPATH"]),
    )
    session.update(session_overrides)
    return dict(session=session, timeout=20)


def context(scope, records, call_id):
    return OptimizeContext(
        call_id=call_id,
        config=dict(scope=json.dumps(dataclasses.asdict(scope)),
                    worker_session='["test-run","optimize","optimize",0]'),
        record=lambda name, value: records.setdefault(name, value),
    )


@pytest.fixture
def fixture_import_path(monkeypatch):
    # Custom adapters are trusted host extensions. Their package must be
    # installed or explicitly importable; the normal dispatcher adds the workspace root.
    monkeypatch.setenv("PYTHONPATH", str(PROJECT))


def recipe_with_continuous_session(recipe_config, tmp_path):
    recipe_config["orchestrator"]["operators"]["optimize"] = dict(
        use="agentic_mutator",
        config=dict(timeout=1320, session=dict(
            enabled=True,
            directory=str(tmp_path / "conversation"),
            scope_id="0123456789abcdef",
            backend="jiuwenswarm",
            model="offline-model",
            input_fingerprint="a" * 64,
            driver=dict(
                source_dir="/absolute/pinned/JiuwenSwarm",
                core_source_dir="/absolute/pinned/agent-core",
                python_executable="/absolute/jiuwen-venv/bin/python",
                api_key_env="CORSI_MODEL_API_KEY",
                base_url_env="CORSI_MODEL_BASE_URL",
                timeout=900,
                preflight_timeout=60,
                max_turns=30,
                max_tokens=4096,
                env_names=[],
            ),
        )),
    )
    recipe_config["loop"]["stage_timeout"] = 1380
    recipe_config["worker"] = None
    return recipe_config


def session_directory(root):
    (directory,) = (root / "conversation").iterdir()
    return directory
