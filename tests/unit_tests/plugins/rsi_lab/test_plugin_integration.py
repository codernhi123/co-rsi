# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Installation isolation and upgrade invariants at the Jiuwen plugin boundary."""

import importlib.util
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

from tests.support.paths import PROJECT


def test_api_and_chat_tools_share_only_their_own_installed_core(tmp_path, monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "openjiuwen.core.foundation.tool",
        SimpleNamespace(Tool=object, ToolCard=object),
    )
    tools = PROJECT / "corsi/lab/tools"
    cores = []

    def load(stem, installation, directory):
        spec = importlib.util.spec_from_file_location(installation + stem, directory / f"{stem}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    for installation in ("first", "second"):  # test-lint: allow-loop (installs two instances to verify cross-instance isolation)
        directory = tmp_path / installation
        directory.mkdir()
        for name in (
            "rsi_lab_api",
            "rsi_lab_core",
            "rsi_lab_models",
            "rsi_lab_records",
            "rsi_lab_game",
            "rsi_lab_local_model",
            "rsi_lab_run_tool",
            "rsi_lab_monitor_tool",
            "rsi_lab_catalog_tool",
        ):
            shutil.copyfile(tools / f"{name}.py", directory / f"{name}.py")
        api = load("rsi_lab_api", installation, directory)
        core = api.load_core()
        assert Path(core.__file__).resolve().parent == directory.resolve()
        assert api.load_core() is core
        local_model = core._local_model_module()
        assert Path(local_model.__file__).resolve().parent == directory.resolve()
        for stem in ("rsi_lab_run_tool", "rsi_lab_monitor_tool", "rsi_lab_catalog_tool"):
            assert load(stem, installation, directory)._core() is core
        cores.append(core)
    assert cores[0] is not cores[1]
    assert cores[0]._local_model_module() is not cores[1]._local_model_module()


def test_upgrade_preserves_instance_settings_and_is_repeatable(tmp_path):
    spec = importlib.util.spec_from_file_location("rsi_deploy_test", PROJECT / "plugins/rsi-lab/deploy.py")
    deploy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deploy)
    source = tmp_path / "release"
    source.mkdir()
    for relative in deploy.REQUIRED_FILES:
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("release", encoding="utf-8")
    (source / "manifest.json").write_text('{"id":"rsi-lab"}')
    (source / "extension.yaml").write_text("id: rsi-lab\n")
    (source / "config.yaml").write_text('platform_root: ""\n')
    destination = tmp_path / "application_plugins/rsi-lab"
    assert deploy.install(destination, source=source)["status"] == "installed"
    settings = "enabled: false\nplatform_root: /my/platform\n"
    (destination / "config.yaml").write_text(settings)
    (source / "extension.py").write_text("updated release")
    updated = deploy.install(destination, source=source, upgrade=True)
    assert updated["status"] == "updated" and updated["backup"]
    assert (destination / "config.yaml").read_text() == settings
    assert (destination / "extension.py").read_text() == "updated release"
    assert deploy.install(destination, source=source, upgrade=True)["status"] == "unchanged"


def test_real_source_deploy_installs_and_isolates_local_model_module(tmp_path):
    spec = importlib.util.spec_from_file_location("rsi_real_deploy_test", PROJECT / "plugins/rsi-lab/deploy.py")
    deploy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deploy)

    dest = tmp_path / "rsi-lab-installed"
    outcome = deploy.install(dest)
    assert outcome["status"] == "installed"
    assert (dest / "tools/rsi_lab_local_model.py").is_file()

    api_spec = importlib.util.spec_from_file_location("deployed_rsi_lab_api", dest / "tools/rsi_lab_api.py")
    deployed_api = importlib.util.module_from_spec(api_spec)
    api_spec.loader.exec_module(deployed_api)
    deployed_core = deployed_api.load_core()

    local_model = deployed_core._local_model_module()
    assert Path(local_model.__file__).resolve().is_relative_to(dest.resolve())
    rows, warnings = deployed_core.list_model_templates(tmp_path)
    assert rows == [] and warnings == []


