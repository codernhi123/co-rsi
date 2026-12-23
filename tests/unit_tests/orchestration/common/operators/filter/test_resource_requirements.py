# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted YAML declarations and candidate resource boundaries."""

import pytest

from corsi.application.evolution import compile_policy
from corsi.application.experiment import load_experiment
from tests.support.paths import PROJECT

EXPERIMENT = PROJECT / "tests/fixtures/evolution/resources.yaml"


def test_filter_requirements_preserved_and_hidden_entries_not_required():
    # Exercise the compiler that resolves this fixture's Filter binding against canonical scope.
    config = load_experiment(EXPERIMENT)["config"]
    config["scope"].update(editable=["tool"], readonly=[], modules={})
    _, operators = compile_policy(config, [], config["target"]["components"])
    assert operators["filter"].get("name") == "ResourceGuard" or operators["filter"].get("use") == "resource_guard"
    assert "prompts/system.md" not in operators["filter"]["config"].get("required_entries", {})
    config["orchestrator"]["operators"]["filter"] = dict(
        use="resource_guard", config=dict(required_entries={"tools/shell.py": True})
    )
    _, operators = compile_policy(config, [], config["target"]["components"])
    assert operators["filter"]["config"]["required_entries"]["tools/shell.py"] is True
    config["orchestrator"]["operators"]["filter"] = dict(use="novelty_and_minibatch_guard")
    with pytest.raises(
        ValueError,
        match="Executable resource evolution requires ResourceGuard composition",
    ):
        compile_policy(config, [], config["target"]["components"])
