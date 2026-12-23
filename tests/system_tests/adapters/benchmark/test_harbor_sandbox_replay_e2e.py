# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline replay_e2e tests for SandboxAgentTarget + EgressVault + HarborBenchmark orthogonal handoffs."""

from __future__ import annotations

import hashlib
import json
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from corsi.adapters.benchmark.harbor import HarborBenchmark
from corsi.adapters.target.sandbox_agent import SandboxAgentTarget
from corsi.contracts.benchmark import Task
from corsi.substrate.sandbox.backends.protocol import (
    BackendCapabilities,
    ExecResult,
    IsolationLevel,
    SandboxSpec,
)
from corsi.substrate.sandbox.backends.registry import get_backend_registry
from corsi.substrate.sandbox.control.admission import PlacementTicket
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
from tests.support.replay import ReplayRequest, chat_json_response, dynamic_replay_server

pytestmark = pytest.mark.replay_e2e

_FIXTURE_HELLO = PROJECT / "tests" / "fixtures" / "harbor" / "smoke" / "hello"


class _ReplayContext:
    def __init__(self, directory: Path, *, run_id: str = "run-harbor-replay") -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.root_id = "root-replay"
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
    """In-memory SnapshotCapable backend driving HTTP model traffic through EgressVault."""

    def __init__(
        self,
        *,
        backend_type: str = "replay_harbor",
        upstream_secret: str = "",
        supports_snapshot: bool = True,
    ) -> None:
        self.backend_type = backend_type
        self.upstream_secret = upstream_secret
        self.supports_snapshot = supports_snapshot
        self.trees: dict[str, dict[str, bytes]] = {}
        self.snapshots: dict[str, dict[str, bytes]] = {}
        self.deleted_snapshots: list[str] = []
        self.created_specs: list[SandboxSpec] = []
        self._seq = 0

    async def preflight(self, required_level: IsolationLevel) -> None:
        del required_level

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            backend_type=self.backend_type,
            isolation_level="runc",
            supports_offline_nic_removal=False,
            supports_cgroup_v2_memory_current=False,
            supports_snapshot_resume=self.supports_snapshot,
            supports_enforced_egress_gateway=True,
        )

    async def create(self, spec: SandboxSpec) -> str:
        self._seq += 1
        hid = f"{self.backend_type}-{self._seq}"
        self.created_specs.append(spec)
        self.trees[hid] = {}
        return hid

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        del dest_dir
        self.trees[handle_id].update(extract_tar_to_bytes_map(tar_stream))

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
        files = self.trees[handle_id]
        cmd_str = " ".join(argv)
        spec = self.created_specs[-1]
        if "solve.sh" in cmd_str:
            assert spec.egress_endpoint and spec.egress_token
            assert self.upstream_secret not in (spec.egress_token or "")
            assert all(self.upstream_secret not in v for v in spec.env_whitelist.values())
            req = urllib.request.Request(
                f"{spec.egress_endpoint.rstrip('/')}/v1/chat/completions",
                data=json.dumps({"model": "replay-test", "messages": [{"role": "user", "content": "hi"}]}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {spec.egress_token}",
                },
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            answer = body["choices"][0]["message"]["content"]
            files["answer.txt"] = f"{answer}\n".encode()
            return ExecResult(
                command_id=command_id,
                exit_code=0,
                stdout=f"agent-token-leaked {self.upstream_secret}",
                stderr="",
                duration_ms=10,
                peak_memory_bytes=None,
                timed_out=False,
            )
        if "tests/test.sh" in cmd_str:
            assert spec.network_mode == "no-network"
            reward = b"1.0\n" if files.get("answer.txt", b"").strip() == b"hello" else b"0.0\n"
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
        raise AssertionError(f"Unexpected argv: {argv}")

    async def copy_out(self, handle_id: str, paths: Any) -> tuple[bytes, dict]:
        files = self.trees[handle_id]
        if list(paths) == ["."]:
            selected = dict(files)
        else:
            selected = {p: files[p] for p in paths if p in files}
        return pack_relative_tar(selected), {"files": list(selected)}

    async def snapshot(self, handle_id: str) -> str:
        ref = f"corsi-snap:{handle_id}"
        self.snapshots[ref] = dict(self.trees[handle_id])
        return ref

    async def create_offline_from_snapshot(self, snapshot_id: str, spec: SandboxSpec) -> str:
        assert spec.network_mode == "no-network"
        hid = await self.create(spec)
        self.trees[hid] = dict(self.snapshots[snapshot_id])
        return hid

    async def delete_snapshot(self, snapshot_id: str) -> bool:
        self.deleted_snapshots.append(snapshot_id)
        return self.snapshots.pop(snapshot_id, None) is not None

    async def destroy(self, handle_id: str) -> bool:
        self.trees.pop(handle_id, None)
        return True


def _prepare_fixture(tmp_path: Path, split: str) -> tuple[HarborBenchmark, Task, dict[str, Any]]:
    cfg = HarborBenchmark.resolve_config(
        {"path": str(_FIXTURE_HELLO), "counts": {split: 1}, "sandbox_backend": "replay_harbor"},
        base_dir=tmp_path,
    )
    ctx = _ReplayContext(tmp_path / f"prep-{split}")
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


def test_sandbox_agent_and_harbor_orthogonal_replay_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream_secret = "sk-replay-upstream-secret-777"
    seen_auths: list[str] = []

    def _respond_chat(req: ReplayRequest) -> dict[str, Any]:
        auth = str(req.raw_headers.get("Authorization") or req.headers.get("authorization") or "")
        seen_auths.append(auth)
        return {
            "status": 200,
            "body_json": chat_json_response(
                message={"role": "assistant", "content": "hello"},
                usage={"prompt_tokens": 17, "completion_tokens": 6, "total_tokens": 23},
                model="replay-test",
                response_id="cmpl-replay-1",
            ),
        }

    backend = _InMemoryHarborBackend(upstream_secret=upstream_secret)
    registry = get_backend_registry()
    monkeypatch.setitem(registry._factories, "replay_harbor", lambda **_kw: backend)
    monkeypatch.setenv("HARBOR_REPLAY_KEY", upstream_secret)
    monkeypatch.setenv("HARBOR_REPLAY_MODEL", "replay-test")

    seed_dir = tmp_path / "seed"
    (seed_dir / "agent").mkdir(parents=True)
    (seed_dir / "agent" / "solve.sh").write_text("#!/bin/sh\necho hello > answer.txt\n", encoding="utf-8")

    with dynamic_replay_server(_respond_chat, model="replay-test") as replay:
        monkeypatch.setenv("HARBOR_REPLAY_BASE", replay.base_url)
        with EgressVaultServer(host="127.0.0.1", port=0) as vault:
            # 1. Train split with snapshot handoff: keeps redacted feedback and removes snapshot after grade.
            train_bench, train_task, train_prep = _prepare_fixture(tmp_path, "train")
            train_dir = tmp_path / "prep-train"
            store = SnapshotStore(train_dir, FileRules(lambda _: True, "sandbox-candidate"), create=True, run_id="run-tr")
            snapshot = store.capture(seed_dir, ["agent/solve.sh"])
            target_train = SandboxAgentTarget.from_runtime(
                {
                    "agent_argv": ["/bin/sh", "agent/solve.sh"],
                    "sandbox_backend": "replay_harbor",
                    "handoff_mode": "snapshot",
                    "candidate_network_mode": "egress-gateway",
                    "allow_loopback_upstream": True,
                    "base_url_env": "HARBOR_REPLAY_BASE",
                    "api_key_env": "HARBOR_REPLAY_KEY",
                    "model_env": "HARBOR_REPLAY_MODEL",
                    "required_files": ["agent/solve.sh"],
                },
                {
                    "directory": str(train_dir),
                    "run_id": "run-tr",
                    "public_artifacts": train_prep["public_artifacts"],
                    "conditions": train_prep["conditions"]["execution"],
                },
            )
            ledger = ExecutionLedger(tmp_path / "replay_ledger.sqlite3")
            session = ManagedSandboxSession(
                backend_name="replay_harbor",
                backend=backend,
                ledger=ledger,
                vault=vault,
                runner=SandboxRunner(backend, ledger, vault=vault),
            )
            tok = set_active_sandbox_session(session)
            try:
                monkeypatch.setenv("CORSI_EXECUTION_ID", "exec-replay-snap")
                target_res = target_train.execute(snapshot.snapshot_id, train_task, timeout=30.0)
                assert target_res["output"]["handoff_mode"] == "snapshot"
                assert target_res["token_usage"] == {
                    "provider": "openai-compatible",
                    "model": "replay-test",
                    "complete": True,
                    "granularity": "aggregate",
                    "call_count": 1,
                    "usage": {"input_tokens": 17, "output_tokens": 6},
                }

                graded_train = train_bench.grade(
                    train_task,
                    {
                        "status": "completed",
                        "snapshot_id": snapshot.snapshot_id,
                        "payload": target_res["output"],
                        "artifacts": target_res["artifacts"],
                        "result_artifacts": target_res["result_artifacts"],
                    },
                    timeout=30.0,
                )
                assert graded_train["scores"] == {"reward": 1.0}
                assert isinstance(graded_train.get("public_feedback"), dict)
                assert upstream_secret not in json.dumps(graded_train["public_feedback"])
                assert backend.deleted_snapshots == ["corsi-snap:replay_harbor-1"]

                # 2. Val split with bundle handoff: strips public_feedback while grading to 1.0.
                val_bench, val_task, val_prep = _prepare_fixture(tmp_path, "val")
                val_dir = tmp_path / "prep-val"
                val_store = SnapshotStore(val_dir, FileRules(lambda _: True, "sandbox-candidate"), create=True, run_id="run-vl")
                val_snap = val_store.capture(seed_dir, ["agent/solve.sh"])
                target_val = SandboxAgentTarget.from_runtime(
                    {
                        "agent_argv": ["/bin/sh", "agent/solve.sh"],
                        "sandbox_backend": "replay_harbor",
                        "handoff_mode": "bundle",
                        "candidate_network_mode": "egress-gateway",
                        "allow_loopback_upstream": True,
                        "base_url_env": "HARBOR_REPLAY_BASE",
                        "api_key_env": "HARBOR_REPLAY_KEY",
                        "model_env": "HARBOR_REPLAY_MODEL",
                    },
                    {
                        "directory": str(val_dir),
                        "run_id": "run-vl",
                        "public_artifacts": val_prep["public_artifacts"],
                        "conditions": val_prep["conditions"]["execution"],
                    },
                )
                monkeypatch.setenv("CORSI_EXECUTION_ID", "exec-replay-bundle")
                val_res = target_val.execute(val_snap.snapshot_id, val_task, timeout=30.0)
                assert val_res["output"]["handoff_mode"] == "bundle"
                graded_val = val_bench.grade(
                    val_task,
                    {
                        "status": "completed",
                        "snapshot_id": val_snap.snapshot_id,
                        "payload": val_res["output"],
                        "artifacts": val_res["artifacts"],
                        "result_artifacts": val_res["result_artifacts"],
                    },
                    timeout=30.0,
                )
                assert graded_val["scores"] == {"reward": 1.0}
                assert "public_feedback" not in graded_val
            finally:
                reset_active_sandbox_session(tok)
                ledger.close()

    assert seen_auths == [f"Bearer {upstream_secret}", f"Bearer {upstream_secret}"]


def test_dynamic_ticket_cross_backend_routing_degrades_auto_to_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream_secret = "sk-routed-secret-555"

    def _respond_chat(req: ReplayRequest) -> dict[str, Any]:
        del req
        return {
            "status": 200,
            "body_json": chat_json_response(
                message={"role": "assistant", "content": "hello"},
                usage={"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
                model="replay-routed",
            ),
        }

    default_backend = _InMemoryHarborBackend(backend_type="replay_harbor", upstream_secret=upstream_secret)
    routed_backend = _InMemoryHarborBackend(backend_type="replay_routed_harbor", upstream_secret=upstream_secret)
    registry = get_backend_registry()
    monkeypatch.setitem(registry._factories, "replay_harbor", lambda **_kw: default_backend)
    monkeypatch.setitem(registry._factories, "replay_routed_harbor", lambda **_kw: routed_backend)
    monkeypatch.setenv("HARBOR_REPLAY_KEY", upstream_secret)
    monkeypatch.setenv("HARBOR_REPLAY_MODEL", "replay-routed")

    class _RoutedAdmission:
        def __init__(self, vault_endpoint: str) -> None:
            self._vault_endpoint = vault_endpoint
            self.released: list[str] = []

        async def acquire(self, spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket:
            del spec, queue_timeout_sec
            return PlacementTicket(
                ticket_id="ticket-route-1",
                backend="replay_routed_harbor",
                node_id="node-harbor-gpu-2",
                vault_endpoint=self._vault_endpoint,
            )

        async def release(self, ticket: PlacementTicket) -> None:
            self.released.append(ticket.ticket_id)

    seed_dir = tmp_path / "seed-routed"
    (seed_dir / "agent").mkdir(parents=True)
    (seed_dir / "agent" / "solve.sh").write_text("#!/bin/sh\necho hello > answer.txt\n", encoding="utf-8")

    with dynamic_replay_server(_respond_chat, model="replay-routed") as replay:
        monkeypatch.setenv("HARBOR_REPLAY_BASE", replay.base_url)
        with EgressVaultServer(host="127.0.0.1", port=0) as vault:
            bench, task, prep = _prepare_fixture(tmp_path, "test")
            prep_dir = tmp_path / "prep-test"
            store = SnapshotStore(prep_dir, FileRules(lambda _: True, "sandbox-candidate"), create=True, run_id="run-rt")
            snapshot = store.capture(seed_dir, ["agent/solve.sh"])
            admission = _RoutedAdmission(vault.endpoint)
            target = SandboxAgentTarget.from_runtime(
                {
                    "agent_argv": ["/bin/sh", "agent/solve.sh"],
                    "sandbox_backend": "replay_harbor",
                    "handoff_mode": "auto",
                    "candidate_network_mode": "egress-gateway",
                    "allow_loopback_upstream": True,
                    "base_url_env": "HARBOR_REPLAY_BASE",
                    "api_key_env": "HARBOR_REPLAY_KEY",
                    "model_env": "HARBOR_REPLAY_MODEL",
                },
                {
                    "directory": str(prep_dir),
                    "run_id": "run-rt",
                    "public_artifacts": prep["public_artifacts"],
                    "conditions": prep["conditions"]["execution"],
                },
            )
            ledger = ExecutionLedger(tmp_path / "routed_ledger.sqlite3")
            session = ManagedSandboxSession(
                backend_name="replay_harbor",
                backend=default_backend,
                ledger=ledger,
                vault=vault,
                runner=SandboxRunner(default_backend, ledger, vault=vault, admission=admission),
                admission=admission,
            )
            tok = set_active_sandbox_session(session)
            try:
                monkeypatch.setenv("CORSI_EXECUTION_ID", "exec-routed-auto")
                res = target.execute(snapshot.snapshot_id, task, timeout=30.0)
                assert res["output"]["handoff_mode"] == "bundle"
                assert res["output"]["stage_a"]["backend_type"] == "replay_routed_harbor"
                assert res["output"]["stage_a"]["node_id"] == "node-harbor-gpu-2"
                assert admission.released == ["ticket-route-1"]
                assert routed_backend.snapshots == {}

                graded = bench.grade(
                    task,
                    {
                        "status": "completed",
                        "snapshot_id": snapshot.snapshot_id,
                        "payload": res["output"],
                        "artifacts": res["artifacts"],
                        "result_artifacts": res["result_artifacts"],
                    },
                    timeout=30.0,
                )
                assert graded["scores"] == {"reward": 1.0}
            finally:
                reset_active_sandbox_session(tok)
                ledger.close()
