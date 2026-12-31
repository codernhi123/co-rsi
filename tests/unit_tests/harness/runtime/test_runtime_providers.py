# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for RuntimeProvider implementations."""

from __future__ import annotations

import asyncio
import os
import stat
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml
from dotenv import dotenv_values

from corsi.contracts.acp import McpServerSpec
from corsi.harness.runtime import (
    DirectCliRuntimeProvider,
    JiuwenSwarmRuntimeProvider,
    RemoteGatewayRuntimeProvider,
)


def _write_exec_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_fake_init(
    path: Path, *, record_stdin_path: Path | None = None, nested: bool = False, force: bool = True
) -> Path:
    record_snippet = (
        f"Path({str(record_stdin_path)!r}).write_text(data, encoding='utf-8')\n" if record_stdin_path else ""
    )
    return _write_exec_script(
        path,
        f"""
import os
import sys
from pathlib import Path

if sys.argv[1:] != {["-f"] if force else []!r}:
    sys.exit("Unexpected initialization flags: " + repr(sys.argv[1:]))
data = sys.stdin.read()
{record_snippet}
home = Path(os.environ["JIUWENSWARM_HOME"])
if {nested}:
    home = home / ".jiuwenswarm"
cfg_dir = home / "config"
cfg_dir.mkdir(parents=True, exist_ok=True)
(cfg_dir / "config.yaml").write_text(
    "memory:\\n  plugin:\\n    default_enabled: true\\nother: preserved\\n",
    encoding="utf-8",
)
""",
    )


def _make_fake_app(path: Path, *, pid_file: Path | None = None) -> Path:
    pid_snippet = f"Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n" if pid_file else ""
    return _write_exec_script(
        path,
        f"""
import os
import signal
import socket
import sys
import time
from pathlib import Path

dotenv_path = Path(sys.argv[sys.argv.index("--dotenv") + 1])
values = {{}}
for line in dotenv_path.read_text(encoding="utf-8").splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        values[k] = v

host = values["GATEWAY_HOST"]
port = int(values["GATEWAY_PORT"])
{pid_snippet}

srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind((host, port))
srv.listen(4)
srv.settimeout(0.1)

running = True
def _stop(_sig, _frame):
    global running
    running = False

signal.signal(signal.SIGTERM, _stop)
while running:
    try:
        conn, _ = srv.accept()
        conn.close()
    except TimeoutError:
        pass
srv.close()
""",
    )


