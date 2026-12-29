# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for clean HarborBenchmark, HarborTaskRunner, and SandboxAgentTarget contracts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from corsi.adapters.benchmark.harbor import (
    DockerCliImageBuilder,
    HarborBenchmark,
    HarborRewardError,
    HarborRunOptions,
    HarborTaskLoader,
    HarborTaskRunner,
    parse_harbor_reward_bytes,
    select_reward,
)
from corsi.adapters.benchmark.registry import BENCHMARKS
from corsi.adapters.target.sandbox_agent import SandboxAgentTarget
from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.evaluation.outcomes import NoVerdictCategory, VerdictState
from corsi.substrate.sandbox.backends.protocol import (
    BackendCapabilities,
    ExecResult,
    ExecutionState,
    IsolationLevel,
    SandboxSpec,
    SandboxUnavailableError,
)
from corsi.substrate.sandbox.control.ledger import ExecutionLedger
from corsi.substrate.sandbox.control.runner import SandboxRunner
from corsi.substrate.sandbox.control.session import (
    ManagedSandboxSession,
    reset_active_sandbox_session,
    set_active_sandbox_session,
)
from corsi.substrate.sandbox.egress.vault import EgressVaultServer
from corsi.substrate.sandbox.payload import extract_tar_to_bytes_map, pack_relative_tar
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit

_FIXTURE_HELLO = PROJECT / "tests" / "fixtures" / "harbor" / "smoke" / "hello"


