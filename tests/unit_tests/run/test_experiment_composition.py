# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical Agent & Workspace configuration routing, freeze checks, and retired-key rejection."""

from copy import deepcopy

import pytest
import yaml

from corsi.application.experiment import ExperimentError
from corsi.application.recipe.composition import read_document, validate_action, verify_frozen
from corsi.application.recipe.loader import ConfigLoadError, detect_config_kind, infer_strategy, load_config, run_mode
from tests.support.paths import PROJECT
from tests.unit_tests.run.experiment_configurations import configuration

pytestmark = pytest.mark.unit


def test_canonical_agent_configuration_freezes_and_validates_actions(tmp_path):
    cfg = configuration("searchqa", method="gepa", mode="evolution")
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    loaded = load_config(path)
    assert loaded.kind == "agent"
    assert run_mode(loaded.config) == "evolution"
    assert infer_strategy(loaded.config["orchestrator"]) == "gepa"

    resolved = loaded.resolved
    verify_frozen(resolved, resolved["config"])
    assert validate_action(resolved, "run") is True

    baseline_cfg = configuration("searchqa", method="component", mode="baseline")
    assert run_mode(baseline_cfg) == "baseline"
    assert baseline_cfg["orchestrator"] == {"use": "evaluation", "config": {}, "operators": {}}
    assert "scope" not in baseline_cfg


def test_read_document_and_detect_kind_route_agent_and_workspace(tmp_path):
    agent_cfg = configuration("searchqa", mode="baseline")
    agent_path = tmp_path / "agent.yaml"
    agent_path.write_text(yaml.safe_dump(agent_cfg), encoding="utf-8")
    _, doc, _ = read_document(agent_path, limit_kib=256)
    assert detect_config_kind(doc) == "agent"

    ws_loaded = load_config(PROJECT / "tests/fixtures/offline-recipe.yaml")
    assert ws_loaded.kind == "workspace"
    assert "source" in ws_loaded.config["target"]


@pytest.mark.parametrize(
    "legacy_patch,message",
    [
        ({"schema_version": 3}, "Unknown field|schema_version"),
        ({"extends": "base.yaml"}, "extends"),
        ({"agent": {"backend": "liteagent"}}, "agent"),
        ({"mode": "baseline"}, "Unknown field|mode"),
        ({"benchmark": {"use": "searchqa"}}, "Unknown field|benchmark"),
        ({"transfer": {"from": "archived/run"}}, "Unknown field|transfer|expected fields"),
    ],
)
def test_legacy_top_level_keys_and_inheritance_are_rejected(tmp_path, legacy_patch, message):
    base = yaml.safe_load((PROJECT / "tests/fixtures/liteagent-isolated-baseline/searchqa.yaml").read_text())
    bad = deepcopy(base)
    if "agent" in legacy_patch:
        bad.pop("target")
    bad.update(legacy_patch)
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(bad), encoding="utf-8")
    with pytest.raises((ConfigLoadError, ExperimentError, ValueError), match=message):
        load_config(path)
