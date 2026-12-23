# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
import sys
from pathlib import Path

import pytest

from corsi.adapters.target.base import SnapshotTarget
from corsi.adapters.target.command import LocalCommandTarget
from corsi.contracts.benchmark import Task
from corsi.contracts.models import FileState
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot


@pytest.fixture
def candidate(tmp_path):
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    snapshot = store.save(build_snapshot({
        "answer.txt": FileState(b"42", False),
        "context/private": FileState(b"hidden", False),
    }))
    return snapshot.snapshot_id


def test_bridge_receives_actual_candidate(tmp_path, candidate):
    task = Task("q1", "content1", "train", {"question": "6 * 7?"}, repetition=2)
    calls = []

    class TeamBridge(SnapshotTarget):
        retry_safe = False

        def include_resource(self, path):
            return path == "answer.txt"

        def run_candidate(self, workspace, snapshot_id, received_task, *, timeout):
            # The service boundary is replaced; snapshot preparation remains real.
            calls.append((workspace, snapshot_id, received_task, timeout))
            assert not (workspace / "context").exists()
            return dict(
                status="completed",
                output={"answer": (workspace / "answer.txt").read_text(), "trace": "team-native trace"},
            )

    result = TeamBridge(tmp_path).execute(candidate, task, timeout=10)
    workspace, snapshot_id, received_task, remaining = calls[0]
    assert snapshot_id == candidate
    assert received_task == task
    assert 0 < remaining <= 10
    assert result["output"] == {"answer": "42", "trace": "team-native trace"}
    assert result["elapsed"] >= 0
    assert not workspace.exists()


@pytest.mark.parametrize("timeout", [0])
def test_invalid_timeout_does_not_dispatch(tmp_path, timeout):
    with pytest.raises(TimeoutError):
        LocalCommandTarget(tmp_path).execute("missing", None, timeout=timeout)


def test_bridge_failure_propagates_and_cleans_workspace(tmp_path, candidate):
    from corsi.substrate.process.supervision import ExecutionUncertain

    workspaces = []

    class UncertainBridge(SnapshotTarget):
        def run_candidate(self, workspace, snapshot_id, task, *, timeout):
            workspaces.append(Path(workspace))
            raise ExecutionUncertain("remote termination not confirmed")

    with pytest.raises(ExecutionUncertain, match="remote termination"):
        UncertainBridge(tmp_path).execute(candidate, None, timeout=10)
    assert not workspaces[0].exists()


def test_cann_subclass_publishes_only_project_for_server_grading(tmp_path):
    import io
    import tarfile

    from corsi.adapters.target.cannbench.product import CannBenchProduct

    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    snapshot = store.save(build_snapshot({
        "project/build.sh": FileState(b"echo candidate", False),
        "context/knowledge": FileState(b"not an execution resource", False),
    }))
    task = Task("operator", "content", "train", {"spec_dir": "level1/exp"})
    from types import SimpleNamespace

    target = CannBenchProduct(tmp_path, "level1/exp")
    target.execution = SimpleNamespace(
        score_project=lambda snapshot, task, data, project, **kw: {"artifacts": [project]},
    )
    result = target.execute(snapshot.snapshot_id, task, timeout=10)
    assert result["output"]["snapshot_id"] == snapshot.snapshot_id
    assert result["output"]["task_id"] == "operator"
    reference = result["output"]["project"]
    assert result["artifacts"] == [reference]
    with tarfile.open(fileobj=io.BytesIO((tmp_path / reference["path"]).read_bytes()), mode="r:gz") as bundle:
        assert bundle.getnames() == ["build.sh"]
        assert bundle.extractfile("build.sh").read() == b"echo candidate"


@pytest.mark.parametrize("exit_code", [3])
def test_local_command_executes_selected_program(tmp_path, exit_code):
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    program = (
        "import json, sys\nfrom pathlib import Path\n"
        "task = json.load(sys.stdin)\n"
        "print(Path('prompt.txt').read_text() + task['public_input']['question'])\n"
        "print('tool trace', file=sys.stderr)\n"
        f"sys.exit({exit_code})\n"
    )
    snapshot = store.save(build_snapshot({
        "run.py": FileState(program.encode(), False),
        "prompt.txt": FileState(b"candidate B: ", False),
    }))
    target = LocalCommandTarget.from_runtime(
        {"command": [sys.executable, "run.py"]}, {"directory": tmp_path},
    )
    task = Task("q", "c", "train", {"question": "hello"})
    result = target.execute(snapshot.snapshot_id, task, timeout=15)
    assert result["output"] == "candidate B: hello"
    assert result["status"] == ("completed" if exit_code == 0 else "failed")
    evidence = json.loads((tmp_path / result["artifacts"][0]["path"]).read_bytes())
    assert evidence["stderr"].strip() == "tool trace"
    assert evidence["execution"]["returncode"] == exit_code
    assert evidence["execution"]["scope_closed"]
