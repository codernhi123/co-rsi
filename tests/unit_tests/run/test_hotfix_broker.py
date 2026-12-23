# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A revised optimizer rejects pinned local Broker identity under external env."""

from types import SimpleNamespace

import pytest

from corsi.application.broker_environment import hotfix_environment


def test_revised_worker_rejects_pinned_local_broker_with_external_environment(tmp_path, monkeypatch):
    from corsi.application.experiment import plan_experiment
    from corsi.substrate.storage._archive_storage import durable_publish, encode_json
    from tests.support.paths import PROJECT

    config = plan_experiment(PROJECT / "examples/searchqa/recipe.yaml", tmp_path / "input")["recipe"]
    root = tmp_path / "hotfix/brokers"
    root.mkdir(parents=True)
    durable_publish(root / "optimize-2.json", encode_json(dict(identity="pinned-local")))
    monkeypatch.setenv("CORSI_BROKER_URL", "http://external-broker")
    monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(tmp_path / "external-auth"))
    kernel = SimpleNamespace(
        archive=SimpleNamespace(directory=tmp_path),
        cancelled=lambda: False,
        operators=config["orchestrator"]["operators"],
        round_configuration=SimpleNamespace(components={"optimize": 2}, worker=lambda role: config["worker"]),
        hotfix_environments={("optimize", 2): {"CORSI_BROKER_URL": "cached-local"}},
    )
    with pytest.raises(ValueError, match="recorded local Broker"):
        hotfix_environment(kernel, "optimize")
