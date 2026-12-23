# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Broker wiring for existing local-provider Docker acceptance scenarios."""

import json
import os
from contextlib import contextmanager

import pytest

from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.substrate.sandbox.docker_api import DockerAPI, DockerError
from tests.support.sandbox_broker import SECRET, service
from tests.unit_tests.run.synthetic_benchmark_plan import synthetic_source_plan


@pytest.fixture(name="experiment_broker_scene")
def experiment_broker_scene(tmp_path, monkeypatch, request):
    if not os.environ.get("CORSI_TASK_IMAGE"):
        pytest.skip("Requires an explicit Docker task image")
    state = tmp_path / "broker-state"
    broker = ExperimentBroker(state, SECRET, {}, [os.environ["CORSI_TASK_IMAGE"]])
    original = request.module.provider

    @contextmanager
    def provider(*args, **kwargs):
        from tests.support.container_resources import address

        with original(*args, **kwargs) as (llm, calls):
            for model in (llm["model_name"], "target-test"):
                broker.gateways[model] = dict(llm=dict(address(llm), model_name=model), max_calls=10, timeout=5)
            yield llm, calls

    monkeypatch.setattr(request.module, "provider", provider)
    secret = tmp_path / "broker-auth"
    secret.write_text(SECRET)
    synthetic_source_plan(monkeypatch)
    with service(broker) as url:
        monkeypatch.setenv("CORSI_BROKER_URL", url)
        monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
        monkeypatch.setenv("CORSI_TEST_BROKER_STATE", str(state))
        try:
            yield broker
        finally:
            for path in state.glob("*.json"):
                record = json.loads(path.read_text())
                broker.delete(record["run_id"], record["execution_id"])
                for role, name in record["resources"].items():
                    with pytest.raises(DockerError) as error:
                        DockerAPI().json(
                            "GET",
                            f"/networks/{name}" if role == "network" else f"/containers/{name}/json",
                        )
                    if not (error.value.status == 404):
                        raise AssertionError
