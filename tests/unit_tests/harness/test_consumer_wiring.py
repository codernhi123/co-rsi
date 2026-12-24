# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Integration tests verifying newly wired production consumers across Target, Worker, Plan, Experiment, and Lab."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.target.sandbox_agent import SandboxAgentTarget
from corsi.adapters.worker.agent import ACPWorker, AgentWorker
from corsi.adapters.worker.workspace.staging import ScopeSpec
from corsi.application.experiment import ExperimentError, validate_experiment
from corsi.application.plan import build_plan
from corsi.contracts.environment import EnvironmentHandle, ToolCallEndpoint
from corsi.lab.server import make_server
from corsi.substrate.sandbox.backends.protocol import (
    BackendCapabilities,
    ExecResult,
    SandboxSpec,
)

_WORKTREE_ROOT = str(Path(__file__).resolve().parents[3])

_SIMPLE_ACP_SERVER = """
import asyncio
import sys
from pathlib import Path
from corsi.substrate.acp import ACPServer

class Backend:
    def __init__(self):
        self.cwd = None

    async def new_session(self, cwd, mcp_servers):
        self.cwd = Path(cwd)
        return "sess-wired-1"

    async def prompt(self, session_id, text, emit_update, request_permission):
        if "EDIT_PROMPT" in text and self.cwd is not None:
            target = self.cwd / "prompt.txt"
            target.write_text("edited-by-acp", encoding="utf-8")
        await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ACK:" + text[:20]}})
        return {"stopReason": "end_turn"}

    async def cancel(self, session_id):
        return None

asyncio.run(ACPServer(Backend(), agent_capabilities={"loadSession": False}).serve())
"""


def _acp_argv() -> list[str]:
    return [sys.executable, "-u", "-c", _SIMPLE_ACP_SERVER]


@pytest.mark.unit
def test_acp_worker_wires_transport_history_mcp_and_edit_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", _WORKTREE_ROOT)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "prompt.txt").write_text("initial", encoding="utf-8")
    (checkout / "secret.txt").write_text("hidden", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "run-w"}), encoding="utf-8")
    (run_dir / "archive.jsonl").write_text(
        json.dumps({"event": {"run_id": "run-w", "record_id": "rec-1", "type": "evaluation_done"}}) + "\n",
        encoding="utf-8",
    )

    worker = AgentWorker.for_backend(
        "custom-acp",
        {"api_key": "sk-test", "base_url": "http://127.0.0.1:9", "model_name": "m"},
        transport="acp",
        adapter_command=_acp_argv(),
        home_dir=tmp_path / "home",
        run_dir=run_dir,
        inherit_env=True,
    )
    assert isinstance(worker, ACPWorker)

    async def scenario():
        ask_out = await worker.aask("hello")
        assert ask_out.startswith("ACK:hello")
        changed = await worker.aedit(
            checkout,
            "EDIT_PROMPT",
            ScopeSpec(editable_globs=["prompt.txt"], readonly_globs=[], no_access_globs=["secret.txt"]),
        )
        assert changed == ["prompt.txt"]
        assert (checkout / "prompt.txt").read_text(encoding="utf-8") == "edited-by-acp"
        assert (checkout / "secret.txt").read_text(encoding="utf-8") == "hidden"

    asyncio.run(scenario())


