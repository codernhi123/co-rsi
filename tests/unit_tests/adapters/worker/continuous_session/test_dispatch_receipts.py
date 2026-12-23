# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dispatch entry point and verification of continuous-session receipts."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from corsi.adapters.worker.continuous_session import dispatch
from corsi.adapters.worker.continuous_session.manager import read_json
from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from tests.unit_tests.adapters.worker.candidate_workspace import candidate
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import config, context, session_directory
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import (
    fixture_import_path as fixture_import_path,
)


def test_dispatch_script_bootstraps_source_package_without_pythonpath(tmp_path):
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, str(Path(dispatch.__file__)), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--prompt-file" in result.stdout and "--state-dir" in result.stdout


@pytest.mark.usefixtures("fixture_import_path")
@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_resume_with_different_native_identity_is_rejected(tmp_path):
    store, parent, guard, scope = candidate(tmp_path)
    # The first fixture receipt establishes the fake identity. The second turn
    # must then reject the fixture's actual checkpoint with another identity.
    mutator = AgenticMutator(**config(tmp_path, "wrong_session"))
    with store.edit(parent, guard) as view:
        mutator.optimize(view, DiagnosisReport(parent.snapshot_id, "Improve"), context(scope, {}, "attempt-0"))
    with store.edit(parent, guard) as view:
        with pytest.raises(InvalidOperatorOutput, match="reported failed delivery"):
            mutator.optimize(
                view,
                DiagnosisReport(parent.snapshot_id, "Improve"),
                context(scope, {}, "attempt-1"),
            )
        assert view.read_bytes("main.py") == parent.files["main.py"].content
    assert read_json(session_directory(tmp_path) / "session.json")["status"] == "blocked"


@pytest.mark.parametrize("mode", ["missing_receipt", "failed_receipt"])
@pytest.mark.usefixtures("fixture_import_path")
@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_unverified_receipt_blocks_future_turns(tmp_path, mode):
    store, parent, guard, scope = candidate(tmp_path)
    mutator = AgenticMutator(**config(tmp_path, mode))
    with store.edit(parent, guard) as view:
        with pytest.raises(ValueError, match="verified stopped-session receipt"):
            mutator.optimize(
                view,
                DiagnosisReport(parent.snapshot_id, "Improve"),
                context(scope, {}, "attempt-0"),
            )
        assert view.read_bytes("main.py") == parent.files["main.py"].content
    assert read_json(session_directory(tmp_path) / "session.json")["status"] == "blocked"
    with store.edit(parent, guard) as view:
        with pytest.raises(ValueError, match="uncertain"):
            mutator.optimize(
                view,
                DiagnosisReport(parent.snapshot_id, "Improve"),
                context(scope, {}, "attempt-1"),
            )
    assert len(read_json(session_directory(tmp_path) / "offline-native.json")["history"]) == 1
