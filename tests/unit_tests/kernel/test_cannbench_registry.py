# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CANN task uses the same generic catalog as other artifact tasks."""

from pathlib import Path

import pytest
import yaml

from corsi.orchestration.registry import RegistryError, builtin_registry


def test_cannbench_task_resolves_generic_implementations():
    registry = builtin_registry()
    task = Path(__file__).resolve().parents[3] / "examples/cannbench/config/operators.yaml"
    bindings = yaml.safe_load(task.read_text())
    assert registry.list(scope="specialized") == ()
    for stage, binding in bindings.items():
        entry = registry.resolve(stage, binding["use"])
        assert entry.scope == "generic"
        assert not entry.module.endswith(".cannbench")


@pytest.mark.parametrize(
    "stage,name",
    [
        ("diagnose", "cannbench_plan"),
        ("optimize", "cannbench_implement"),
        ("optimize", "cannforge_product"),
        ("filter", "cannbench_product"),
        ("gate", "cannbench_product"),
    ],
)
def test_retired_cann_specific_operators_are_not_selectable(stage, name):
    with pytest.raises(RegistryError, match="Unknown operator"):
        builtin_registry().resolve(stage, name)