@pytest.mark.unit
def test_sandbox_agent_target_acp_transport_wires_executor_and_benchmark_mcp(tmp_path, monkeypatch):
    from corsi.contracts.models import FileState
    from corsi.substrate.sandbox.backends.posix_light import PosixLightSandboxBase, _PosixLightHandle
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

    class FakeStdioBackend(PosixLightSandboxBase):
        def __init__(self) -> None:
            super().__init__(workspace_root=tmp_path / "sb")
            self.opened_commands: list[tuple[str, ...]] = []

        @staticmethod
        def capabilities() -> BackendCapabilities:
            return BackendCapabilities(
                backend_type="fake_stdio",
                isolation_level="os_light",
                supports_offline_nic_removal=False,
                supports_cgroup_v2_memory_current=False,
                supports_snapshot_resume=False,
                supports_enforced_egress_gateway=False,
                supports_host_bind_mounts=False,
                vault_reachability="loopback",
            )

        @staticmethod
        async def preflight(_level: str) -> None:
            return None

        async def create(self, spec: SandboxSpec) -> str:
            ws = tmp_path / "sb" / spec.execution_id
            ws.mkdir(parents=True, exist_ok=True)
            handle_id = f"h-{spec.execution_id}"
            self._handles[handle_id] = _PosixLightHandle(handle_id=handle_id, workspace_dir=ws, spec=spec)
            return handle_id

        @staticmethod
        async def copy_in(_handle_id: str, _tar_bytes: bytes, _dest_dir: str) -> None:
            return None

        @staticmethod
        async def copy_out(_handle_id: str, _paths):
            import io
            import tarfile

            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w"):
                pass
            return buf.getvalue(), {}

        @staticmethod
        async def exec(_handle_id: str, _argv, *, command_id: str, timeout_sec: float) -> ExecResult:
            raise AssertionError("ACP transport must bypass backend.exec")

        async def open_stdio(self, handle_id: str, argv, *, env=None):
            self.opened_commands.append(tuple(argv))
            merged = dict(env or {})
            merged.setdefault("PYTHONPATH", _WORKTREE_ROOT)
            return await self._open_stdio_wrapped(self._handles[handle_id], argv, env=merged)

        async def destroy(self, handle_id: str) -> bool:
            self._handles.pop(handle_id, None)
            return True

    fake_backend = FakeStdioBackend()
    import corsi.adapters.target.sandbox_agent as target_mod

    monkeypatch.setattr(target_mod, "create_backend", lambda *_a, **_kw: fake_backend)

    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "cand"), create=True)
    snap = store.save(build_snapshot({"prompt.txt": FileState(b"seed", False)}))
    cfg = SandboxAgentTarget.normalize_config(
        {
            "agent_argv": _acp_argv(),
            "transport": "acp",
            "acp_backend": "custom",
            "sandbox_backend": "fake_stdio",
            "collect_paths": [],
        },
        base_dir=tmp_path,
    )
    target = SandboxAgentTarget(tmp_path, "run-t", cfg)
    env_handle = EnvironmentHandle(
        endpoint=ToolCallEndpoint(
            url="http://127.0.0.1:1/unused",
            token="tok",
            tools=({"name": "ping", "description": "Ping tool", "parameters": {"type": "object"}},),
            timeout=5.0,
        ),
    )
    task = SimpleNamespace(
        task_id="t1",
        content_id="c1",
        repetition=0,
        public_input={"prompt": "Hello ACP"},
        execution_input={
            "workspace": {
                "image": "img:latest",
                "working_dir": str(tmp_path / "sb" / "sandbox-acp"),
                "resources": {"cpu_cores": 1, "memory_mb": 256, "isolation_level": "os_light"},
            }
        },
        environment_handle=env_handle,
    )
    monkeypatch.setenv("CORSI_EXECUTION_ID", "sandbox-acp")
    result = target.execute(snap.snapshot_id, task, timeout=15.0)
    assert result["status"] == "completed"
    assert result["output"]["stage_a"]["exit_code"] == 0
    assert result["output"]["stage_a"]["stdout"].startswith("ACK:Hello ACP")
    assert any("serve-fifo" in cmd for cmd in fake_backend.opened_commands)


