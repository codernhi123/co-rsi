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