def _make_failing_app(path: Path, *, message: str = "boom startup error", code: int = 7) -> Path:
    return _write_exec_script(
        path,
        f"""
import sys
sys.stderr.write({message!r} + "\\n")
sys.stderr.flush()
raise SystemExit({code})
""",
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.unit
def test_direct_cli_provider_start_stop_and_owned_cleanup(tmp_path):
    provider = DirectCliRuntimeProvider(
        "dsh",
        model_env={"OPENAI_API_KEY": "k-base", "OPENAI_MODEL": "m-base"},
    )
    candidate_dir = tmp_path / "candidate"
    candidate_dir.mkdir()

    handle = asyncio.run(
        provider.start(
            working_dir=tmp_path / "work",
            model_env={"OPENAI_API_KEY": "k-override"},
            candidate_dir=candidate_dir,
        )
    )
    try:
        assert handle.backend == "dsh"
        assert handle.spawn_spec.command == ("dsh", "--profile", "acp")
        assert handle.home_dir is not None and handle.home_dir.is_dir()
        assert handle.spawn_spec.env["HOME"] == str(handle.home_dir)
        assert handle.spawn_spec.env["OPENAI_API_KEY"] == "k-override"
        assert handle.spawn_spec.env["OPENAI_MODEL"] == "m-base"
        assert handle.spawn_spec.env["CORSI_CANDIDATE_DIR"] == str(candidate_dir.resolve())
        assert handle.metadata["owns_home_dir"] is True
        assert handle.working_dir == (tmp_path / "work").resolve()
        owned_home = handle.home_dir
    finally:
        asyncio.run(provider.stop(handle))

    assert not owned_home.exists()
    # Idempotent stop.
    asyncio.run(provider.stop(handle))


@pytest.mark.unit
def test_direct_cli_provider_preserves_caller_home_and_cleans_on_error(tmp_path):
    caller_home = tmp_path / "caller-home"
    provider = DirectCliRuntimeProvider("pi", home_dir=caller_home)
    handle = asyncio.run(provider.start())
    assert handle.metadata["owns_home_dir"] is False
    assert handle.spawn_spec.command == ("pi-acp",)
    asyncio.run(provider.stop(handle))
    assert caller_home.is_dir()

    bad_provider = DirectCliRuntimeProvider("codex", candidate_binary=tmp_path / "missing-codex")
    with pytest.raises(FileNotFoundError, match="refusing PATH fallback"):
        asyncio.run(bad_provider.start())


@pytest.mark.unit
@pytest.mark.parametrize(
    "selected_directory,nested,force",
    [
        (False, False, True),
        (False, True, True),
        (False, True, False),
        (True, False, False),
        (True, True, False),
        ("launcher", False, False),
    ],
)
def test_jiuwenswarm_provider_full_lifecycle_and_isolation(tmp_path, selected_directory, nested, force, monkeypatch):
    stdin_record = tmp_path / "init_stdin.txt"
    pid_file = tmp_path / "app.pid"
    init_bin = _make_fake_init(
        tmp_path / "bin" / "jiuwenswarm-init", record_stdin_path=stdin_record, nested=nested, force=force
    )
    app_bin = _make_fake_app(tmp_path / "bin" / "jiuwenswarm-app", pid_file=pid_file)
    if selected_directory == "launcher":
        monkeypatch.setenv("CORSI_JIUWENSWARM_BIN_DIR", str(app_bin.parent))
    acp_dir = app_bin.parent if selected_directory else tmp_path / "acp_bin"
    acp_bin = _write_exec_script(acp_dir / "jiuwenswarm-acp", "pass")

    candidate_dir = tmp_path / "candidate"
    (candidate_dir / "skills").mkdir(parents=True)
    (candidate_dir / "skills" / "demo.md").write_text("# Demo skill\n", encoding="utf-8")
    (candidate_dir / "config").mkdir(parents=True)
    (candidate_dir / "config" / "config.yaml").write_text(
        "memory:\n  plugin:\n    default_enabled: true\ncandidate_key: yes\n",
        encoding="utf-8",
    )

    provider = JiuwenSwarmRuntimeProvider(
        app_bin=None if selected_directory else app_bin,
        init_bin=None if selected_directory else init_bin,
        acp_bin=None if selected_directory else acp_bin,
        work_mode="auto",
        ready_timeout_sec=5.0,
        stop_timeout_sec=2.0,
        **({} if force else {"force_init": False}),
    )

    handle = asyncio.run(
        provider.start(
            bin_dir=app_bin.parent if selected_directory is True else None,
            candidate_dir=candidate_dir,
            model_env={
                "OPENAI_BASE_URL": "http://127.0.0.1:19999/v1",
                "OPENAI_API_KEY": "sk-egress-test",
                "MODEL_NAME": "gpt-test",
                "PYTHONPATH": str(tmp_path / "lab-site-packages"),
            },
        )
    )
    owned_home = handle.home_dir
    assert owned_home is not None
    pid = int(pid_file.read_text(encoding="utf-8"))

    try:
        assert stdin_record.read_text(encoding="utf-8") == "en\n"
        assert handle.gateway_url is not None
        parsed = urlparse(handle.gateway_url)
        assert parsed.scheme == "ws"
        assert parsed.hostname == "127.0.0.1"
        assert parsed.path == "/acp"
        assert parsed.port == handle.metadata["gateway_port"]

        ports = {
            handle.metadata["agent_port"],
            handle.metadata["gateway_port"],
            handle.metadata["web_port"],
        }
        assert len(ports) == 3

        # Newer initializers use HOME/.jiuwenswarm even when DATA_DIR is specified.
        workspace = owned_home / ".jiuwenswarm" if nested and not force else owned_home
        cfg = yaml.safe_load((workspace / "config" / "config.yaml").read_text(encoding="utf-8"))
        assert cfg["memory"]["plugin"]["default_enabled"] is False
        assert cfg["work_mode"] == "auto"
        assert cfg["candidate_key"] is True
        assert "mcp" not in cfg
        assert (workspace / "skills" / "demo.md").read_text(encoding="utf-8") == "# Demo skill\n"

        # All three dotenv files exist with mode 0o600 and mapped EgressGateway values.
        for rel in ("isolated.env", "config/.env", "infra/config/.env"):  # test-lint: allow-loop (verifies all three generated dotenv files from single lifecycle)
            env_path = (owned_home if rel == "isolated.env" else workspace) / rel
            assert env_path.is_file()
            mode = stat.S_IMODE(env_path.stat().st_mode)
            assert mode == 0o600
            vals = dotenv_values(env_path)
            assert vals["JIUWENSWARM_DATA_DIR"] == str(workspace)
            assert vals["JIUWENSWARM_HOME"] == str(owned_home)
            assert vals["API_BASE"] == "http://127.0.0.1:19999/v1"
            assert vals["API_KEY"] == "sk-egress-test"
            assert vals["OPENAI_BASE_URL"] == "http://127.0.0.1:19999/v1"
            assert vals["OPENAI_API_KEY"] == "sk-egress-test"
            assert vals["MODEL_NAME"] == "gpt-test"
            assert vals["MODEL_PROVIDER"] == "OpenAI"
            assert vals["ENDPOINT_PROFILE"] == "openai"
            assert vals["AGENT_PORT"] == str(handle.metadata["agent_port"])
            assert vals["AGENT_SERVER_PORT"] == str(handle.metadata["agent_port"])
            assert vals["GATEWAY_PORT"] == str(handle.metadata["gateway_port"])
            assert vals["WEB_PORT"] == str(handle.metadata["web_port"])

        # SpawnSpec has isolated HOME, gateway_url, and PATH containing app_bin and acp_bin dirs.
        assert handle.spawn_spec.command == (str(acp_bin.resolve()), "--gateway-url", handle.gateway_url)
        assert "PYTHONPATH" not in handle.spawn_spec.env
        if selected_directory:
            assert handle.spawn_spec.env["VIRTUAL_ENV"] == str(app_bin.parent.parent)
        assert handle.spawn_spec.env["HOME"] == str((owned_home / "acp_home").resolve())
        path_parts = handle.spawn_spec.env["PATH"].split(":")
        assert str(app_bin.parent.resolve()) in path_parts
        assert str(acp_dir.resolve()) in path_parts
        assert _pid_alive(pid)
    finally:
        asyncio.run(provider.stop(handle))

    assert not _pid_alive(pid)
    assert not owned_home.exists()
    # Second stop is idempotent.
    asyncio.run(provider.stop(handle))


@pytest.mark.unit
def test_jiuwenswarm_provider_early_exit_reports_stderr_and_cleans_up(tmp_path):
    app_bin = _make_failing_app(tmp_path / "bin" / "jiuwenswarm-app", message="fatal config mismatch", code=9)
    provider = JiuwenSwarmRuntimeProvider(
        app_bin=app_bin,
        init_bin=None,
        ready_timeout_sec=3.0,
    )
    with pytest.raises(RuntimeError, match="exited early with code 9.*fatal config mismatch"):
        asyncio.run(provider.start())


@pytest.mark.unit
def test_planner_mcp_injection_is_local_to_the_temporary_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    app_bin = _make_fake_app(tmp_path / "bin" / "jiuwenswarm-app")
    server = McpServerSpec(name="lab", command=(sys.executable, "-m", "corsi.lab.planner_mcp"))
    provider = JiuwenSwarmRuntimeProvider(app_bin=app_bin, mcp_server=server)
    handle = asyncio.run(provider.start())
    try:
        cfg = yaml.safe_load(Path(handle.metadata["config_path"]).read_text())
        assert not cfg["progressive_tool_enabled"]
        assert not cfg["progressive_tool_optimize"]
        entry, = cfg["mcp"]["servers"]
        assert entry["enabled"] and entry["transport"] == "stdio"
        assert (entry["command"], *entry["args"]) == server.command
    finally:
        asyncio.run(provider.stop(handle))
    assert not handle.home_dir.exists()
    with pytest.raises(ValueError, match="temporary"):
        asyncio.run(provider.start(home_dir=tmp_path / "existing"))


@pytest.mark.unit
def test_jiuwenswarm_provider_without_init_bin_creates_disabled_config(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    app_bin = _make_fake_app(tmp_path / "bin" / "jiuwenswarm-app")
    caller_home = tmp_path / "supplied-js-home"
    provider = JiuwenSwarmRuntimeProvider(
        app_bin=app_bin,
        ready_timeout_sec=5.0,
        stop_timeout_sec=2.0,
    )
    handle = asyncio.run(provider.start(home_dir=caller_home))
    try:
        cfg = yaml.safe_load((caller_home / "config" / "config.yaml").read_text(encoding="utf-8"))
        assert cfg["memory"]["plugin"]["default_enabled"] is False
        assert handle.metadata["owns_home_dir"] is False
        assert handle.spawn_spec.command == ("jiuwenswarm-acp", "--gateway-url", handle.gateway_url)
    finally:
        asyncio.run(provider.stop(handle))
    assert caller_home.is_dir()


@pytest.mark.unit
def test_jiuwenswarm_provider_strips_pythonpath_and_cleans_caller_dotenvs(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    app_bin = _make_fake_app(tmp_path / "bin" / "jiuwenswarm-app")
    caller_home = tmp_path / "caller-js-home"
    provider = JiuwenSwarmRuntimeProvider(
        app_bin=app_bin,
        ready_timeout_sec=5.0,
        stop_timeout_sec=2.0,
    )
    handle = asyncio.run(
        provider.start(
            home_dir=caller_home,
            model_env={
                "PYTHONPATH": "/should/not/leak",
                "OPENAI_API_KEY": "sk-cleanup-test-1234",
            },
        )
    )
    try:
        assert "PYTHONPATH" not in handle.spawn_spec.env
        assert (caller_home / "isolated.env").is_file()
        assert (caller_home / "config" / ".env").is_file()
        assert (caller_home / "infra" / "config" / ".env").is_file()
    finally:
        asyncio.run(provider.stop(handle))

    assert caller_home.is_dir()
    assert not (caller_home / "isolated.env").exists()
    assert not (caller_home / "config" / ".env").exists()
    assert not (caller_home / "infra" / "config" / ".env").exists()


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "http://127.0.0.1:8080/acp",
        "https://example.com/acp",
        "ws://",
        "ws://:8080/acp",
        "not-a-url",
    ],
)
def test_remote_gateway_provider_rejects_invalid_urls(bad_url):
    with pytest.raises(ValueError, match="Invalid gateway_url"):
        RemoteGatewayRuntimeProvider(bad_url)


@pytest.mark.unit
def test_remote_gateway_provider_valid_url_and_noop_stop(tmp_path):
    caller_home = tmp_path / "remote-home"
    provider = RemoteGatewayRuntimeProvider("wss://gateway.example.com/acp", home_dir=caller_home)
    handle = asyncio.run(provider.start())
    assert handle.gateway_url == "wss://gateway.example.com/acp"
    assert handle.spawn_spec.command == ("jiuwenswarm-acp", "--gateway-url", "wss://gateway.example.com/acp")
    assert handle.spawn_spec.env["HOME"] == str(caller_home.resolve())
    assert handle.metadata["owns_home_dir"] is False

    asyncio.run(provider.stop(handle))
    assert caller_home.is_dir()

    # Without caller home_dir, owned temp HOME is cleaned up cleanly without touching any process.
    temp_provider = RemoteGatewayRuntimeProvider("ws://127.0.0.1:9999/acp")
    temp_handle = asyncio.run(temp_provider.start())
    owned = temp_handle.home_dir
    assert owned is not None and owned.is_dir()
    asyncio.run(temp_provider.stop(temp_handle))
    assert not owned.exists()


@pytest.mark.unit
def test_resolve_managed_bin_dir(tmp_path):
    from corsi.harness.runtime.jiuwenswarm import resolve_managed_bin_dir

    real_py = tmp_path / "base" / "python3.12"
    real_py.parent.mkdir(parents=True)
    real_py.write_text("", encoding="utf-8")
    venv_bin = tmp_path / "managed" / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_py = venv_bin / "python"
    venv_py.symlink_to(real_py)

    plain_env = tmp_path / "plain-venv"
    (plain_env / "bin").mkdir(parents=True)

    assert resolve_managed_bin_dir(python_executable=venv_py) == venv_bin
    assert resolve_managed_bin_dir(environment=tmp_path / "managed") == venv_bin
    assert resolve_managed_bin_dir(environment=plain_env) == plain_env / "bin"
    assert resolve_managed_bin_dir() is None


@pytest.mark.unit
def test_jiuwenswarm_worker_forwards_managed_bin_dir(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from corsi.adapters.worker.jiuwenswarm import JiuwenSwarmWorker
    from corsi.harness.runtime import jiuwenswarm as js_runtime

    env_dir = tmp_path / "js-env"
    expected_bin = env_dir / "venv" / "bin"
    expected_bin.mkdir(parents=True)
    captured: dict[str, object] = {}

    class FakeProvider:
        def __init__(self, **_kwargs):
            pass

        async def start(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(spawn_spec=SimpleNamespace(command=("jiuwenswarm-acp",), env={}))

        @staticmethod
        async def stop(_handle):
            return None

    class FakeSession:
        async def prompt(self, _prompt, timeout_sec=None):
            del timeout_sec
            return SimpleNamespace(
                output_text="ok",
                stop_reason="end_turn",
                events=(),
                session_id="s1",
                resumed=False,
                safe_to_resume=True,
                reported_usage=None,
            )

        async def close(self):
            return None

    class FakeTransport:
        async def open_session(self, *_args, **_kwargs):
            return FakeSession()

    monkeypatch.setattr(js_runtime, "JiuwenSwarmRuntimeProvider", FakeProvider)
    worker = JiuwenSwarmWorker({}, environment=env_dir)
    worker.transport = FakeTransport()

    assert worker.bin_dir == expected_bin
    assert asyncio.run(worker.aask("hello")) == "ok"
    assert captured["bin_dir"] == expected_bin


@pytest.mark.unit
def test_local_target_forwards_managed_bin_dir_to_jiuwenswarm_provider(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from corsi.adapters.target.agent import LocalTarget
    from corsi.harness import transport as harness_transport
    from corsi.harness.runtime import jiuwenswarm as js_runtime

    env_dir = tmp_path / "js-env"
    expected_bin = env_dir / "venv" / "bin"
    expected_bin.mkdir(parents=True)
    captured: dict[str, object] = {}

    class FakeProvider:
        def __init__(self, **_kwargs):
            pass

        async def start(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(spawn_spec=SimpleNamespace(command=("jiuwenswarm-acp",), env={}))

        @staticmethod
        async def stop(_handle):
            return None

    class FakeSession:
        async def prompt(self, _prompt, timeout_sec=None):
            del timeout_sec
            return SimpleNamespace(
                output_text="ok",
                stop_reason="end_turn",
                events=(),
                reported_usage=None,
            )

        async def close(self):
            return None

    class FakeTransport:
        async def open_session(self, *_args, **_kwargs):
            return FakeSession()

    monkeypatch.setattr(js_runtime, "JiuwenSwarmRuntimeProvider", FakeProvider)
    monkeypatch.setattr(harness_transport, "create_transport", lambda *_a, **_kw: FakeTransport())

    target = LocalTarget(
        tmp_path / "run",
        "run-1",
        {"backend": "jiuwenswarm", "environment": str(env_dir), "timeout": 10},
    )
    task = SimpleNamespace(
        task_id="t1",
        content_id="c1",
        repetition=0,
        public_input={"prompt": "hi"},
        execution_input=None,
    )
    result = target.execute("snap-0", task, timeout=10)
    assert result["status"] == "completed"
    assert captured["bin_dir"] == expected_bin.resolve()