@pytest.mark.unit
def test_build_plan_emits_high_risk_editable_advisory(tmp_path, monkeypatch):
    import corsi.application.plan as plan_mod

    recipe = tmp_path / "high_risk.yaml"
    recipe.write_text("name: risk-plan\n", encoding="utf-8")
    loaded = SimpleNamespace(
        kind="agent",
        config={
            "name": "risk-plan",
            "target": {"kind": "agent", "backend": "liteagent"},
            "orchestrator": {"use": "default"},
            "scope": {"editable": ["prompts/**", "Makefile"], "readonly": [], "no_access": []},
            "evaluation": {"benchmark": {"use": "searchqa"}},
        },
        resolved={"roles": {}, "sources": []},
        provenance={},
        warnings=[],
    )
    monkeypatch.setattr(plan_mod, "load_config", lambda *_a, **_kw: loaded)
    monkeypatch.setattr(
        plan_mod,
        "query_experiment_scope",
        lambda *_a, **_kw: {
            "selection": {
                "scope": {"editable": ["prompts/**", "Makefile"], "readonly": [], "no_access": []},
                "operators": {},
            }
        },
    )
    plan = build_plan(recipe)
    assert plan["scope"]["high_risk_editable"] == ["Makefile"]
    assert any("Makefile" in msg for msg in plan["warnings"])


@pytest.mark.unit
def test_validate_experiment_enforces_host_harness_trust(tmp_path, monkeypatch):
    import corsi.application.experiment as exp_mod

    recipe = tmp_path / "trust.yaml"
    recipe.write_text("name: trust-test\n", encoding="utf-8")

    def fake_plan(_path, destination, **_kw):
        return {
            "resolved": {
                "config": {
                    "target": {
                        "backend": "codex",
                        "runtime": {
                            "external_host_auth": True,
                            "is_research_benchmark": False,
                            "trust_host_harness": False,
                        },
                    },
                    "scope": {"editable": ["prompts/**"]},
                }
            },
            "recipe": {},
            "base_dir": str(destination),
            "data_plan": {},
            "warnings": [],
        }

    monkeypatch.setattr(exp_mod, "plan_experiment", fake_plan)
    with pytest.raises(ExperimentError, match="--trust-host-harness"):
        validate_experiment(recipe, tmp_path / "dest")


