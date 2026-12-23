# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified configuration detection, schema_version rejection, and polymorphic target loading."""

import hashlib
import importlib.util
import json
from copy import deepcopy

import pytest
import yaml

from corsi.application.doctor import diagnose, failed
from corsi.application.experiment import ExperimentError
from corsi.application.recipe.composition import verify_frozen
from corsi.application.recipe.loader import (
    ConfigLoadError,
    detect_config_kind,
    detect_config_kind_from_path,
    load_config,
)
from corsi.cli import main as cli_main
from corsi.kernel.recipe import RecipeError, normalize_recipe
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def _load_check_module():
    path = PROJECT / "scripts/agent_lint/check.py"
    spec = importlib.util.spec_from_file_location("corsi_agent_lint_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _minimal_agent_doc():
    return {
        "name": "unified-agent-test",
        "target": {
            "kind": "agent",
            "backend": "codex",
            "system_prompt": "",
            "runtime": {
                "container_image": "corsi-codex:0.172.0",
                "reasoning_effort": "high",
                "max_calls": 2,
                "allow_web_search": False,
                "timeout": 60,
                "model_only_network": True,
                "trusted_model_gateway": True,
                "upstream_stream": True,
            },
        },
        "orchestrator": {"use": "evaluation", "operators": {}},
        "loop": {"max_attempts": 0, "run_seed": 42, "stage_timeout": 300, "max_retries": 0, "budget": {}},
        "evaluation": {
            "benchmark": {
                "use": "hello_world",
                "config": {"seed": 42, "counts": {"test": 1}},
            },
            "repetitions": 1,
            "execution_timeout": 90,
            "grading_timeout": 10,
        },
    }


def _minimal_workspace_doc(recipe_config, *, with_kind: bool = True):
    doc = deepcopy(recipe_config)
    doc.pop("schema_version", None)
    if with_kind:
        doc["target"] = {**doc["target"], "kind": "workspace"}
    else:
        doc["target"] = {k: v for k, v in doc["target"].items() if k != "kind"}
    return doc


@pytest.mark.parametrize(
    ("mapping", "expected"),
    [
        ({"target": {"kind": "agent", "backend": "liteagent"}}, "agent"),
        ({"target": {"kind": "workspace", "source": "seed"}}, "workspace"),
    ],
)
def test_detect_config_kind_routes_polymorphic(mapping, expected):
    assert detect_config_kind(mapping) == expected


@pytest.mark.parametrize(
    ("mapping", "match"),
    [
        ([], "mapping"),
        ({}, "declare target"),
        ({"target": {"kind": "unknown"}}, "target.kind"),
        ({"agent": {"backend": "liteagent"}}, "Top-level 'agent'"),
        ({"target": {"source": "seed"}}, "target.kind"),
    ],
)
def test_detect_config_kind_rejects_invalid_inputs(mapping, match):
    with pytest.raises(ConfigLoadError, match=match):
        detect_config_kind(mapping)


def test_load_config_handles_agent_and_workspace_without_schema_version(tmp_path, recipe_config):
    agent_path = tmp_path / "agent.yaml"
    agent_doc = _minimal_agent_doc()
    agent_doc["worker"] = {
        "api_key_env": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_BASE_URL",
        "model_env": "WORKER_MODEL_NAME",
        "max_tokens": 1024,
        "max_turns": 1,
        "timeout": 60,
    }
    agent_path.write_text(yaml.safe_dump(agent_doc, sort_keys=False), encoding="utf-8")

    loaded_agent = load_config(agent_path)
    assert loaded_agent.kind == "agent"
    assert "schema_version" not in loaded_agent.config
    assert loaded_agent.config["target"]["backend"] == "codex"
    assert loaded_agent.config["target"]["runtime"]["container_image"] == "corsi-codex:0.172.0"
    assert loaded_agent.config["worker"]["model_env"] == "WORKER_MODEL_NAME"

    legacy_agent = tmp_path / "legacy-agent.yaml"
    legacy_agent.write_text(
        yaml.safe_dump({"agent": {"backend": "codex"}}, sort_keys=False),
        encoding="utf-8",
    )
    with pytest.raises(ConfigLoadError, match="Top-level 'agent'"):
        load_config(legacy_agent)

    workspace_path = tmp_path / "workspace.yaml"
    workspace_doc = _minimal_workspace_doc(recipe_config, with_kind=True)
    workspace_path.write_text(yaml.safe_dump(workspace_doc, sort_keys=False), encoding="utf-8")

    loaded_ws = load_config(workspace_path, components=False)
    assert loaded_ws.kind == "workspace"
    assert "schema_version" not in loaded_ws.config
    assert "kind" not in loaded_ws.config["target"]
    assert detect_config_kind_from_path(workspace_path) == "workspace"


def test_conflicts_and_strict_frozen_enforcement(tmp_path, recipe_config):
    legacy_targets = _minimal_agent_doc()
    legacy_targets["agent"] = {"backend": "codex"}
    both_path = tmp_path / "legacy-target.yaml"
    both_path.write_text(yaml.safe_dump(legacy_targets, sort_keys=False), encoding="utf-8")
    with pytest.raises(ExperimentError, match="experiment.agent"):
        load_config(both_path)

    bad_version = _minimal_agent_doc()
    bad_version["schema_version"] = 99
    bad_path = tmp_path / "bad-version.yaml"
    bad_path.write_text(yaml.safe_dump(bad_version, sort_keys=False), encoding="utf-8")
    with pytest.raises(ExperimentError, match="schema_version"):
        load_config(bad_path)

    bad_frozen = {**_minimal_workspace_doc(recipe_config, with_kind=False), "schema_version": 2}
    with pytest.raises(RecipeError, match="schema_version"):
        normalize_recipe(bad_frozen, base_dir=tmp_path, components=False, frozen=True)

    user_schema = {**_minimal_workspace_doc(recipe_config, with_kind=False), "schema_version": 1}
    with pytest.raises(RecipeError, match="schema_version"):
        normalize_recipe(user_schema, base_dir=tmp_path, components=False, frozen=False)

    wrong_kind_ws = {
        **_minimal_workspace_doc(recipe_config, with_kind=False),
        "target": {**recipe_config["target"], "kind": "agent"},
    }
    with pytest.raises(RecipeError, match="target.kind"):
        normalize_recipe(wrong_kind_ws, base_dir=tmp_path, components=False, frozen=True)

    with pytest.raises(ExperimentError, match="Frozen experiment"):
        verify_frozen({"config": {"name": "a"}, "sha256": "deadbeef"}, {"name": "a"})

    wire = {"name": "a"}
    digest = hashlib.sha256(json.dumps(wire, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    with pytest.raises(ExperimentError, match="Frozen experiment"):
        verify_frozen({"config": wire, "sha256": digest}, {"name": "b"})


def test_unified_cli_and_doctor_support_config_and_legacy_aliases(tmp_path, recipe_config, monkeypatch, capsys):
    ws_path = tmp_path / "ws.yaml"
    ws_path.write_text(
        yaml.safe_dump(_minimal_workspace_doc(recipe_config, with_kind=True), sort_keys=False),
        encoding="utf-8",
    )
    out_dir = tmp_path / "run-via-config"
    code = cli_main(["prepare", "--config", str(ws_path), "--output", str(out_dir), "--format", "json"])
    assert code == 0
    prepared_cfg = json.loads(capsys.readouterr().out)
    assert prepared_cfg["status"] == "prepared"
    assert prepared_cfg["root_id"]

    out_legacy = tmp_path / "run-via-recipe"
    code_legacy = cli_main(
        ["prepare", "--recipe", str(ws_path), "--output", str(out_legacy), "--format", "json"]
    )
    assert code_legacy == 0
    prepared_legacy = json.loads(capsys.readouterr().out)
    assert prepared_legacy["status"] == "prepared"
    assert prepared_legacy["root_id"] == prepared_cfg["root_id"]

    doc_ws = diagnose(config=ws_path)
    assert not failed(doc_ws["checks"])

    agent_path = tmp_path / "agent.yaml"
    agent_path.write_text(
        yaml.safe_dump(_minimal_agent_doc(), sort_keys=False),
        encoding="utf-8",
    )
    monkeypatch.setenv("CORSI_OFFLINE", "1")
    doc_agent = diagnose(config=agent_path, offline=True)
    assert any(item["id"] == "config.data" and item["status"] == "pass" for item in doc_agent["checks"])
    doc_alias = diagnose(experiment=agent_path, offline=True)
    assert any(item["id"] == "config.data" and item["status"] == "pass" for item in doc_alias["checks"])


def test_jev_4b_model_rsi_passes_full_component_load():
    loaded = load_config(PROJECT / "examples/jev_model_rsi/jev_4b_model_rsi.yaml", components=True)
    assert loaded.kind == "workspace"
    assert loaded.warnings == []


def test_semantic_lint_gate_passes_examples_and_catches_broken_or_warned(tmp_path, recipe_config):
    check = _load_check_module()
    assert check.example_config_semantic_diagnostics(PROJECT) == []

    fake_root = tmp_path / "repo"
    (fake_root / "examples/demo").mkdir(parents=True)
    broken = fake_root / "examples/demo/broken.yaml"
    broken.write_text("schema_version: 99\ntarget:\n  kind: agent\n", encoding="utf-8")

    warned_doc = _minimal_workspace_doc(recipe_config, with_kind=True)
    warned_doc["scope"] = {"editable": [], "readonly": [], "no_access": []}
    warned = fake_root / "examples/demo/warned.yaml"
    warned.write_text(yaml.safe_dump(warned_doc, sort_keys=False), encoding="utf-8")

    issues = check.example_config_semantic_diagnostics(fake_root)
    assert any("examples/demo/broken.yaml EXAMPLE_CONFIG_SEMANTIC" in item for item in issues)
    assert any("examples/demo/warned.yaml EXAMPLE_CONFIG_SEMANTIC [WARN]" in item for item in issues)
