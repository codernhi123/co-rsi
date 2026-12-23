# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Declarations and relative paths through the public Doctor and Recipe entry points."""

import pytest
import yaml

from corsi.application.doctor import diagnose, failed
from corsi.kernel.recipe import RecipeError, load_recipe
from corsi.substrate.configuration import fields
from tests.support.recipe import make_config
from tests.support.recipe_components import Target


def recipe(tmp_path, name, config):
    value = make_config(tmp_path)
    value["target"]["adapter"] = dict(module=__name__, name=name, config=config)
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(value))
    return path


def target_checks(result):
    return [
        c
        for c in result["checks"]
        if c["id"] == "input.resources" and c["evidence"].get("component") == "target.adapter"
    ]


@pytest.mark.usefixtures("local_component_checks")
def test_labels_not_paths_and_absent_declaration_distinguished(tmp_path):
    path = recipe(tmp_path, "NoInputs", {})
    result = diagnose(recipe=path, components=True)
    assert not failed(result["checks"])
    assert target_checks(result)[0]["status"] == "pass"
    assert any(
        c["status"] == "skip" and c["evidence"].get("component") == "evaluation.benchmark"
        for c in result["checks"]
        if c["id"] == "input.resources"
    )


@pytest.mark.usefixtures("local_component_checks")
def test_declared_other_name_checked_and_paths_relative_to_recipe(tmp_path, monkeypatch):
    path = recipe(tmp_path, "DeclaredTarget", dict(dataset_path="input.json"))
    data = tmp_path / "input.json"
    data.write_text("{}")
    monkeypatch.chdir(tmp_path.parent)
    [target] = target_checks(diagnose(recipe=path, components=True))
    assert target["status"] == "pass"
    assert target["evidence"]["checked"] == ["target.adapter.config.dataset_path"]


@pytest.mark.usefixtures("local_component_checks")
def test_invalid_declaration_is_configuration_error(tmp_path):
    path = recipe(tmp_path, "BadDeclaration", {})
    with pytest.raises(RecipeError, match=r"target.adapter.config.input_resources.0.path"):
        load_recipe(path)


def test_default_does_not_claim_component_inputs_checked(tmp_path):
    path = recipe(tmp_path, "DeclaredTarget", dict(dataset_path="missing"))
    result = diagnose(recipe=path)
    assert not failed(result["checks"])
    assert any(
        c["id"] == "input.resources" and c["status"] == "skip" and "not been declared" in c["reason"]
        for c in result["checks"]
    )


@pytest.mark.usefixtures("local_component_checks")
def test_cli_text_identifies_missing_field(tmp_path, capsys):
    from corsi.cli import main

    path = recipe(tmp_path, "DeclaredTarget", dict(dataset_path="missing"))
    assert main(["doctor", "--recipe", str(path), "--components"]) == 1
    output = capsys.readouterr().out
    assert "target.adapter.config.dataset_path: Required input does not exist" in output


class DeclaredTarget(Target):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(train="subset-name", kind="file"), ("dataset_path",))
        result["dataset_path"] = str((base_dir / result["dataset_path"]).resolve())
        return result

    @classmethod
    def input_resources(cls, config):
        return [dict(field="dataset_path", path=config["dataset_path"], kind=config["kind"])]


class NoInputs(Target):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(
            config,
            dict(
                train="subset-name",
                manifest="logical-name",
                environment="production",
                source_dir="logical-dataset",
                python_executable="runtime-label",
            ),
        )

    @classmethod
    def input_resources(cls, config):
        return []


class BadDeclaration(Target):
    @classmethod
    def input_resources(cls, config):
        return [dict(field="dataset", path="relative.json", kind="file")]
