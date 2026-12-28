# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
import subprocess
import sys

import pytest
import yaml

from corsi.application.experiment import ExperimentError, load_experiment
from corsi.kernel.recipe import RecipeError, load_recipe
from tests.support.paths import PROJECT


def _ace_yaml_text():
    from tests.unit_tests.run.experiment_configurations import configuration

    doc = configuration(benchmark="searchqa", method="ace", harness="liteagent")
    return yaml.safe_dump(doc, sort_keys=False)


def test_experiment_yaml_size_limit_in_bytes(tmp_path):
    prefix = _ace_yaml_text().encode() + "\n# 注释".encode()
    content = prefix.ljust(256 * 1024, b" ")
    path = tmp_path / "experiment.yaml"
    path.write_bytes(content)
    assert load_experiment(path)["config"]["target"]["kind"] == "agent"
    path.write_bytes(content + b" ")
    with pytest.raises(ExperimentError, match="256 KiB"):
        load_experiment(path)


@pytest.mark.parametrize("field", ["scope.search"])
def test_formal_loader_names_legacy_fields_before_reading_them(tmp_path, field):
    document = {"target": {"kind": "agent", "backend": "liteagent"}}
    if "." in field:
        owner, key = field.split(".")
        document[owner] = {key: "missing.yaml"}
    else:
        document[field] = "missing.yaml"
    with pytest.raises(ExperimentError, match=field.replace(".", r"\.") + ".*expected fields"):
        load_experiment(tmp_path / "new.yaml", content=yaml.safe_dump(document).encode())


def _load_lab_module(monkeypatch):
    import importlib.util

    tool = PROJECT / "plugins/rsi-lab/tools/rsi_lab_core.py"
    spec = importlib.util.spec_from_file_location("lab_single_experiment", tool)
    lab = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lab)
    monkeypatch.setattr(lab, "_framework_python", lambda _root: sys.executable)
    return lab


def _anchored_ace_yaml():
    raw = _ace_yaml_text()
    config = yaml.safe_load(raw)
    stage_timeout = config["loop"]["stage_timeout"]
    exec_timeout = config["evaluation"]["execution_timeout"]
    if raw.index(f"  stage_timeout: {stage_timeout}") < raw.index(f"  execution_timeout: {exec_timeout}"):
        raw = raw.replace(f"  stage_timeout: {stage_timeout}", f"  stage_timeout: &timeout {stage_timeout}", 1)
        raw = raw.replace(f"  execution_timeout: {exec_timeout}", "  execution_timeout: *timeout", 1)
    else:
        raw = raw.replace(f"  execution_timeout: {exec_timeout}", f"  execution_timeout: &timeout {exec_timeout}", 1)
        raw = raw.replace(f"  stage_timeout: {stage_timeout}", "  stage_timeout: *timeout", 1)
    if "  runtime:\n" not in raw:
        raw = raw.replace("    runtime:\n", "    runtime:\n      <<: &options {upstream_stream: false}\n", 1)
    else:
        raw = raw.replace("  runtime:\n", "  runtime:\n    <<: &options {upstream_stream: false}\n", 1)
    return raw.replace("\nworker:\n", "\nworker:\n  <<: [*options, {max_turns: 15}]\n", 1), config


def test_lab_cli_and_recipe_share_anchor_semantics(tmp_path, recipe_config, monkeypatch):
    lab = _load_lab_module(monkeypatch)
    raw, config = _anchored_ace_yaml()
    flow = config["orchestrator"]
    path = tmp_path / "experiment.yaml"
    path.write_text(raw)
    cli = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-m",
                "corsi",
                "agent",
                "plan",
                "--config",
                str(path),
                "--format",
                "json",
            ],
            text=True,
        )
    )
    lab_preview = lab._check_yaml_schema(PROJECT, path, content=raw, details=True)
    assert lab_preview["surface"] == cli["effective"]["scope"]
    selected = cli["effective"]["operators"]["optimize"]
    assert selected["name"] == "ACEPlaybookUpdater"
    assert lab_preview["effective"]["operators"]["optimize"] == selected["module"] + "." + selected["name"]
    assert cli["config"]["worker"]["max_turns"] == 1
    assert cli["config"]["evaluation"]["execution_timeout"] == cli["config"]["loop"]["stage_timeout"]
    assert cli["config"]["orchestrator"] == load_experiment(path)["config"]["orchestrator"]
    assert cli["config"]["orchestrator"]["use"] == flow["use"]
    assert cli["effective"]["operators"]["diagnose"]["config"]["optimization_object"] == {
        "kind": "instruction",
        "paths": ["prompts/system.md"],
    }

    recipe_path = tmp_path / "recipe.yaml"
    recipe = yaml.safe_dump(recipe_config)
    recipe = recipe.replace("loop:\n", "loop:\n  <<: {max_attempts: 12}\n", 1)
    recipe_path.write_text(recipe)
    assert (
        load_recipe(recipe_path, components=False).config["loop"]["max_attempts"]
        == recipe_config["loop"]["max_attempts"]
    )
    recipe_path.write_text(recipe.replace("<<: {max_attempts: 12}", "<<: {max_attempts: 12, max_attempts: 3}"))
    with pytest.raises(RecipeError):
        load_recipe(recipe_path, components=False)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("\nworker:\n", "\nworker:\n  max_turns: 2\n"),
        ("{max_turns: 15}", "{max_turns: 15, max_turns: 10}"),
    ],
)
def test_lab_cli_and_recipe_reject_duplicate_yaml_keys(tmp_path, monkeypatch, old, new):
    lab = _load_lab_module(monkeypatch)
    raw, _ = _anchored_ace_yaml()
    path = tmp_path / "experiment.yaml"
    path.write_text(raw)
    invalid = raw.replace(old, new, 1)
    with pytest.raises(ExperimentError, match="unique strings"):
        load_experiment(path, content=invalid.encode())
    with pytest.raises(lab.LabError, match="unique strings"):
        lab._check_yaml_schema(PROJECT, path, content=invalid)
