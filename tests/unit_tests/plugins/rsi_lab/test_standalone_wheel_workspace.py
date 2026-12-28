# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify standalone corsi-lab can boot and serve APIs from an empty workspace directory."""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from corsi.application.init import init_project
from corsi.lab.server import make_server
from corsi.lab.tools import rsi_lab_api

pytestmark = pytest.mark.unit


def test_standalone_server_serves_empty_workspace(tmp_path: Path) -> None:
    empty_ws = tmp_path / "empty-workspace"
    empty_ws.mkdir()
    server = make_server(empty_ws, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for route in ("/", "/host-bridge.js"):  # test-lint: allow-loop (checks static routes served by single live server)
            with urllib.request.urlopen(base + route, timeout=10) as resp:
                assert resp.status == 200
                assert resp.read()

        with urllib.request.urlopen(base + "/api/meta", timeout=10) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert meta["success"] is True
            assert meta["runtime"] == "standalone"
            assert meta["capabilities"]["assistant"] is True

        with urllib.request.urlopen(base + "/api/bootstrap", timeout=10) as resp:
            bootstrap = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert bootstrap["success"] is True
            assert bootstrap["experiments"] == []
            assert bootstrap["operators"]

        with urllib.request.urlopen(base + "/api/runs", timeout=10) as resp:
            runs = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert runs["success"] is True
            assert runs["runs"] == []

        with urllib.request.urlopen(base + "/api/overview", timeout=10) as resp:
            overview = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert overview["success"] is True
    finally:
        server.shutdown()
        server.server_close()
        rsi_lab_api.load_ownership().release_all()


def test_resolve_platform_root_empty_dir_requires_packaged_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = rsi_lab_api.load_core()
    empty_ws = tmp_path / "workspace"
    empty_ws.mkdir()

    assert core.resolve_platform_root(str(empty_ws)) == empty_ws.resolve()

    monkeypatch.setattr(core, "_package_catalog_dir", lambda: None)
    with pytest.raises(core.LabError) as exc_info:
        core.resolve_platform_root(str(empty_ws))
    assert exc_info.value.code == "PLATFORM_ROOT_INVALID"


def test_standalone_empty_workspace_start_run_preview_prepare_and_resume(tmp_path: Path) -> None:
    core = rsi_lab_api.load_core()
    empty_ws = tmp_path / "empty-ws"
    empty_ws.mkdir()
    init_project(directory=empty_ws)

    preview = core.start_run(
        empty_ws,
        {"run_name": "demo-standalone", "experiment": "recipe.yaml", "dry_run": True},
    )
    assert preview["success"] is True
    assert preview["dry_run"] is True
    assert preview["image"] == "宿主 CLI"
    prepare_cmd = next(cmd for cmd in preview["commands"] if cmd["step"] == "prepare")
    run_cmd = next(cmd for cmd in preview["commands"] if cmd["step"] == "run")
    assert prepare_cmd["host"] is True
    assert run_cmd["host"] is True
    assert prepare_cmd["argv"][:3] == [sys.executable, "-m", "corsi"]
    assert "docker" not in prepare_cmd["argv"][0]
    assert prepare_cmd["argv"][prepare_cmd["argv"].index("--config") + 1] == str(empty_ws / "recipe.yaml")
    assert "/opt/corsi/" not in prepare_cmd["display"]

    core.save_model_env(
        empty_ws,
        {"api_key": "sk-test", "base_url": "http://127.0.0.1:9", "model": "mock-model"},
    )
    launch = dict(run_name="demo-standalone", experiment="recipe.yaml", steps=["prepare"], dry_run=False, confirm=True)
    if sys.platform == "win32":
        with pytest.raises(core.LabError, match="WSL2") as error:
            core.start_run(empty_ws, launch)
        assert error.value.code == "STANDALONE_PLATFORM"
        assert not core.read_jobs(empty_ws)["jobs"]
        assert not (empty_ws / "local_runs/demo-standalone").exists()
        return
    launched = core.start_run(empty_ws, launch)
    assert launched["success"] is True
    thread = core._PIPELINES.get("demo-standalone")
    if thread is not None:
        thread.join(timeout=60)
        assert not thread.is_alive()

    job = core.read_jobs(empty_ws)["jobs"]["demo-standalone"]
    assert job["status"] == "completed", job.get("error")
    assert job["execution"] == "standalone"
    assert job["host"] is True
    assert (empty_ws / "local_runs" / "demo-standalone" / "experiment").is_dir()
    assert any(row["name"] == "demo-standalone" for row in core.discover_runs(empty_ws))

    resumed_preview = core.start_run(
        empty_ws,
        {
            "run_name": "demo-standalone",
            "experiment": "recipe.yaml",
            "steps": ["run"],
            "dry_run": True,
        },
    )
    assert resumed_preview["image"] == "宿主 CLI"
    assert [cmd["step"] for cmd in resumed_preview["commands"]] == ["run"]
    assert "--resume" in resumed_preview["commands"][0]["argv"]


def test_standalone_empty_workspace_passes_model_env_without_docker_or_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = rsi_lab_api.load_core()
    empty_ws = tmp_path / "empty-ws"
    empty_ws.mkdir()
    init_project(directory=empty_ws)
    core.save_model_env(
        empty_ws,
        {"api_key": "sk-test", "base_url": "http://127.0.0.1:9", "model": "mock-model"},
    )
    captured: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    monkeypatch.setattr(core, "launch_pipeline", lambda *args, **kwargs: captured.append((args, kwargs)))

    result = core.start_run(
        empty_ws,
        {
            "run_name": "searchqa-standalone",
            "experiment": "recipe.yaml",
            "steps": ["prepare", "run"],
            "dry_run": False,
            "confirm": True,
        },
    )
    assert result["success"] is True
    assert result["job"]["execution"] == "standalone"
    assert len(captured) == 1
    env = captured[0][1].get("env")
    assert isinstance(env, dict)
    assert env["CORSI_MODEL_ENV_FILE"] == str(core.model_env_path(empty_ws))


def test_is_standalone_workspace_allows_regular_python_project(tmp_path: Path) -> None:
    core = rsi_lab_api.load_core()
    user_project = tmp_path / "user-python-project"
    user_project.mkdir()
    (user_project / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    assert core._is_standalone_workspace(user_project) is True

    repo_root = tmp_path / "corsi-checkout"
    (repo_root / "corsi").mkdir(parents=True)
    (repo_root / "pyproject.toml").write_text("[project]\nname = 'corsi'\n", encoding="utf-8")
    assert core._is_standalone_workspace(repo_root) is False
