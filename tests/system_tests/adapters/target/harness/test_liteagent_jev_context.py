# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify Broker service configuration reaches the LiteAgent JEV middleware."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from corsi.adapters.target.harness.liteagent import run_target
from corsi.harness.liteagent import materialize
from corsi.substrate.sandbox.gateways import local
from tests.support.liteagent_http import provider

pytestmark = pytest.mark.replay_e2e


def test_broker_target_routes_jev_service_to_live_middleware(tmp_path, monkeypatch):
    calls = []

    class JevEndpoint(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get("Authorization"), body))
            # Omit model_id so the decision must use the injected runtime identity.
            payload = b'{"probabilities": [0.95, 0.05]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    source = materialize(tmp_path / "candidate")
    with (source / "agent.yaml").open("a", encoding="utf-8") as config:
        config.write("\nrails: [jev_gate]\n")
    working = tmp_path / "working"
    working.mkdir()
    with ThreadingHTTPServer(("127.0.0.1", 0), JevEndpoint) as jev_server:
        thread = Thread(target=jev_server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            monkeypatch.setenv(
                "CORSI_TASK_SERVICES",
                json.dumps(
                    {
                        "jev": {
                            "endpoint": f"http://127.0.0.1:{jev_server.server_port}/predict",
                            "model_id": "broker-jev-model",
                            "token": "broker-jev-test-token",
                        }
                    }
                ),
            )
            with provider() as (llm, model_calls):
                # Substitute the container network address with the loopback model.
                monkeypatch.setattr(local, "TASK_MODEL_ADDRESS", llm["base_url"])
                monkeypatch.setattr(local, "TASK_MODEL_TOKEN", llm["api_key"])
                result = run_target(
                    dict(config=llm, max_turns=3, timeout=30),
                    "Return the answer",
                    source,
                    working,
                    lambda event: None,
                )
        finally:
            jev_server.shutdown()
            thread.join()

    assert result["error"] is None
    assert result["output"] == "42"
    assert len(model_calls) == 1
    [(path, authorization, payload)] = calls
    assert (path, authorization) == ("/predict", "Bearer broker-jev-test-token")
    assert payload["public_input"]["category"] == "jev_before_final"
    [decision] = [
        step["record"] for step in result["steps"] if step.get("record", {}).get("kind") == "jev_gate_decision"
    ]
    assert decision["model_id"] == "broker-jev-model"
    assert decision["action"] == "accept"
