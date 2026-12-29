# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Keep the selected Harness template independent of the mutation CLI."""

import importlib.util
import shutil
from pathlib import Path

import yaml

from tests.support.paths import PROJECT


def test_harness_template_drives_the_preview_and_run(tmp_path, monkeypatch):
    project = PROJECT
    tool = project / "plugins/rsi-lab/tools/rsi_lab_core.py"
    spec = importlib.util.spec_from_file_location("rsi_lab_harness_test", tool)
    core = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(core)
    shutil.copytree(
        project / "corsi",
        tmp_path / "corsi",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    monkeypatch.setattr(core, "list_operators", lambda _: [{"name": "agentic_mutator"}])
    monkeypatch.setattr(core, "_image_python", lambda _: "/opt/corsi-env/bin/python")

    from tests.unit_tests.run.experiment_configurations import configuration

    base = "examples/searchqa/recipe.yaml"
    template = tmp_path / base
    template.parent.mkdir(parents=True, exist_ok=True)
    jiuwen_prompt = configuration(
        benchmark="searchqa",
        method="component",
        harness="jiuwenswarm",
        overrides={"scope": {"editable": ["prompt"], "readonly": ["skill", "config"], "modules": {"instructions": ["prompts/system.md"]}}},
    )
    template.write_text(yaml.safe_dump(jiuwen_prompt, sort_keys=False), encoding="utf-8")
    catalog_path = tmp_path / "corsi/application/catalog/catalog.yaml"
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(
        yaml.safe_dump({"configurations": {"searchqa/recipe.yaml": base}, "artifacts": {}}, sort_keys=False),
        encoding="utf-8",
    )
    catalog = {entry["path"]: entry for entry in core.list_experiments(tmp_path)}
    assert catalog[base]["backend"] == "jiuwenswarm"
    assert catalog[base]["scope"]["rules"][0]["path"] == "prompts/system.md"
    assert catalog[base]["method_availability"]["gepa"]["available"]

    form = dict(base=base, name="try-jiuwen", max_attempts=1, training_mode="attempts", agent_backend="codex")
    preview = core.create_experiment(tmp_path, {**form, "action": "preview-yaml"})
    config = yaml.safe_load(preview["content"])
    assert config["target"]["backend"] == "jiuwenswarm"
    assert config["target"]["environment"] == "/opt/corsi-backends/jiuwenswarm"
    draft = tmp_path / "expanded.yaml"
    draft.write_text(preview["content"], encoding="utf-8")
    assert core._check_yaml_schema(tmp_path, draft, content=draft.read_text())["editable"] == ["prompts/system.md"]

    saved = core.create_experiment(tmp_path, form)
    planned = core.start_run(tmp_path, {"run_name": "try-jiuwen", "experiment": saved["path"]})
    assert planned["image"] == "宿主 CLI"
    prepare = next(command for command in planned["commands"] if command["step"] == "prepare")
    assert Path(prepare["argv"][prepare["argv"].index("--config") + 1]) == tmp_path / saved["path"]
    container_planned = core.start_run(
        tmp_path, {"run_name": "try-jiuwen-img", "experiment": saved["path"], "image": "corsi-liteagent:latest"}
    )
    assert container_planned["image"] == "corsi-liteagent:latest"
    container_prepare = next(command for command in container_planned["commands"] if command["step"] == "prepare")
    assert f"/opt/corsi/{saved['path']}" in container_prepare["argv"]
    method_form = dict(
        base=base,
        name="try-jiuwen-gepa",
        method="gepa",
        max_attempts=1,
        training_mode="attempts",
        action="preview-yaml",
    )
    prompt_preview = yaml.safe_load(core.create_experiment(tmp_path, method_form)["content"])
    assert prompt_preview["target"]["backend"] == "jiuwenswarm"
    assert prompt_preview["orchestrator"]["use"] == "population"
    assert prompt_preview["loop"]["max_attempts"] == 1
    assert "max_iterations" not in prompt_preview["orchestrator"]["config"]
    draft.write_text(yaml.safe_dump(prompt_preview), encoding="utf-8")
    assert core._check_yaml_schema(tmp_path, draft, content=draft.read_text())["editable"] == ["prompts/system.md"]
