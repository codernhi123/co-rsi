# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA Recipe configuration shared by recovery and screening tests."""

import yaml

from tests.support.paths import PROJECT
from tests.support.recipe import make_config


def make_gepa_config(tmp_path):
    config = make_config(tmp_path)
    overlay = yaml.safe_load((PROJECT / "corsi/algorithm/gepa/recipe.yaml").read_text())
    config["orchestrator"] = overlay["orchestrator"]
    config["orchestrator"]["config"] = dict(overlay["orchestrator"]["config"], max_metric_calls=14)
    config["loop"].update(overlay["loop"])
    seed = tmp_path / "seed/prompts/system.md"
    seed.parent.mkdir(parents=True)
    seed.write_text("root")
    config["target"]["include"] = ["prompts/system.md"]
    config["scope"]["editable"] = ["prompts/system.md"]
    config["target"]["adapter"] = dict(module="tests.unit_tests.algorithm.gepa.gepa_scoring", name="Target")
    config["evaluation"]["benchmark"]["module"] = "tests.unit_tests.algorithm.gepa.gepa_scoring"
    config["worker"]["client"] = dict(module="tests.unit_tests.algorithm.gepa.gepa_scoring", name="Model")
    return config
