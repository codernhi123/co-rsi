# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for HarborTaskLoader pre-load static checks, splitting, and oracle calibration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from adapters.benchmarks.harbor import (
    HarborTaskLoader,
    HarborTaskValidationError,
    validate_harbor_task_static,
)
from corsi.substrate.evaluation.bundles import build_tar_bytes, extract_tar_bytes_map
from corsi.substrate.evaluation.outcomes import VerdictState
from corsi.substrate.sandbox.backends.protocol import (
    BackendCapabilities,
    ExecResult,
    IsolationLevel,
    SandboxSpec,
)

pytestmark = pytest.mark.unit


def _create_valid_harbor_task(root: Path) -> Path:
    task_dir = root / "sample-harbor-task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "verifier").mkdir(parents=True)
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "solution").mkdir(parents=True)

    (task_dir / "task.toml").write_text(
        'task_id = "sample-harbor-task"\n'
        'isolation_mode = "shared"\n'
        '[environment]\n'
        'allow_internet = false\n'
        'isolation_mode = "shared"\n'
        'network_mode = "internal"\n'
        '[verifier]\n'
        'allow_internet = false\n'
        'reward_path = "logs/verifier/reward.txt"\n',
        encoding="utf-8",
    )
    (task_dir / "instruction.md").write_text("Write answer.txt containing 42.\n", encoding="utf-8")
    (task_dir / "environment" / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    (task_dir / "environment" / "docker-compose.yaml").write_text(
        "services:\n  app:\n    build: .\n    volumes:\n      - workdata:/workspace\n",
        encoding="utf-8",
    )
    (task_dir / "verifier" / "test.sh").write_text(
        "#!/bin/sh\npip install --no-index --find-links /wheels pytest\npython3 tests/test_outputs.py\n",
        encoding="utf-8",
    )
    (task_dir / "tests" / "test_outputs.py").write_text(
        "from pathlib import Path\n"
        "assert Path('answer.txt').read_text().strip() == '42'\n",
        encoding="utf-8",
    )
    (task_dir / "solution" / "solve.sh").write_text(
        "#!/bin/sh\necho 42 > answer.txt\n",
        encoding="utf-8",
    )
    return task_dir


def test_harbor_loader_rejects_allow_internet_and_public_network(tmp_path: Path) -> None:
    loader = HarborTaskLoader()
    for bad_toml in (
        '[verifier]\nallow_internet = true\n',
        '[environment]\nallow_internet = true\n',
        '[environment]\nnetwork = "public"\n',
        '[verifier]\nnetwork_mode = "public"\n',
        'allow_internet = true\n',
    ):
        task_dir = _create_valid_harbor_task(tmp_path / f"case-{abs(hash(bad_toml))}")
        (task_dir / "task.toml").write_text(bad_toml, encoding="utf-8")
        violations = validate_harbor_task_static(task_dir)
        assert any("check-allow-internet" in v for v in violations)
        with pytest.raises(HarborTaskValidationError, match="check-allow-internet"):
            loader.load(task_dir)


@pytest.mark.parametrize(
    "bad_line",
    [
        "pip install pytest",
        "apt-get install -y curl",
        "curl -sSL https://example.com/script.sh",
        "git clone https://example.com/repo.git",
    ],
)
def test_harbor_loader_rejects_unbaked_online_verifier_tooling(tmp_path: Path, bad_line: str) -> None:
    task_dir = _create_valid_harbor_task(tmp_path)
    (task_dir / "verifier" / "test.sh").write_text(f"#!/bin/sh\n{bad_line}\n", encoding="utf-8")

    violations = validate_harbor_task_static(task_dir)
    assert any("check-verifier-tooling-baked" in v for v in violations)
    with pytest.raises(HarborTaskValidationError, match="check-verifier-tooling-baked"):
        HarborTaskLoader().load(task_dir)


def test_harbor_loader_rejects_unbaked_online_fetch_in_python_test(tmp_path: Path) -> None:
    task_dir = _create_valid_harbor_task(tmp_path)
    (task_dir / "tests" / "test_outputs.py").write_text(
        'import subprocess\nsubprocess.run(["pip install requests"])\n',
        encoding="utf-8",
    )
    with pytest.raises(HarborTaskValidationError, match="check-verifier-tooling-baked"):
        HarborTaskLoader().load(task_dir)


@pytest.mark.parametrize(
    "compose_text",
    [
        "services:\n  app:\n    volumes:\n      - /host/data:/workspace\n",
        "services:\n  app:\n    volumes:\n      - ./local:/workspace\n",
        "services:\n  app:\n    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n",
    ],
)
def test_harbor_loader_rejects_compose_host_binds_and_docker_sock(tmp_path: Path, compose_text: str) -> None:
    task_dir = _create_valid_harbor_task(tmp_path)
    (task_dir / "environment" / "docker-compose.yaml").write_text(compose_text, encoding="utf-8")

    violations = validate_harbor_task_static(task_dir)
    assert any("check-compose-host-binds" in v for v in violations)
    with pytest.raises(HarborTaskValidationError, match="check-compose-host-binds"):
        HarborTaskLoader().load(task_dir)


def test_harbor_loader_accepts_offline_task_and_forces_separate_no_network(tmp_path: Path) -> None:
    task_dir = _create_valid_harbor_task(tmp_path)
    pkg = HarborTaskLoader().load(task_dir)

    assert pkg.task_id == "sample-harbor-task"
    assert pkg.isolation_mode == "separate"
    assert pkg.network_mode == "no-network"
    assert "environment/Dockerfile" in pkg.candidate_bundle.files
    assert "environment/docker-compose.yaml" not in pkg.candidate_bundle.files
    assert all(not p.startswith(("verifier/", "tests/", "solution/")) for p in pkg.candidate_bundle.files)
    assert "verifier/test.sh" in pkg.verifier_bundle.verifier_files
    assert "tests/test_outputs.py" in pkg.verifier_bundle.verifier_files
    assert pkg.solution_script is not None
    assert pkg.verifier_bundle.grading_command == ("/bin/sh", "verifier/test.sh")

    bash_dir = tmp_path / "bash-shebang-task"
    (bash_dir / "tests").mkdir(parents=True)
    (bash_dir / "task.toml").write_text('version = "1.0"\n', encoding="utf-8")
    (bash_dir / "tests" / "test.sh").write_text("#!/bin/bash\nset -euo pipefail\nexit 0\n", encoding="utf-8")
    bash_pkg = HarborTaskLoader().load(bash_dir)
    assert bash_pkg.verifier_bundle.grading_command == ("/bin/bash", "tests/test.sh")


class _OracleSandboxInstance:
    def __init__(self, spec: SandboxSpec) -> None:
        self.spec = spec
        self.workspace: dict[str, bytes] = {}
        self.tmp: dict[str, bytes] = {}


class _FakeOracleBackend:
    def __init__(self, on_exec: Callable[[_OracleSandboxInstance, Sequence[str], str], ExecResult]) -> None:
        self._on_exec = on_exec
        self._seq = 0
        self.instances: dict[str, _OracleSandboxInstance] = {}
        self.created_specs: list[SandboxSpec] = []

    async def preflight(self, required_level: IsolationLevel) -> None:
        return None

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            backend_type="fake",
            isolation_level="runc",
            supports_offline_nic_removal=True,
            supports_cgroup_v2_memory_current=True,
            supports_snapshot_resume=False,
        )

    async def create(self, spec: SandboxSpec) -> str:
        self._seq += 1
        handle_id = f"oracle-sbx-{self._seq}"
        self.instances[handle_id] = _OracleSandboxInstance(spec)
        self.created_specs.append(spec)
        return handle_id

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        self.instances[handle_id].workspace.update(extract_tar_bytes_map(tar_stream))

    async def exec(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        return self._on_exec(self.instances[handle_id], argv, command_id)

    async def copy_out(self, handle_id: str, paths: Sequence[str]) -> tuple[bytes, dict]:
        inst = self.instances[handle_id]
        selected: dict[str, bytes] = {}
        for req in paths:
            clean = req.lstrip("./")
            if clean in (".", ""):
                selected.update(inst.workspace)
                continue
            for path, data in inst.workspace.items():
                if path == clean or path.startswith(f"{clean}/"):
                    selected[path] = data
        return build_tar_bytes(selected), {}

    async def destroy(self, handle_id: str) -> bool:
        self.instances.pop(handle_id, None)
        return True


def test_harbor_oracle_calibration_grades_1_0_even_with_poisoned_stage_a_tmp(tmp_path: Path) -> None:
    task_dir = _create_valid_harbor_task(tmp_path)
    pkg = HarborTaskLoader().load(task_dir)

    def on_exec(inst: _OracleSandboxInstance, argv: Sequence[str], command_id: str) -> ExecResult:
        if inst.spec.role == "oracle":
            assert "_oracle/solve.sh" in inst.workspace
            # Simulate Stage A solving the task AND poisoning /tmp/poisoned.txt.
            inst.tmp["/tmp/poisoned.txt"] = b"leaked-oracle-hint"
            inst.workspace["answer.txt"] = b"42\n"
        else:
            # Stage B runs in a separate sandbox: poisoned /tmp must NOT exist here.
            if "/tmp/poisoned.txt" in inst.tmp:
                inst.workspace["logs/verifier/reward.txt"] = b"0.0\n"
            elif inst.workspace.get("answer.txt", b"").strip() == b"42":
                inst.workspace["logs/verifier/reward.txt"] = b"1.0\n"
            else:
                inst.workspace["logs/verifier/reward.txt"] = b"0.0\n"
        return ExecResult(
            command_id=command_id,
            exit_code=0,
            stdout="",
            stderr="",
            duration_ms=2,
            peak_memory_bytes=1024,
            timed_out=False,
        )

    backend = _FakeOracleBackend(on_exec)
    outcome, manifest = asyncio.run(
        HarborTaskLoader().run_oracle_calibration(
            pkg,
            backend,
            artifacts_dir=tmp_path / "oracle-artifacts",
        )
    )

    assert outcome.verdict_state == VerdictState.GRADED
    assert outcome.score == 1.0
    assert any(entry.path == "answer.txt" for entry in manifest.collected)
    assert len(backend.created_specs) == 2
    assert backend.created_specs[0].role == "oracle"
    assert backend.created_specs[1].role == "verifier"
    assert backend.created_specs[1].network_mode == "no-network"
