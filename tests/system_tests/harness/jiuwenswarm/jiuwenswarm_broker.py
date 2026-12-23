# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared real Jiuwen Docker/Broker scene using only local model providers."""

import json
import os
import secrets
import socket
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.substrate.sandbox.docker_api import DockerAPI, DockerError
from corsi.substrate.sandbox.service import handler


def broker_address(config):
    return dict(
        config,
        base_url=config["base_url"].replace("127.0.0.1", socket.gethostbyname(socket.gethostname())),
    )


def assert_removed(resources):
    engine = DockerAPI()
    for role, name in resources.items():
        with pytest.raises(DockerError) as error:
            engine.json("GET", f"/networks/{name}" if role == "network" else f"/containers/{name}/json")
        if not (error.value.status == 404):
            raise AssertionError


@contextmanager
def jiuwenswarm_broker(
    tmp_path,
    monkeypatch,
    llm,
    *,
    image=None,
    model_name=None,
    max_calls=10,
    max_tokens=16384,
    timeout=30,
    worker_image=None,
    worker_model=None,
):
    image = image or os.environ.get("CORSI_JIUWEN_TASK_IMAGE")
    if not image:
        pytest.skip("Set CORSI_JIUWEN_TASK_IMAGE to a prepared native Jiuwen Task image")
    model = model_name or llm["model_name"]
    config = dict(broker_address(llm), model_name=model)
    if os.environ.get("CORSI_TEST_MODEL_HOST"):
        config["base_url"] = llm["base_url"].replace("127.0.0.1", os.environ["CORSI_TEST_MODEL_HOST"])
    state = tmp_path / "broker-state"
    secret = secrets.token_urlsafe(48)
    gateways = {
        name: dict(
            llm=dict(config, model_name=name, max_tokens=max_tokens, reasoning_effort="high"),
            max_calls=max_calls,
            timeout=timeout,
        )
        for name in (model, worker_model)
        if name is not None
    }
    broker = ExperimentBroker(state, secret, gateways, sorted({image, worker_image or image}))
    auth = tmp_path / "broker-auth"
    auth.write_text(secret)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler(broker)) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        monkeypatch.setenv("CORSI_BROKER_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(auth))
        try:
            yield SimpleNamespace(broker=broker, state=state, image=image, llm=config)
        finally:
            try:
                for path in state.glob("*.json"):
                    record = json.loads(path.read_text())
                    if not record.get("cleanup_confirmed"):
                        broker.delete(record["run_id"], record["execution_id"])
                    current = broker._load(record["run_id"], record["execution_id"])[1]
                    if not (current["cleanup_confirmed"]):
                        raise AssertionError
                    assert_removed(current["resources"])
            finally:
                server.shutdown()
                thread.join(timeout=5)
