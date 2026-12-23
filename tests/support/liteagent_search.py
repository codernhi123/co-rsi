# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LiteAgent integration scenes and an alternate instruction seed."""

from dataclasses import replace

import pytest

from corsi.harness.registry import HARNESSES
from tests.support.synthetic_dataset import install_synthetic_dataset, set_offline_models


@pytest.fixture
def offline_scene(monkeypatch):
    monkeypatch.setitem(
        HARNESSES,
        "liteagent",
        replace(
            HARNESSES["liteagent"],
            target="tests.unit_tests.harness.liteagent.local_execution:LocalMethodTarget",
        ),
    )
    for name in ("searchqa", "hotpotqa"):
        install_synthetic_dataset(monkeypatch, name)
    set_offline_models(monkeypatch)


def materialize_alternate(destination, **options):
    import yaml

    from corsi.harness.liteagent import materialize_benchmark

    root = materialize_benchmark(destination, **options)
    (root / "prompts/system.md").rename(root / "prompts/alternate.md")
    config = yaml.safe_load((root / "agent.yaml").read_text())
    config["prompts"]["system"] = "prompts/alternate.md"
    (root / "agent.yaml").write_text(yaml.safe_dump(config))
    return root