@pytest.mark.unit
def test_lab_server_interactive_routes_round_trip(tmp_path):
    workspace = tmp_path / "lab-ws"
    workspace.mkdir()
    recipe = workspace / "recipe.yaml"
    recipe.write_text("name: lab-demo\nloop:\n  max_attempts: 1\n", encoding="utf-8")

    server = make_server(workspace, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def _call(method: str, path: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        st, started = _call(
            "POST",
            "/api/interactive/start",
            {
                "recipe_path": str(recipe),
                "command": _acp_argv(),
                "env": {"PYTHONPATH": _WORKTREE_ROOT},
                "inject_corsi_mcp": False,
            },
        )
        assert st == 200 and started["success"] is True, started
        sha = started["recipe"]["sha256"]

        st, turn = _call("POST", "/api/interactive/turn", {"text": "lab hello"})
        assert st == 200 and turn["output_text"].startswith("ACK:lab hello")

        st, read_res = _call("GET", "/api/interactive/recipe")
        assert st == 200 and read_res["sha256"] == sha

        st, saved = _call(
            "POST",
            "/api/interactive/recipe",
            {"expected_sha256": sha, "patch": {"loop": {"max_attempts": 2}}, "validate": False},
        )
        assert st == 200 and saved["status"] == "updated"

        st, conflict = _call(
            "POST",
            "/api/interactive/recipe",
            {"expected_sha256": sha, "patch": {"loop": {"max_attempts": 3}}, "validate": False},
        )
        assert st == 409 and conflict["status"] == "hash_conflict"

        st, closed = _call("POST", "/api/interactive/close", {})
        assert st == 200 and closed["success"] is True
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.unit
def test_worker_for_backend_wires_command_transport(tmp_path):
    from corsi.harness.transport import CommandTransport

    cmd_worker = AgentWorker.for_backend(
        "custom-cmd",
        {},
        transport="command",
        adapter_command=(sys.executable, "-c", "import sys; print('CMD:' + sys.stdin.read().strip())"),
    )
    assert isinstance(cmd_worker, ACPWorker)
    assert isinstance(cmd_worker.transport, CommandTransport)

    async def scenario():
        cmd_out = await cmd_worker.aask("pong")
        assert cmd_out.strip() == "CMD:pong"

    asyncio.run(scenario())


@pytest.mark.unit
def test_build_plan_workspace_emits_high_risk_editable_advisory(tmp_path, monkeypatch):
    import corsi.application.plan as plan_mod

    recipe = tmp_path / "ws_risk.yaml"
    recipe.write_text("name: ws-risk\n", encoding="utf-8")
    loaded = SimpleNamespace(
        kind="workspace",
        config={
            "name": "ws-risk",
            "target": {"kind": "workspace"},
            "orchestrator": {"use": "default"},
            "scope": {"editable": ["prompts/**", "pyproject.toml"], "readonly": [], "no_access": []},
            "evaluation": {"benchmark": {"use": "searchqa"}},
        },
        resolved={},
        provenance={},
        warnings=[],
    )
    monkeypatch.setattr(plan_mod, "load_config", lambda *_a, **_kw: loaded)
    plan = build_plan(recipe)
    assert plan["kind"] == "workspace"
    assert plan["scope"]["high_risk_editable"] == ["pyproject.toml"]
    assert any("pyproject.toml" in msg for msg in plan["warnings"])


@pytest.mark.unit
def test_validate_experiment_enforces_metering_preflight(tmp_path, monkeypatch):
    import corsi.application.experiment as exp_mod

    recipe = tmp_path / "meter.yaml"
    recipe.write_text("name: meter-test\n", encoding="utf-8")

    def fake_plan(_path, destination, **_kw):
        return {
            "resolved": {
                "config": {
                    "target": {
                        "backend": "codex",
                        "runtime": {
                            "metering": "external",
                            "capture_rl_trajectories": True,
                        },
                    },
                    "scope": {"editable": ["prompts/**"]},
                }
            },
            "recipe": {},
            "base_dir": str(destination),
            "data_plan": {},
            "warnings": [],
        }

    monkeypatch.setattr(exp_mod, "plan_experiment", fake_plan)
    with pytest.raises(ExperimentError, match="capture_rl_trajectories=True requires metering='gateway'"):
        validate_experiment(recipe, tmp_path / "dest")


@pytest.mark.unit
def test_lab_server_interactive_rejects_path_escape(tmp_path):
    workspace = tmp_path / "lab-ws"
    workspace.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: escape\n", encoding="utf-8")
    outside_run = tmp_path / "outside-run"
    outside_run.mkdir()

    server = make_server(workspace, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def _call(method: str, path: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        st, bad_start = _call(
            "POST",
            "/api/interactive/start",
            {"recipe_path": str(outside), "inject_corsi_mcp": False},
        )
        assert st == 400 and bad_start["success"] is False
        assert "escapes" in bad_start["error"]

        st, bad_records = _call(
            "GET",
            f"/api/interactive/records?run_dir={outside_run}",
        )
        assert st == 400 and bad_records["success"] is False
        assert "escapes" in bad_records["error"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.unit
def test_run_prepare_uses_verify_confirmed_recipe_hash(tmp_path):
    from corsi.mcp.tools import CorsiMcpService

    recipe = tmp_path / "recipe.yaml"
    recipe.write_text("name: cas-demo\n", encoding="utf-8")
    svc = CorsiMcpService(workspace_root=tmp_path)
    result = svc.run_prepare(str(recipe), str(tmp_path / "dest"), confirmed_sha256="deadbeef")
    assert result["status"] == "hash_conflict"
    assert result["expected_sha256"] == "deadbeef"
    assert result["current_sha256"] != "deadbeef"


@pytest.mark.unit
def test_sandbox_agent_target_docker_stages_acp_home(tmp_path, monkeypatch):
    from corsi.contracts.models import FileState
    from corsi.substrate.sandbox.backends.posix_light import PosixLightSandboxBase, _PosixLightHandle
    from corsi.substrate.sandbox.payload import extract_tar_to_bytes_map
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

    copied_in: list[tuple[str, dict[str, bytes]]] = []
    captured_envs: list[dict[str, str]] = []

    class FakeDockerBackend(PosixLightSandboxBase):
        def __init__(self) -> None:
            super().__init__(workspace_root=tmp_path / "sb")

        @staticmethod
        def capabilities() -> BackendCapabilities:
            return BackendCapabilities(
                backend_type="docker_fake",
                isolation_level="runc",
                supports_offline_nic_removal=True,
                supports_cgroup_v2_memory_current=True,
                supports_snapshot_resume=False,
                supports_enforced_egress_gateway=True,
                supports_host_bind_mounts=False,
                vault_reachability="container_bridge",
            )

        @staticmethod
        async def preflight(_level: str) -> None:
            return None

        async def create(self, spec: SandboxSpec) -> str:
            ws = tmp_path / "sb" / spec.execution_id
            ws.mkdir(parents=True, exist_ok=True)
            handle_id = f"h-{spec.execution_id}"
            self._handles[handle_id] = _PosixLightHandle(handle_id=handle_id, workspace_dir=ws, spec=spec)
            return handle_id

        @staticmethod
        async def copy_in(_handle_id: str, tar_bytes: bytes, dest_dir: str) -> None:
            copied_in.append((dest_dir, extract_tar_to_bytes_map(tar_bytes)))

        @staticmethod
        async def copy_out(_handle_id: str, _paths):
            import io
            import tarfile

            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w"):
                pass
            return buf.getvalue(), {}

        @staticmethod
        async def exec(_handle_id: str, _argv, *, command_id: str, timeout_sec: float) -> ExecResult:
            raise AssertionError("ACP transport must bypass backend.exec")

        async def open_stdio(self, handle_id: str, argv, *, env=None):
            merged = dict(env or {})
            captured_envs.append(dict(merged))
            merged.setdefault("PYTHONPATH", _WORKTREE_ROOT)
            return await self._open_stdio_wrapped(self._handles[handle_id], argv, env=merged)

        async def destroy(self, handle_id: str) -> bool:
            self._handles.pop(handle_id, None)
            return True

    fake_backend = FakeDockerBackend()
    import corsi.adapters.target.sandbox_agent as target_mod

    monkeypatch.setattr(target_mod, "create_backend", lambda *_a, **_kw: fake_backend)

    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "cand"), create=True)
    snap = store.save(build_snapshot({"prompt.txt": FileState(b"seed", False)}))
    cfg = SandboxAgentTarget.normalize_config(
        {
            "agent_argv": _acp_argv(),
            "transport": "acp",
            "acp_backend": "claude",
            "sandbox_backend": "docker_fake",
            "collect_paths": [],
        },
        base_dir=tmp_path,
    )
    working_dir = str(tmp_path / "sb" / "sandbox-docker-acp")
    target = SandboxAgentTarget(tmp_path, "run-d", cfg)
    task = SimpleNamespace(
        task_id="t1",
        content_id="c1",
        repetition=0,
        public_input={"prompt": "Hello Docker ACP"},
        execution_input={
            "workspace": {
                "image": "img:latest",
                "working_dir": working_dir,
                "resources": {"cpu_cores": 1, "memory_mb": 256, "isolation_level": "runc"},
            }
        },
        environment_handle=None,
    )
    monkeypatch.setenv("CORSI_EXECUTION_ID", "sandbox-docker-acp")
    result = target.execute(snap.snapshot_id, task, timeout=15.0)
    assert result["status"] == "completed"
    assert any(
        dest == "/tmp"
        and any(k.startswith("corsi-home-") and k.endswith("/.claude/settings.json") for k in files)
        for dest, files in copied_in
    )
    assert any(
        (env.get("HOME") or "").startswith("/tmp/corsi-home-")
        and env.get("CLAUDE_CONFIG_DIR") == f"{env['HOME']}/.claude"
        for env in captured_envs
    )
