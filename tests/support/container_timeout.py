# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Owned task cleanup after interruption of a supervised worker."""

import json
import time


class ContainerWorker:
    @staticmethod
    def run(payload):
        from corsi.substrate.sandbox.client import client_from_environment

        return client_from_environment().execute(payload)


def assert_outer_timeout_cleanup(tmp_path, monkeypatch, *, broker_type, image):
    from corsi.kernel.dispatch.worker import ProcessExecutor
    from tests.support.container_resources import assert_owned_removed
    from tests.support.sandbox_broker import service

    secret = "acceptance-timeout-secret-" * 2
    secret_file = tmp_path / "auth"
    secret_file.write_text(secret)
    broker = broker_type(
        tmp_path / "broker",
        secret,
        {
            "fixture": dict(
                llm=dict(
                    api_key="synthetic",
                    base_url="http://127.0.0.1:9/v1",
                    model_name="fixture",
                    max_tokens=16,
                ),
                max_calls=2,
                timeout=1,
            )
        },
        [image],
    )
    payload = dict(
        run_id="timeout-test",
        execution_id="task",
        task_id="one",
        profile="container",
        deadline=time.time() + 30,
        image=image,
        argv=[
            "/opt/corsi-env/bin/python",
            "-c",
            "import time; print('interrupted-task-started', flush=True); time.sleep(60)",
        ],
        files={},
        result_paths=[],
        gateway_ref="fixture",
    )
    try:
        with service(broker) as url:
            monkeypatch.setenv("CORSI_BROKER_URL", url)
            monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret_file))
            executor = ProcessExecutor(tmp_path / "executions")
            result = executor.execute(
                "outer",
                dict(module="tests.support.container_timeout", name="ContainerWorker"),
                "run",
                [payload],
                timeout=3,
            )
            assert result["reason"] == "timeout"
            receipt = broker.logs("timeout-test", "task")
            assert receipt["cleanup_confirmed"]
            scopes = [
                json.loads(path.read_text()) for path in (tmp_path / "executions").glob("*/sandbox-scopes/*.json")
            ]
            (scope,) = scopes
            assert (scope["run_id"], scope["execution_id"]) == ("timeout-test", "task")
            assert scope["cleanup_confirmed"]
            (state_path,) = broker.directory.glob("*.json")
            state = json.loads(state_path.read_text())
            assert (state["run_id"], state["execution_id"]) == ("timeout-test", "task")
            resources = state["resource_ids"]
            assert resources.keys() == receipt["resources"].keys() == {"task", "gateway", "network"}
            assert all(resources.values())
            assert_owned_removed([dict(type="task_container", resources=resources)])
            return receipt
    finally:
        for path in (tmp_path / "broker").glob("*.json"):
            record = json.loads(path.read_text())
            broker.delete(record["run_id"], record["execution_id"])