class _FakeContext:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.run_id = "run-harbor-test"
        self.root_id = "root-1"
        self.config: dict[str, Any] = {}
        self.dispatch = None

    def write_bytes(self, rel_path: str, data: bytes) -> dict[str, str]:
        stored_path = f"preparation/{rel_path}" if rel_path.startswith(("public/", "private/")) else rel_path
        dest = self.directory / stored_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return {"path": stored_path, "sha256": hashlib.sha256(data).hexdigest()}

    def write_artifact(self, rel_path: str, data: bytes) -> dict[str, str]:
        return self.write_bytes(rel_path, data)

    def read_artifact(self, ref: dict[str, str]) -> bytes:
        return (self.directory / ref["path"]).read_bytes()

    def read_execution_artifact(self, result: dict[str, Any], name: str) -> bytes:
        ref = (result.get("result_artifacts") or {}).get(name)
        assert isinstance(ref, dict) and ref in (result.get("artifacts") or [])
        data = (self.directory / ref["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == ref["sha256"]
        return data


class _InMemoryHarborBackend:
    """Parameterized 7-method in-memory backend; subclass adds SnapshotCapable."""

    supports_snapshot_cap = False

    def __init__(
        self,
        *,
        backend_type: str = "harbor_mock",
        stage_b_timed_out: bool = False,
        leaked_secret: str = "",
        mirror_root_layout: bool = False,
        preflight_error: Exception | None = None,
        reward_value: bytes = b"1.0\n",
    ) -> None:
        self._backend_type = backend_type
        self.stage_b_timed_out = stage_b_timed_out
        self.leaked_secret = leaked_secret
        self.mirror_root_layout = mirror_root_layout
        self.preflight_error = preflight_error
        self.reward_value = reward_value
        self.events: list[tuple[str, str]] = []
        self.created_specs: list[SandboxSpec] = []
        self.copy_in_dests: list[tuple[str, list[str]]] = []
        self.destroyed: list[str] = []
        self._trees: dict[str, dict[str, bytes]] = {}
        self._root_trees: dict[str, dict[str, bytes]] = {}
        self._outside_state: dict[str, dict[str, bytes]] = {}
        self._seq = 0

    async def preflight(self, required_level: IsolationLevel) -> None:
        del required_level
        if self.preflight_error is not None:
            raise self.preflight_error

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            backend_type=self._backend_type,
            isolation_level="runc",
            supports_offline_nic_removal=not self.supports_snapshot_cap,
            supports_cgroup_v2_memory_current=False,
            supports_snapshot_resume=self.supports_snapshot_cap,
            supports_enforced_egress_gateway=True,
        )

    async def create(self, spec: SandboxSpec) -> str:
        self._seq += 1
        hid = f"{self._backend_type}-{self._seq}"
        self.events.append(("create", hid))
        self.created_specs.append(spec)
        self._trees[hid] = {}
        self._root_trees[hid] = {}
        self._outside_state[hid] = {}
        return hid

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        extracted = extract_tar_to_bytes_map(tar_stream)
        target = self._root_trees[handle_id] if (self.mirror_root_layout and dest_dir == "/") else self._trees[handle_id]
        for name, data in extracted.items():
            key = f"/{name}" if (self.mirror_root_layout and dest_dir == "/") else name
            target[key] = data
        self.copy_in_dests.append((dest_dir, sorted(extracted)))

    async def exec(
        self,
        handle_id: str,
        argv: Any,
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        del timeout_sec, no_change_timeout_sec
        files = self._trees[handle_id]
        root_files = self._root_trees[handle_id]
        cmd_str = " ".join(argv)
        if "_oracle/solve.sh" in cmd_str or "solve" in cmd_str or "true" == cmd_str:
            self._outside_state[handle_id]["/opt/agent_pkg"] = b"installed"
            files["answer.txt"] = b"hello\n"
            return ExecResult(
                command_id=command_id,
                exit_code=0,
                stdout=f"solved {self.leaked_secret}".strip(),
                stderr="",
                duration_ms=10,
                peak_memory_bytes=None,
                timed_out=False,
            )
        if "tests/test.sh" in cmd_str:
            if self.stage_b_timed_out:
                return ExecResult(
                    command_id=command_id,
                    exit_code=124,
                    stdout="",
                    stderr="timeout",
                    duration_ms=10,
                    peak_memory_bytes=None,
                    timed_out=True,
                )
            if self.mirror_root_layout:
                assert "/tests/test.sh" in root_files
                assert "/tests/test_outputs.py" in root_files
                root_files["/logs/verifier/reward.txt"] = self.reward_value
            else:
                reward = self.reward_value if files.get("answer.txt", b"").strip() == b"hello" else b"0.0\n"
                files["logs/verifier/reward.txt"] = reward
            return ExecResult(
                command_id=command_id,
                exit_code=0,
                stdout="verified",
                stderr="",
                duration_ms=8,
                peak_memory_bytes=None,
                timed_out=False,
            )
        raise AssertionError(f"Unexpected command: {argv}")

    async def copy_out(self, handle_id: str, paths: Any) -> tuple[bytes, dict]:
        files = self._trees[handle_id]
        root_files = self._root_trees[handle_id]
        if self.mirror_root_layout and list(paths) == ["/logs/verifier/reward.txt"]:
            return pack_relative_tar({"logs/verifier/reward.txt": root_files["/logs/verifier/reward.txt"]}), {
                "files": ["logs/verifier/reward.txt"]
            }
        if self.mirror_root_layout and list(paths) == ["logs/verifier/reward.txt"]:
            return b"", {"files": []}
        selected = dict(files) if list(paths) == ["."] else {p: files[p] for p in paths if p in files}
        return pack_relative_tar(selected), {"files": list(selected)}

    async def destroy(self, handle_id: str) -> bool:
        self.events.append(("destroy", handle_id))
        self.destroyed.append(handle_id)
        self._trees.pop(handle_id, None)
        self._root_trees.pop(handle_id, None)
        self._outside_state.pop(handle_id, None)
        return True


class _SnapshotHarborBackend(_InMemoryHarborBackend):
    """SnapshotCapable sibling sharing _InMemoryHarborBackend's tar/exec machinery."""

    supports_snapshot_cap = True

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._snapshots: dict[str, tuple[dict[str, bytes], dict[str, bytes], dict[str, bytes]]] = {}
        self.deleted_snapshots: list[str] = []

    async def snapshot(self, handle_id: str) -> str:
        ref = f"corsi-snap:{handle_id}"
        self.events.append(("snapshot", ref))
        self._snapshots[ref] = (
            dict(self._trees[handle_id]),
            dict(self._root_trees[handle_id]),
            dict(self._outside_state[handle_id]),
        )
        return ref

    async def create_offline_from_snapshot(self, snapshot_id: str, spec: SandboxSpec) -> str:
        assert spec.network_mode == "no-network"
        self.events.append(("create_offline_from_snapshot", snapshot_id))
        hid = await self.create(spec)
        t, r, o = self._snapshots[snapshot_id]
        self._trees[hid] = dict(t)
        self._root_trees[hid] = dict(r)
        self._outside_state[hid] = dict(o)
        return hid

    async def delete_snapshot(self, snapshot_id: str) -> bool:
        self.events.append(("delete_snapshot", snapshot_id))
        self.deleted_snapshots.append(snapshot_id)
        return self._snapshots.pop(snapshot_id, None) is not None


def _write_task_dir(
    task_dir: Path,
    *,
    toml_body: str = "[task]\nname = 'hello'\n",
    dockerfile: str | None = None,
    test_sh: str = "#!/bin/sh\necho 1.0 > /workspace/logs/verifier/reward.txt\n",
) -> Path:
    (task_dir / "tests").mkdir(parents=True, exist_ok=True)
    (task_dir / "task.toml").write_text(toml_body, encoding="utf-8")
    (task_dir / "instruction.md").write_text("Solve task.\n", encoding="utf-8")
    (task_dir / "tests" / "test.sh").write_text(test_sh, encoding="utf-8")
    if dockerfile is not None:
        (task_dir / "environment").mkdir(parents=True, exist_ok=True)
        (task_dir / "environment" / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    return task_dir


def _build_prepared_task(
    tmp_path: Path,
    task_path: Path,
    *,
    split: str = "train",
    backend_name: str = "docker",
) -> tuple[HarborBenchmark, Task, dict[str, Any]]:
    cfg = HarborBenchmark.resolve_config(
        {"path": str(task_path), "counts": {split: 1}, "sandbox_backend": backend_name},
        base_dir=tmp_path,
    )
    ctx = _FakeContext(tmp_path / f"prep-{split}")
    prepared = HarborBenchmark.prepare(cfg, ctx)
    bench = HarborBenchmark.create(prepared, ctx)
    t_rec = prepared["tasks"][0]
    task = Task(
        task_id=t_rec["task_id"],
        content_id=t_rec["content_id"],
        split=split,
        public_input=t_rec["public_input"],
        execution_input=t_rec["execution_input"],
    )
    return bench, task, prepared


def test_harbor_registered_prepare_and_safety_guards(tmp_path: Path) -> None:
    assert "harbor" in BENCHMARKS
    reg = BENCHMARKS["harbor"]
    assert reg.module == "corsi.adapters.benchmark.harbor.benchmark"
    assert reg.name == "HarborBenchmark"

    bench, task, prepared = _build_prepared_task(tmp_path, _FIXTURE_HELLO, split="test")
    assert prepared["conditions"]["execution"] == {
        "workspace": {"kind": "sandbox_image"},
        "result": {"kind": "sandbox_artifacts"},
    }
    assert prepared["conditions"]["grading"]["settings"]["images"]["hello"] == "debian:bookworm-slim"

    pkg = bench.load_task_package(task, tmp_path / "load")
    stage_a, stage_b = HarborTaskLoader.build_stage_specs(
        pkg,
        run_id="r1",
        execution_id="e1",
        candidate_network_mode="egress-gateway",
        egress_endpoint="http://127.0.0.1:18080",
        egress_token="tok-1",
    )
    assert stage_a.network_mode == "egress-gateway"
    assert stage_b.network_mode == "no-network"
    assert stage_b.egress_endpoint is None

    # Unsafe tasks & tasks without frozen image both fail closed at prepare().
    bad_task = _write_task_dir(
        tmp_path / "bad-task",
        toml_body='[verifier]\nallow_internet = true\n',
        test_sh="#!/bin/sh\npip install pytest\n",
    )
    with pytest.raises(ValueError, match="Harbor static validation failed"):
        HarborBenchmark.prepare(
            HarborBenchmark.resolve_config({"path": str(bad_task)}, base_dir=tmp_path),
            _FakeContext(tmp_path / "prep-bad"),
        )

    no_img_task = _write_task_dir(tmp_path / "no-img", toml_body='version = "1.0"\n')
    with pytest.raises(ValueError, match="no frozen environment image"):
        HarborBenchmark.prepare(
            HarborBenchmark.resolve_config({"path": str(no_img_task)}, base_dir=tmp_path),
            _FakeContext(tmp_path / "prep-no-img"),
        )


def test_harbor_reward_parsing_and_selection() -> None:
    score_txt, rewards_txt = parse_harbor_reward_bytes(b"0.75\n")
    assert score_txt == 0.75
    assert rewards_txt == {"reward": 0.75}

    multi_json = b'{"pass_rate": 0.8, "tests_passed": 4}'
    with pytest.raises(HarborRewardError) as missing_key_exc:
        parse_harbor_reward_bytes(multi_json, filename="reward.json")
    assert missing_key_exc.value.kind == "reward_key_required"

    score_json, rewards_json = parse_harbor_reward_bytes(multi_json, reward_key="pass_rate", filename="reward.json")
    assert score_json == 0.8
    assert rewards_json == {"pass_rate": 0.8, "tests_passed": 4.0}


@pytest.mark.parametrize(
    "invalid",
    [{}, {"reward": True}, {"reward": float("nan")}, {"reward": float("inf")}],
)
def test_select_reward_rejects_missing_or_invalid_values(invalid) -> None:
    with pytest.raises(HarborRewardError) as invalid_exc:
        select_reward(invalid)
    assert invalid_exc.value.kind in ("missing_reward", "invalid_reward")


def test_harbor_docker_cli_image_builder_and_prepare(tmp_path: Path) -> None:
    task_dir = _write_task_dir(tmp_path / "docker-task", dockerfile="FROM debian:bookworm-slim\nRUN echo ok\n")
    calls: list[list[str]] = []

    def _fake_runner(argv: Any, cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        assert cwd.name == "environment"
        return subprocess.CompletedProcess(list(argv), 0, stdout="sha256:frozen-img-123\n", stderr="")

    builder = DockerCliImageBuilder(docker_bin="docker", command_runner=_fake_runner)
    assert builder.resolve_image(task_dir, "alpine:3.20", task_id="docker-task") == "alpine:3.20"
    assert calls == []

    cfg = HarborBenchmark.resolve_config(
        {"path": str(task_dir), "build_images": True, "verification_mode": "snapshot"},
        base_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="verification_mode"):
        HarborBenchmark.resolve_config({"path": str(task_dir), "verification_mode": "in_place"}, base_dir=tmp_path)

    prepared = HarborBenchmark.prepare(cfg, _FakeContext(tmp_path / "prep"), image_resolver=builder)
    assert prepared["conditions"]["grading"]["settings"]["images"]["docker-task"] == "sha256:frozen-img-123"
    assert len(calls) == 1
    assert calls[0][:3] == ["docker", "build", "-q"]


def test_harbor_snapshot_offline_and_vault_ledger_invariants(tmp_path: Path) -> None:
    bench, task, _ = _build_prepared_task(tmp_path, _FIXTURE_HELLO, split="train")
    secret_val = "sk-secret-harbor-999"
    backend = _SnapshotHarborBackend(leaked_secret=secret_val)
    ledger = ExecutionLedger(tmp_path / "ledger.db")
    try:
        with EgressVaultServer(host="127.0.0.1", port=0) as vault:
            report = asyncio.run(
                bench.evaluate_task_report(
                    task,
                    backend,
                    HarborRunOptions(
                        run_id="run-snap",
                        execution_id="exec-snap",
                        snapshot_id="snap-test",
                        artifacts_dir=tmp_path / "artifacts",
                        agent_argv=("solve",),
                        agent_files={"config/agent.json": b'{"mode":"fast"}'},
                        candidate_network_mode="egress-gateway",
                        upstream_api_key=secret_val,
                    ),
                    vault=vault,
                    ledger=ledger,
                )
            )
    finally:
        ledger_rec = ledger.get("run-snap", "exec-snap")
        ledger.close()

    assert report.verification_strategy == "snapshot_offline"
    assert report.outcome.verdict_state == VerdictState.GRADED
    assert report.outcome.score == 1.0
    assert backend.created_specs[0].egress_endpoint is not None
    assert backend.created_specs[1].network_mode == "no-network"
    # Stage A handle destroyed strictly before offline Stage B restore; snapshot deleted after grading.
    event_names = [name for name, _ in backend.events]
    assert event_names.index("destroy") < event_names.index("create_offline_from_snapshot")
    assert backend.deleted_snapshots == ["corsi-snap:harbor_mock-1"]
    assert ledger_rec is not None and ledger_rec.state == ExecutionState.CLEANUP_CONFIRMED
    assert report.public_feedback is not None
    assert secret_val not in json.dumps(report.public_feedback)


def test_harbor_two_stage_and_verification_mode_guards(tmp_path: Path) -> None:
    bench, task_val, _ = _build_prepared_task(tmp_path, _FIXTURE_HELLO, split="val")
    minimal_backend = _InMemoryHarborBackend(backend_type="minimal_7_method")
    artifacts_dir = tmp_path / "artifacts-2stage"

    outcome, manifest = asyncio.run(
        bench.evaluate_in_sandbox(
            task_val,
            minimal_backend,
            agent_argv=("solve",),
            run_id="run-2stage",
            execution_id="exec-2stage",
            snapshot_id="snap-2stage",
            artifacts_dir=artifacts_dir,
            verification_mode="auto",
        )
    )
    assert outcome.verdict_state == VerdictState.GRADED
    assert outcome.score == 1.0
    assert manifest.task_id == "hello"

    regrade_outcome = asyncio.run(
        bench.regrade_task(task_val, artifacts_dir / "manifest.json", minimal_backend, artifacts_dir=artifacts_dir)
    )
    assert regrade_outcome.verdict_state == VerdictState.GRADED
    assert regrade_outcome.score == 1.0

    oracle_outcome, _ = asyncio.run(bench.calibrate_oracle(task_val, minimal_backend))
    assert oracle_outcome.verdict_state == VerdictState.GRADED

    # Explicit snapshot on non-snapshot backend fails closed; unknown mode raises ValueError.
    pkg = bench.load_task_package(task_val, tmp_path / "pkg")
    runner = HarborTaskRunner(minimal_backend)
    with pytest.raises(SandboxUnavailableError):
        asyncio.run(
            runner.evaluate(
                pkg,
                HarborRunOptions(
                    run_id="run-snap-err",
                    execution_id="exec-snap-err",
                    snapshot_id="snap",
                    artifacts_dir=tmp_path / "art-err",
                    agent_argv=("solve",),
                    verification_mode="snapshot",
                ),
            )
        )
    with pytest.raises(ValueError, match="Unsupported Harbor verification_mode"):
        asyncio.run(
            runner.evaluate(
                pkg,
                HarborRunOptions(
                    run_id="run-bad-mode",
                    execution_id="exec-bad-mode",
                    snapshot_id="snap",
                    artifacts_dir=tmp_path / "art-bad",
                    agent_argv=("solve",),
                    verification_mode="in_place",  # type: ignore[arg-type]
                ),
            )
        )

    # two_stage preflight failure yields NO_VERDICT(PREFLIGHT_UNAVAILABLE) rather than raising.
    unavailable_backend = _InMemoryHarborBackend(preflight_error=SandboxUnavailableError("daemon down"))
    unavailable_report = asyncio.run(
        HarborTaskRunner(unavailable_backend).evaluate(
            pkg,
            HarborRunOptions(
                run_id="run-unavail",
                execution_id="exec-unavail",
                snapshot_id="snap",
                artifacts_dir=tmp_path / "art-unavail",
                agent_argv=("solve",),
                verification_mode="two_stage",
            ),
        )
    )
    assert unavailable_report.outcome.verdict_state == VerdictState.NO_VERDICT
    assert unavailable_report.outcome.agent_execution == "not_started"


def test_harbor_root_tests_layout_and_reward_path_fallback(tmp_path: Path) -> None:
    task_dir = tmp_path / "official-style-task"
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "task.toml").write_text(
        'version = "1.0"\n\n[environment]\ndocker_image = "debian:bookworm-slim"\n\n[verifier]\nreward_path = "logs/verifier/reward.txt"\n',
        encoding="utf-8",
    )
    (task_dir / "instruction.md").write_text("Write answer\n", encoding="utf-8")
    (task_dir / "tests" / "test.sh").write_text("#!/bin/bash\nset -Eeuo pipefail\nexit 0\n", encoding="utf-8")
    (task_dir / "tests" / "test_outputs.py").write_text("assert True\n", encoding="utf-8")

    pkg = HarborTaskLoader.load(task_dir, task_id="bash-task")
    snap_backend = _SnapshotHarborBackend(mirror_root_layout=True)
    report = asyncio.run(
        HarborTaskRunner(snap_backend).evaluate(
            pkg,
            HarborRunOptions(
                run_id="run-compat-snap",
                execution_id="exec-compat-snap",
                snapshot_id="snap-compat-snap",
                artifacts_dir=tmp_path / "artifacts-snap",
                agent_argv=("solve",),
                verification_mode="snapshot",
                upstream_model="DeepSeek-V4.1-Flash-1214",
            ),
        )
    )
    assert report.outcome.verdict_state == VerdictState.GRADED
    assert report.outcome.score == 1.0
    assert snap_backend.created_specs[0].env_whitelist["OPENAI_MODEL"] == "DeepSeek-V4.1-Flash-1214"
    assert ("/", ["tests/test.sh", "tests/test_outputs.py"]) in snap_backend.copy_in_dests
    assert ("/workspace", ["tests/test.sh", "tests/test_outputs.py"]) in snap_backend.copy_in_dests


def test_sandbox_agent_target_config_grade_guards_and_session_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="agent_argv"):
        SandboxAgentTarget.normalize_config({"agent_argv": []}, base_dir=tmp_path)
    with pytest.raises(ValueError, match="handoff_mode"):
        SandboxAgentTarget.normalize_config({"agent_argv": ["sh", "run.sh"], "handoff_mode": "bad"}, base_dir=tmp_path)
    with pytest.raises(ValueError, match="vault_advertised_endpoint"):
        SandboxAgentTarget.normalize_config(
            {"agent_argv": ["sh", "run.sh"], "vault_advertised_endpoint": "ftp://bad"},
            base_dir=tmp_path,
        )

    bench, task, prepared = _build_prepared_task(tmp_path, _FIXTURE_HELLO, split="train")
    run_dir = tmp_path / "prep-train"
    seed_dir = tmp_path / "seed"
    (seed_dir / "agent").mkdir(parents=True)
    (seed_dir / "agent" / "solve.sh").write_text("#!/bin/sh\necho hello > answer.txt\n", encoding="utf-8")
    snapshot = SnapshotStore(run_dir, FileRules(lambda _: True, "sandbox-candidate"), create=True, run_id="r").capture(
        seed_dir, ["agent/solve.sh"]
    )

    # Legacy evaluation_outcome shortcut without sandbox_manifest or score_receipt is rejected.
    with pytest.raises(AdapterError, match="sandbox_manifest or score_receipt"):
        bench.grade(
            task,
            {"status": "completed", "snapshot_id": snapshot.snapshot_id, "payload": {"evaluation_outcome": {}}},
            timeout=10.0,
        )

    # Identity tampering in sandbox_manifest fails closed.
    bad_manifest = json.dumps(
        {
            "schema_version": "1.0",
            "run_id": "r",
            "execution_id": "e",
            "snapshot_id": snapshot.snapshot_id,
            "collected": [],
            "task_id": "wrong-task",
            "handoff_mode": "bundle",
        }
    ).encode("utf-8")
    bad_path = run_dir / "target-outputs" / "tampered.json"
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_bytes(bad_manifest)
    bad_ref = {"path": "target-outputs/tampered.json", "sha256": hashlib.sha256(bad_manifest).hexdigest()}
    with pytest.raises(AdapterError, match="identity mismatch") as err_info:
        bench.grade(
            task,
            {
                "status": "completed",
                "snapshot_id": snapshot.snapshot_id,
                "artifacts": [bad_ref],
                "result_artifacts": {"sandbox_manifest": bad_ref},
            },
            timeout=10.0,
        )
    assert err_info.value.fatal is True

    # Retryable Stage B NO_VERDICT preserves snapshot + session without vault starts local EgressVaultServer.
    backend = _SnapshotHarborBackend(backend_type="docker", stage_b_timed_out=True)
    ledger = ExecutionLedger(tmp_path / "sess.db")
    session = ManagedSandboxSession(
        backend_name="docker",
        backend=backend,
        ledger=ledger,
        vault=None,
        runner=SandboxRunner(backend, ledger),
    )
    target = SandboxAgentTarget.from_runtime(
        {
            "agent_argv": ["true"],
            "sandbox_backend": "docker",
            "handoff_mode": "snapshot",
            "candidate_network_mode": "egress-gateway",
        },
        {
            "directory": str(run_dir),
            "run_id": "r",
            "public_artifacts": prepared["public_artifacts"],
            "conditions": prepared["conditions"]["execution"],
        },
    )
    monkeypatch.setenv("CORSI_EXECUTION_ID", "exec-vault-self-start")
    tok = set_active_sandbox_session(session)
    try:
        target_res = target.execute(snapshot.snapshot_id, task, timeout=20.0)
        assert backend.created_specs[0].egress_endpoint is not None
        with pytest.raises(AdapterError) as no_verdict_err:
            bench.grade(
                task,
                {
                    "status": "completed",
                    "snapshot_id": snapshot.snapshot_id,
                    "payload": target_res["output"],
                    "artifacts": target_res["artifacts"],
                    "result_artifacts": target_res["result_artifacts"],
                },
                timeout=10.0,
            )
        assert no_verdict_err.value.retryable is True
        assert backend.deleted_snapshots == []
    finally:
        reset_active_sandbox_session(tok)
        ledger.close()


def test_harbor_snapshot_handoff_failure_preserves_metering_receipt(tmp_path: Path) -> None:
    class _FailingSnapshotHarborBackend(_SnapshotHarborBackend):
        async def snapshot(self, handle_id: str) -> str:
            del handle_id
            raise TimeoutError("commit timed out")

    bench, task, _ = _build_prepared_task(tmp_path, _FIXTURE_HELLO, split="train")
    backend = _FailingSnapshotHarborBackend()
    ledger = ExecutionLedger(tmp_path / "handoff-ledger.db")
    try:
        with EgressVaultServer(host="127.0.0.1", port=0) as vault:
            report = asyncio.run(
                bench.evaluate_task_report(
                    task,
                    backend,
                    HarborRunOptions(
                        run_id="run-snap-fail",
                        execution_id="exec-snap-fail",
                        snapshot_id="snap-test",
                        artifacts_dir=tmp_path / "artifacts",
                        agent_argv=("solve",),
                        candidate_network_mode="egress-gateway",
                    ),
                    vault=vault,
                    ledger=ledger,
                )
            )
    finally:
        ledger_rec = ledger.get("run-snap-fail", "exec-snap-fail")
        ledger.close()

    assert report.outcome.failure_category == NoVerdictCategory.ARTIFACT_COLLECTION_FAILED
    assert report.metering_receipt is not None
    assert report.metering_receipt.execution_id == "exec-snap-fail"
    assert report.public_feedback is not None
    assert ledger_rec is not None and ledger_rec.state == ExecutionState.CLEANUP_CONFIRMED
