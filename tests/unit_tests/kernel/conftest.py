# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixtures for recovery from a genuinely completed managed execution."""

import hashlib
import shutil

import pytest


@pytest.fixture(scope="session")
def completed_current_execution(tmp_path_factory):
    from corsi.kernel.dispatch.worker import ProcessExecutor
    from tests.unit_tests.kernel.runtime_scenarios import spec

    directory = tmp_path_factory.mktemp("current-execution")
    executor = ProcessExecutor(directory / "executions")
    result = executor.execute(
        "current",
        spec("Operators", directory / "pids"),
        "background",
        [],
        timeout=5,
        kwargs={"delay": 0},
    )
    assert result["status"] == "completed"
    return executor.directory / hashlib.sha256(b"current").hexdigest()


@pytest.fixture
def current_execution_copy(tmp_path, completed_current_execution):
    from corsi.kernel.dispatch.worker import ProcessExecutor

    executor = ProcessExecutor(tmp_path / "executions")
    directory = executor.directory / completed_current_execution.name
    shutil.copytree(completed_current_execution, directory)
    assert executor.recover("current")["status"] == "completed"
    return executor, directory