def test_deployed_plugin_runs_with_corsi_blocked_in_isolated_python(tmp_path):
    """Deploy via deploy.py and exercise core RPC routes with find_spec('corsi') is None."""
    import json
    import subprocess

    spec = importlib.util.spec_from_file_location("rsi_zero_corsi_deploy", PROJECT / "plugins/rsi-lab/deploy.py")
    deploy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deploy)

    assert deploy.BUNDLED_RECORDS in deploy.REQUIRED_FILES
    dest = tmp_path / "rsi-lab-plugin"
    outcome = deploy.install(dest)
    assert outcome["status"] == "installed"
    assert (dest / deploy.BUNDLED_RECORDS).is_file()

    workspace = tmp_path / "workspace"
    (workspace / "examples" / "demo").mkdir(parents=True)
    (workspace / "examples" / "demo" / "recipe.yaml").write_text("name: demo\n", encoding="utf-8")
    (workspace / "corsi" / "application" / "catalog").mkdir(parents=True)
    (workspace / "corsi" / "application" / "catalog" / "catalog.yaml").write_text(
        (PROJECT / "corsi/application/catalog/catalog.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    home = tmp_path / "home"
    run_dir = workspace / "local_runs" / "sample" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "run-format.json").write_text(
        json.dumps({"schema_version": 1, "record_format": "recipe-v1-benchmark-v2", "framework_version": "0.1.0"}),
        encoding="utf-8",
    )
    (run_dir / "archive.jsonl").write_text("", encoding="utf-8")
    (run_dir / "run-owner.json").write_text(
        json.dumps({"pid": 999999, "execution_mode": "container", "entry_source": "lab"}),
        encoding="utf-8",
    )

    script = """
import importlib.abc, importlib.util, json, os, sys
from pathlib import Path

class BlockCorsi(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "corsi" or fullname.startswith("corsi."):
            raise ModuleNotFoundError("No module named 'corsi' (blocked)", name=fullname)
        return None

sys.meta_path.insert(0, BlockCorsi())
try:
    found = importlib.util.find_spec("corsi")
except ModuleNotFoundError:
    found = None
assert found is None, f"expected corsi blocked, got {found}"

dest = Path(sys.argv[1])
workspace = Path(sys.argv[2])
os.environ["CORSI_HOME"] = sys.argv[3]

api_spec = importlib.util.spec_from_file_location("isolated_api", dest / "tools/rsi_lab_api.py")
api = importlib.util.module_from_spec(api_spec)
api_spec.loader.exec_module(api)

boot = api.dispatch("GET", "/api/bootstrap", {"light": "1"}, default_root=str(workspace))
assert boot["success"], boot
runs = api.dispatch("GET", "/api/runs", {"light": "1"}, default_root=str(workspace))
assert runs["success"], runs
assert any(r["name"] == "sample" for r in runs["runs"]), runs
detail = api.dispatch("GET", "/api/run", {"name": "sample"}, default_root=str(workspace))
assert detail["success"], detail
catalog = api.dispatch("GET", "/api/examples-catalog", {}, default_root=str(workspace))
assert catalog["success"] and catalog["count"] > 0, catalog
preflight = api.dispatch("GET", "/api/example-preflight", {"example": "swebench"}, default_root=str(workspace))
assert preflight["success"], preflight
stop = api.dispatch("POST", "/api/stop", {}, {"name": "missing-run"}, default_root=str(workspace))
assert stop["success"] is False and stop["code"] == "JOB_NOT_FOUND", stop
delete_dry = api.dispatch(
    "POST", "/api/delete", {}, {"name": "sample", "dry_run": "1"}, default_root=str(workspace)
)
assert delete_dry["success"], delete_dry
delete_real = api.dispatch(
    "POST", "/api/delete", {}, {"name": "sample", "confirm": "1"}, default_root=str(workspace)
)
assert delete_real["success"], delete_real
assert not (workspace / "local_runs" / "sample").exists()
print(json.dumps({"ok": True, "examples": catalog["count"]}))
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", script, str(dest), str(workspace), str(home)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True and payload["examples"] > 0
