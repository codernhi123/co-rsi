# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for explicit low-priority workspace pythonpath and child cleanroom isolation."""

from __future__ import annotations

import contextvars
import hashlib
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from corsi.adapters.target.agent import LocalTarget
from corsi.adapters.target.command import LocalCommandTarget
from corsi.contracts.acp import TurnResult
from corsi.contracts.benchmark import Task
from corsi.contracts.environment import EnvironmentHandle, ToolCallEndpoint
from corsi.kernel.dispatch.worker import _normalize_saved_request
from corsi.substrate.configuration import ConfigurationError
from corsi.substrate.execution.supervisor import ProcessExecutor, decode
from corsi.substrate.process.environment import bind_environment, clean_child_environment
from corsi.substrate.process.pythonpath import (
    WorkspaceImportScope,
    active_pythonpath,
    active_pythonpath_override,
    append_worker_pythonpath,
    filtered_host_sys_path,
    filtered_pythonpath_value,
    normalize_pythonpath,
    override_pythonpath,
    reset_worker_pythonpath,
    suggest_pythonpath_hint,
)

pytestmark = pytest.mark.unit


def _write_file(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _exec_dir_token(execution_id: str) -> str:
    return hashlib.sha256(execution_id.encode()).hexdigest()


def test_low_priority_append_does_not_shadow_stdlib_json(tmp_path: Path) -> None:
    workspace = tmp_path / "ws_shadow"
    _write_file(workspace / "json.py", "SHADOWED = True\n")

    code = (
        "import json, sys\n"
        "from corsi.substrate.process.pythonpath import append_worker_pythonpath\n"
        f"append_worker_pythonpath([{str(workspace)!r}])\n"
        "import importlib\n"
        "reloaded = importlib.import_module('json')\n"
        "assert not hasattr(reloaded, 'SHADOWED'), 'stdlib json was shadowed'\n"
        "assert json.dumps({'ok': 1}) == '{\"ok\": 1}'\n"
        f"assert sys.path[-1] == {str(workspace.resolve())!r}\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parents[3]),
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(Path(__file__).resolve().parents[3]),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_workspace_import_scope_isolates_same_name_packages_nesting_and_exceptions(tmp_path: Path) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_c = tmp_path / "ws_c"
    _write_file(ws_a / "dup_ws_pkg" / "__init__.py", "ORIGIN = 'A'\n")
    _write_file(ws_a / "only_a_mod.py", "ORIGIN = 'only_A'\n")
    _write_file(ws_b / "dup_ws_pkg" / "__init__.py", "ORIGIN = 'B'\n")
    _write_file(ws_c / "only_c_mod.py", "ORIGIN = 'only_C'\n")

    with WorkspaceImportScope([ws_a]):
        assert active_pythonpath() == (str(ws_a.resolve()),)
        mod_a = importlib.import_module("dup_ws_pkg")
        assert mod_a.ORIGIN == "A"
        assert importlib.import_module("only_a_mod").ORIGIN == "only_A"

        # Nested scope keeps parent root active and adds child root cleanly.
        with WorkspaceImportScope([ws_c]):
            assert active_pythonpath() == (str(ws_a.resolve()), str(ws_c.resolve()))
            assert importlib.import_module("only_c_mod").ORIGIN == "only_C"
            assert importlib.import_module("dup_ws_pkg").ORIGIN == "A"

        # Exiting nested scope removes child root and its modules while preserving parent.
        assert active_pythonpath() == (str(ws_a.resolve()),)
        assert "only_c_mod" not in sys.modules
        assert str(ws_c.resolve()) not in sys.path
        assert importlib.import_module("dup_ws_pkg").ORIGIN == "A"

        # Exception inside inner scope still restores outer state.
        def _raise_in_inner_scope():
            with WorkspaceImportScope([ws_c]):
                assert importlib.import_module("only_c_mod").ORIGIN == "only_C"
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            _raise_in_inner_scope()
        assert active_pythonpath() == (str(ws_a.resolve()),)
        assert "only_c_mod" not in sys.modules
        assert str(ws_c.resolve()) not in sys.path

    # Switching to another workspace with the same package name has zero leakage.
    assert active_pythonpath() == ()
    assert "dup_ws_pkg" not in sys.modules
    assert "only_a_mod" not in sys.modules

    with WorkspaceImportScope([ws_b]):
        assert active_pythonpath() == (str(ws_b.resolve()),)
        mod_b = importlib.import_module("dup_ws_pkg")
        assert mod_b.ORIGIN == "B"

    assert active_pythonpath() == ()
    assert "dup_ws_pkg" not in sys.modules
    assert str(ws_a.resolve()) not in sys.path
    assert str(ws_b.resolve()) not in sys.path


def test_workspace_import_scope_protected_modules_and_rejects_filesystem_root(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[3]
    corsi_mod = sys.modules["corsi"]
    corsi_contracts = importlib.import_module("corsi.contracts")
    stdlib_json = sys.modules["json"]
    stdlib_dir = Path(stdlib_json.__file__).resolve().parent

    # Reject filesystem root in normalize_pythonpath and ignore it in WorkspaceImportScope.
    fs_root = Path(tmp_path.resolve().anchor)
    with pytest.raises(ConfigurationError, match="Filesystem root is not allowed"):
        normalize_pythonpath([str(fs_root)], base_dir=tmp_path)

    with WorkspaceImportScope([fs_root]) as root_scope:
        assert root_scope.roots == ()
        assert active_pythonpath() == ()

    # Entering/exiting repo root (contains corsi) and stdlib dir must never evict corsi.* or json.
    with WorkspaceImportScope([repo_root, stdlib_dir]):
        assert sys.modules.get("corsi") is corsi_mod
        assert sys.modules.get("corsi.contracts") is corsi_contracts
        assert sys.modules.get("json") is stdlib_json

    assert sys.modules.get("corsi") is corsi_mod
    assert sys.modules.get("corsi.contracts") is corsi_contracts
    assert sys.modules.get("json") is stdlib_json


def test_workspace_import_scope_enter_rollback_and_cross_context_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_a = tmp_path / "ws_rb_a"
    ws_b = tmp_path / "ws_rb_b"
    _write_file(ws_a / "rb_shared_mod.py", "ORIGIN = 'A'\n")
    _write_file(ws_b / "rb_shared_mod.py", "ORIGIN = 'B'\n")
    _write_file(ws_b / "rb_only_b.py", "ORIGIN = 'only_B'\n")

    # Simulate failure late inside __enter__ after stashing/appending.
    with WorkspaceImportScope([ws_a]):
        mod_a = importlib.import_module("rb_shared_mod")
        assert mod_a.ORIGIN == "A"

        def _boom():
            raise RuntimeError("cache failure")

        monkeypatch.setattr(importlib, "invalidate_caches", _boom)
        with pytest.raises(RuntimeError, match="cache failure"):
            WorkspaceImportScope([ws_b]).__enter__()

        monkeypatch.undo()
        assert str(ws_b.resolve()) not in sys.path
        assert sys.modules.get("rb_shared_mod") is mod_a

    assert active_pythonpath() == ()
    assert str(ws_a.resolve()) not in sys.path
    assert "rb_shared_mod" not in sys.modules

    # Cross-Context __exit__ raises ValueError inside ContextVar.reset(), yet cleanup still finishes.
    scope = WorkspaceImportScope([ws_b])
    ctx = contextvars.copy_context()

    def _enter_in_other_context() -> None:
        scope.__enter__()
        mod_b = importlib.import_module("rb_only_b")
        assert mod_b.ORIGIN == "only_B"

    ctx.run(_enter_in_other_context)
    assert str(ws_b.resolve()) in sys.path
    assert "rb_only_b" in sys.modules

    # Exiting from a different context must swallow the ContextVar ValueError and finish cleanup.
    scope.__exit__(None, None, None)
    assert str(ws_b.resolve()) not in sys.path
    assert "rb_only_b" not in sys.modules
    assert active_pythonpath() == ()


def test_workspace_import_scope_cleans_pep420_namespace_packages(tmp_path: Path) -> None:
    ws_a = tmp_path / "ws_ns_a"
    ws_b = tmp_path / "ws_ns_b"
    _write_file(ws_a / "pep420_demo_ns" / "mod_a.py", "VAL = 'A'\n")
    _write_file(ws_b / "pep420_demo_ns" / "mod_b.py", "VAL = 'B'\n")

    with WorkspaceImportScope([ws_a]):
        mod_a = importlib.import_module("pep420_demo_ns.mod_a")
        assert mod_a.VAL == "A"
        assert "pep420_demo_ns" in sys.modules

        with WorkspaceImportScope([ws_b]):
            mod_b = importlib.import_module("pep420_demo_ns.mod_b")
            assert mod_b.VAL == "B"
            ns_paths = [Path(p).resolve() for p in sys.modules["pep420_demo_ns"].__path__]
            assert (ws_a / "pep420_demo_ns").resolve() in ns_paths
            assert (ws_b / "pep420_demo_ns").resolve() in ns_paths

        assert "pep420_demo_ns.mod_b" not in sys.modules
        assert str(ws_b.resolve()) not in sys.path
        assert importlib.import_module("pep420_demo_ns.mod_a").VAL == "A"

    assert "pep420_demo_ns" not in sys.modules
    assert "pep420_demo_ns.mod_a" not in sys.modules
    assert "pep420_demo_ns.mod_b" not in sys.modules
    assert str(ws_a.resolve()) not in sys.path
    assert str(ws_b.resolve()) not in sys.path


def test_append_and_reset_worker_pythonpath_filters_host_sys_path(tmp_path: Path) -> None:
    ws = tmp_path / "ws_worker_filter"
    ws.mkdir()
    ws_str = str(ws.resolve())
    reset_worker_pythonpath()
    try:
        appended = append_worker_pythonpath([ws_str])
        assert appended == [ws_str]
        assert ws_str in sys.path

        # Even with explicit empty exclude_roots, worker-registered root must be excluded (MCP isolation).
        assert ws_str not in filtered_host_sys_path([])
        assert ws_str not in filtered_host_sys_path()

        reset_worker_pythonpath()
        # After reset, worker root is no longer automatically filtered out when exclude_roots=[].
        assert ws_str in filtered_host_sys_path([])
    finally:
        reset_worker_pythonpath()
        while ws_str in sys.path:
            sys.path.remove(ws_str)


def test_normalize_pythonpath_and_suggest_hint(tmp_path: Path) -> None:
    base = tmp_path / "recipe_dir"
    sub = base / "src"
    sub.mkdir(parents=True)

    assert normalize_pythonpath(None, base_dir=base) == []
    normalized = normalize_pythonpath([".", "src", str(sub), "./src"], base_dir=base)
    assert normalized == [str(base.resolve()), str(sub.resolve())]

    with pytest.raises(ConfigurationError, match="Expected a list"):
        normalize_pythonpath("src", base_dir=base)

    with pytest.raises(ConfigurationError, match="Directory does not exist"):
        normalize_pythonpath(["missing_dir"], base_dir=base)

    _write_file(base / "my_custom_mod.py", "X = 1\n")
    _write_file(base / "my_pkg" / "__init__.py", "")
    assert "pythonpath" in (suggest_pythonpath_hint("my_custom_mod", base) or "")
    assert "pythonpath" in (suggest_pythonpath_hint("my_pkg.sub", base) or "")
    assert suggest_pythonpath_hint("absent_mod", base) is None
    assert suggest_pythonpath_hint("my_custom_mod", None) is None


def test_process_executor_passes_pythonpath_in_request_not_env_and_replays_cleanly(tmp_path: Path) -> None:
    ws_a = tmp_path / "ws_exec_a"
    ws_b = tmp_path / "ws_exec_b"
    ws_b.mkdir()
    _write_file(ws_a / "ext_ws_payload.py", "VALUE = 'from_ws_a'\n")
    _write_file(
        ws_a / "ext_ws_operator.py",
        (
            "import os\n"
            "import sys\n"
            "class InspectorOp:\n"
            "    def inspect(self):\n"
            "        import ext_ws_payload\n"
            "        return {\n"
            "            'value': ext_ws_payload.VALUE,\n"
            "            'env_pythonpath': os.environ.get('PYTHONPATH', ''),\n"
            "            'in_sys_path': any(p == os.path.dirname(ext_ws_payload.__file__) for p in sys.path),\n"
            "        }\n"
        ),
    )

    exec_dir = tmp_path / "executions"
    executor = ProcessExecutor(exec_dir)
    execution_id = "exec-ws-pythonpath-1"
    operator_spec = {"module": "ext_ws_operator", "name": "InspectorOp"}

    with WorkspaceImportScope([ws_a]):
        result = executor.execute(execution_id, operator_spec, "inspect", [], timeout=15)

    assert result["status"] == "completed", result
    value = decode(result["value"])
    assert value["value"] == "from_ws_a"
    assert value["in_sys_path"] is True
    env_entries = [entry for entry in value["env_pythonpath"].split(os.pathsep) if entry]
    assert str(ws_a.resolve()) not in env_entries

    request_path = exec_dir / _exec_dir_token(execution_id) / "request.json"
    saved = json.loads(request_path.read_text(encoding="utf-8"))
    assert saved.get("pythonpath") == [str(ws_a.resolve())]

    # Replay outside WorkspaceImportScope and under a relocated workspace must not conflict.
    replayed_plain = executor.execute(execution_id, operator_spec, "inspect", [], timeout=15)
    assert replayed_plain["status"] == "completed"
    assert replayed_plain["value"] == result["value"]

    with WorkspaceImportScope([ws_b]):
        replayed_relocated = executor.execute(execution_id, operator_spec, "inspect", [], timeout=15)
    assert replayed_relocated["status"] == "completed"
    assert replayed_relocated["value"] == result["value"]

    # Defensive normalizer in kernel worker strips transient pythonpath field.
    copy_saved = dict(saved)
    _normalize_saved_request(copy_saved)
    assert "pythonpath" not in copy_saved


def test_local_command_target_isolates_workspace_pythonpath_and_keeps_bindings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_cmd"
    _write_file(ws / "secret_ws_pkg" / "__init__.py", "LEAK = True\n")
    candidate_dir = tmp_path / "candidate"
    candidate_dir.mkdir()
    script = _write_file(
        candidate_dir / "probe.py",
        (
            "import json, os\n"
            "try:\n"
            "    import secret_ws_pkg\n"
            "    imported = True\n"
            "except ModuleNotFoundError:\n"
            "    imported = False\n"
            "print(json.dumps({\n"
            "    'imported': imported,\n"
            "    'pythonpath': os.environ.get('PYTHONPATH'),\n"
            "    'bound': os.environ.get('CORSI_TEST_BOUND'),\n"
            "}))\n"
        ),
    )

    monkeypatch.setenv("PYTHONPATH", str(ws.resolve()))
    target = LocalCommandTarget(tmp_path / "target_out", {"command": [sys.executable, str(script)]})
    task = Task("t1", "c1", "train", {"q": "hello"})

    with bind_environment({"CORSI_TEST_BOUND": "kept-value"}):
        result = target.run_candidate(candidate_dir, "snap-1", task, timeout=10)

    assert result["status"] == "completed", result
    payload = json.loads(result["output"])
    assert payload["imported"] is False
    assert payload["pythonpath"] is None
    assert payload["bound"] == "kept-value"


def test_agent_acp_model_env_omits_pythonpath_and_mcp_env_filters_workspace_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_agent"
    ws.mkdir()
    captured: dict[str, object] = {}

    class _FakeSession:
        async def prompt(self, prompt_text, timeout_sec):
            return TurnResult(output_text="done", stop_reason="end_turn", reported_usage={})

        async def close(self):
            return None

    class _FakeTransport:
        async def open_session(self, spec, *, cwd, mcp_servers, permission_handler):
            captured["mcp_servers"] = list(mcp_servers)
            return _FakeSession()

    def _fake_build_spawn_spec(backend, *, home_dir, model_env=None, candidate_binary=None, adapter_command=()):
        captured["model_env"] = dict(model_env or {})
        return object()

    monkeypatch.setattr("corsi.harness.transport.create_transport", lambda *a, **kw: _FakeTransport())
    monkeypatch.setattr("corsi.harness.transport.build_acp_spawn_spec", _fake_build_spawn_spec)
    monkeypatch.setenv("PYTHONPATH", str(ws.resolve()))

    target = LocalTarget(
        tmp_path / "agent_dir",
        "run-1",
        {"acp_backend": "liteagent", "acp_command": [sys.executable, "-c", "pass"]},
    )
    endpoint = ToolCallEndpoint(
        url="http://127.0.0.1:9999/mcp",
        token="tok-123",
        timeout=5.0,
        tools=({"name": "ping", "description": "ping", "parameters": {"type": "object"}},),
    )
    task = Task("t1", "c1", "train", {"q": "hi"})
    object.__setattr__(task, "environment_handle", EnvironmentHandle(endpoint=endpoint))

    with WorkspaceImportScope([ws]):
        result = target._execute_acp("snap-1", task, "say hi", timeout=10)

    assert result["status"] == "completed"
    model_env = captured.get("model_env")
    assert isinstance(model_env, dict)
    model_pp = model_env.get("PYTHONPATH", "")
    model_entries = [entry for entry in model_pp.split(os.pathsep) if entry]
    assert str(ws.resolve()) not in model_entries
    assert model_entries == filtered_host_sys_path([str(ws.resolve())])

    mcp_servers = captured.get("mcp_servers")
    assert isinstance(mcp_servers, list) and len(mcp_servers) == 1
    mcp_pythonpath = mcp_servers[0].env.get("PYTHONPATH", "")
    mcp_entries = [entry for entry in mcp_pythonpath.split(os.pathsep) if entry]
    assert str(ws.resolve()) not in mcp_entries
    assert mcp_entries == filtered_host_sys_path([str(ws.resolve())])

    # When filtered_pythonpath_value returns empty, both model_env and MCP env omit PYTHONPATH.
    monkeypatch.setattr("corsi.adapters.target.agent.filtered_pythonpath_value", lambda: "")
    with WorkspaceImportScope([ws]):
        target._execute_acp("snap-1", task, "say hi again", timeout=10)
    assert "PYTHONPATH" not in captured["model_env"]
    mcp_servers_empty = captured.get("mcp_servers")
    assert isinstance(mcp_servers_empty, list) and len(mcp_servers_empty) == 1
    assert "PYTHONPATH" not in mcp_servers_empty[0].env


def test_workspace_import_scope_concurrent_threads_refcounted(tmp_path: Path) -> None:
    import threading

    ws_a = tmp_path / "ws_conc_a"
    ws_b = tmp_path / "ws_conc_b"
    _write_file(ws_a / "conc_pkg_a" / "__init__.py", "VAL = 'A'\n")
    _write_file(ws_a / "conc_pkg_a" / "sub.py", "SUB = 1\n")
    _write_file(ws_b / "conc_pkg_b" / "__init__.py", "VAL = 'B'\n")

    a_entered = threading.Event()
    b_done = threading.Event()
    errors: list[BaseException] = []

    def _worker_a() -> None:
        try:
            with WorkspaceImportScope([ws_a]):
                mod = importlib.import_module("conc_pkg_a")
                sub = importlib.import_module("conc_pkg_a.sub")
                assert mod.VAL == "A" and sub.SUB == 1
                a_entered.set()
                assert b_done.wait(timeout=5)
                # Neither ws_b nor a second ws_a exiting may evict Thread A's active modules.
                assert sys.modules.get("conc_pkg_a") is mod
                assert sys.modules.get("conc_pkg_a.sub") is sub
                assert str(ws_a.resolve()) in sys.path
        except BaseException as exc:
            errors.append(exc)

    def _worker_b() -> None:
        try:
            assert a_entered.wait(timeout=5)
            # Different workspace entering/exiting must not evict active ws_a modules.
            with WorkspaceImportScope([ws_b]):
                assert importlib.import_module("conc_pkg_b").VAL == "B"
                assert "conc_pkg_a" in sys.modules
            # Same workspace entering/exiting must keep refcount > 0 for Thread A.
            with WorkspaceImportScope([ws_a]):
                assert importlib.import_module("conc_pkg_a").VAL == "A"
            assert "conc_pkg_a" in sys.modules
            assert str(ws_a.resolve()) in sys.path
        except BaseException as exc:
            errors.append(exc)
        finally:
            b_done.set()

    t_a = threading.Thread(target=_worker_a)
    t_b = threading.Thread(target=_worker_b)
    t_a.start()
    t_b.start()
    t_a.join(timeout=10)
    t_b.join(timeout=10)
    assert not errors, errors
    assert "conc_pkg_a" not in sys.modules
    assert "conc_pkg_a.sub" not in sys.modules
    assert "conc_pkg_b" not in sys.modules
    assert str(ws_a.resolve()) not in sys.path
    assert str(ws_b.resolve()) not in sys.path


def test_workspace_import_scope_cleans_stale_parent_package_attr(tmp_path: Path) -> None:
    ws_parent = tmp_path / "ws_stale_parent"
    ws_child = tmp_path / "ws_stale_child"
    _write_file(ws_parent / "stale_ns" / "base.py", "BASE = 1\n")
    _write_file(ws_child / "stale_ns" / "extra.py", "EXTRA = 2\n")

    with WorkspaceImportScope([ws_parent]):
        parent_mod = importlib.import_module("stale_ns")
        assert importlib.import_module("stale_ns.base").BASE == 1
        with WorkspaceImportScope([ws_child]):
            extra_mod = importlib.import_module("stale_ns.extra")
            assert extra_mod.EXTRA == 2
            assert getattr(parent_mod, "extra", None) is extra_mod
        assert "stale_ns.extra" not in sys.modules
        assert not hasattr(parent_mod, "extra")
    assert "stale_ns" not in sys.modules


def test_override_pythonpath_and_clean_child_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws1 = tmp_path / "ovr1"
    ws2 = tmp_path / "ovr2"
    ws1.mkdir()
    ws2.mkdir()
    assert active_pythonpath_override() is None
    with override_pythonpath([ws1]):
        assert active_pythonpath_override() == (str(ws1.resolve()),)
        with override_pythonpath([ws2]):
            assert active_pythonpath_override() == (str(ws2.resolve()),)
        assert active_pythonpath_override() == (str(ws1.resolve()),)
    assert active_pythonpath_override() is None

    monkeypatch.setenv("PYTHONPATH", str(ws1.resolve()))
    stripped = clean_child_environment(preserve_host_pythonpath=False)
    assert "PYTHONPATH" not in stripped

    with WorkspaceImportScope([ws1]):
        preserved = clean_child_environment(preserve_host_pythonpath=True)
        expected = filtered_pythonpath_value()
        if expected:
            assert preserved.get("PYTHONPATH") == expected
            assert str(ws1.resolve()) not in preserved["PYTHONPATH"].split(os.pathsep)
        else:
            assert "PYTHONPATH" not in preserved


def test_workspace_import_scope_prunes_deactivated_roots_and_skips_empty_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import corsi.substrate.process.pythonpath as pythonpath_mod

    ws1 = tmp_path / "prune_1"
    ws2 = tmp_path / "prune_2"
    ws1.mkdir()
    ws2.mkdir()
    resolved_1 = ws1.resolve()
    resolved_2 = ws2.resolve()

    with WorkspaceImportScope([ws1]):
        assert resolved_1 in pythonpath_mod._known_workspace_roots
    assert resolved_1 not in pythonpath_mod._known_workspace_roots

    with WorkspaceImportScope([ws2]):
        assert resolved_2 in pythonpath_mod._known_workspace_roots
    assert resolved_2 not in pythonpath_mod._known_workspace_roots

    calls: list[str] = []
    monkeypatch.setattr(importlib, "invalidate_caches", lambda: calls.append("called"))
    with WorkspaceImportScope(()):
        assert active_pythonpath() == ()
    assert calls == []
