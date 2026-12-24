# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Linux Docker/Broker transport, public Experiment flow, local HTTP only."""

import base64
import json
import os
import threading
import time
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import yaml

from corsi.adapters.shared.broker_task import ExperimentClient
from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.substrate.sandbox.docker_api import DockerAPI
from corsi.substrate.sandbox.payload import decode_files
from tests.support.benchmark_sources import searchqa_source as searchqa_source_fixture
from tests.support.container_resources import address, assert_removed
from tests.support.liteagent_http import provider
from tests.support.sandbox_broker import SECRET, service
from tests.unit_tests.run.experiment_configurations import write_config

pytestmark = [
    pytest.mark.skipif(not os.environ.get("CORSI_TASK_IMAGE"), reason="Requires a prepared Docker image"),
    pytest.mark.live_env,
]

__all__ = ["searchqa_source_fixture"]


def gateway(llm):
    return dict(
        llm=dict(llm, model_name="target-test", max_tokens=16384, reasoning_effort="high"),
        max_calls=10,
        timeout=5,
    )


@pytest.mark.parametrize(
    "model,upstream_stream",
    [pytest.param("chat-fixture", True, id="sse"), pytest.param("openai/gpt-fixture", False, id="json")],
)
def test_liteagent_workers_use_chat_in_process_and_container(
    tmp_path,
    monkeypatch,
    model,
    upstream_stream,
):
    import asyncio

    from corsi.adapters.worker.client import AgentClient

    image = os.environ.get("CORSI_WORKER_TEST_IMAGE")
    if not image:
        pytest.skip("Requires an image containing the current native Worker entry")
    with provider(host="0.0.0.0") as (llm, calls):
        policy = gateway(address(llm))
        policy["llm"]["model_name"] = model
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {model: policy}, [image])
        with service(broker) as url:
            secret = tmp_path / "auth"
            secret.write_text(SECRET)
            for name, value in dict(
                CORSI_BROKER_URL=url,
                CORSI_BROKER_SECRET_FILE=str(secret),
                MODEL_NAME=model,
                OPENAI_API_KEY=llm["api_key"],
                OPENAI_BASE_URL=llm["base_url"],
            ).items():
                monkeypatch.setenv(name, value)
            config = dict(
                model_api="chat_completions" if upstream_stream else "auto",
                max_turns=1,
                timeout=30,
                reasoning_effort="high",
                upstream_stream=upstream_stream,
            )
            host = asyncio.run(AgentClient(**config).invoke(instruction="Answer with 42."))
            resources = dict(memory_mib=896, cpus=1.5, pids=320)
            container = asyncio.run(
                AgentClient(
                    **config,
                    container_image=image,
                    container_resources=resources,
                    model_request_timeout=4,
                ).invoke(instruction="Answer with 42.")
            )
        assert host["error"] is None and container["error"] is None
        assert host["output"].strip() == container["output"].strip() == "42"
        assert [call["_test_path"] for call in calls] == ["/v1/chat/completions"] * 2
        assert [call["model"] for call in calls] == [model.removeprefix("openai/")] * 2
        assert all(call.get("stream", False) is upstream_stream for call in calls)
        assert all(call["reasoning_effort"] == "high" for call in calls)
        for result in (host, container):
            assert result["agent_usage"]["complete"]
            assert result["agent_usage"]["call_count"] == 1
            assert result["agent_usage"]["usage"] == dict(input_tokens=4, output_tokens=2)
        assert host.get("sandbox") is None
        (receipt_path,) = (tmp_path / "broker").glob("*.json")
        receipt = json.loads(receipt_path.read_bytes())
        assert receipt["execution_id"] == container["sandbox"]["execution_id"]
        assert receipt["cleanup_confirmed"]
        assert receipt["container_resources"] == resources
        assert_removed(DockerAPI(), receipt["resources"])


def test_ahe_native_worker_edits_scoped_files_in_real_container(tmp_path, monkeypatch):
    import asyncio

    from corsi.adapters.worker.client import AgentClient

    image = os.environ.get("CORSI_WORKER_TEST_IMAGE")
    if not image:
        pytest.skip("Requires an image containing the current native Worker entry")
    parent = "parent-snapshot"
    with provider(host="0.0.0.0", editing=True) as (llm, calls):
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {"target-test": gateway(address(llm))}, [image])
        with service(broker) as url:
            secret = tmp_path / "auth"
            secret.write_text(SECRET)
            for name, value in {
                "CORSI_BROKER_URL": url,
                "CORSI_BROKER_SECRET_FILE": str(secret),
                "CORSI_WORKER_RUN_ID": "ahe-container-worker-acceptance",
                "CORSI_WORKER_PARENT": parent,
                "MODEL_NAME": "target-test",
            }.items():
                monkeypatch.setenv(name, value)
            client = AgentClient(
                container_image=image,
                model_api="chat_completions",
                reasoning_effort="high",
                upstream_stream=True,
                edit_max_turns=3,
                edit_timeout=60,
                max_turns=1,
            )
            result = asyncio.run(
                client.invoke(
                    operation="edit",
                    instruction="Write updated to the editable file.",
                    files={"editable.txt": b"before", "readonly.txt": b"preserved"},
                    editable=["editable.txt"],
                    scope=dict(editable_globs=["editable.txt"], readonly_globs=["readonly.txt"], no_access_globs=[]),
                )
            )
        assert result["error"] is None
        assert result["files"] == {"editable.txt": b"updated", "readonly.txt": b"preserved"}
        assert result["sandbox"]["parent"] == parent
        assert result["records"][0]["committed"]
        assert result["agent_usage"]["complete"]
        assert result["agent_usage"]["call_count"] == len(calls) == 2
        records = list((tmp_path / "broker").glob("*.json"))
        assert len(records) == 1
        receipt = json.loads(records[0].read_bytes())
        assert receipt["execution_id"] == result["sandbox"]["execution_id"]
        assert receipt["cleanup_confirmed"]
        assert_removed(DockerAPI(), receipt["resources"])


def test_cancelling_one_native_worker_leaves_another_run_live(tmp_path, monkeypatch):
    import asyncio

    from corsi.adapters.worker.client import AgentClient

    image = os.environ.get("CORSI_WORKER_TEST_IMAGE")
    if not image:
        pytest.skip("Requires an image containing the current native Worker entry")
    slow_entered, release_slow = threading.Event(), threading.Event()

    def reply(response):
        if "SLOW_RUN" in json.dumps(calls[-1]["messages"]):
            slow_entered.set()
            release_slow.wait(10)

    async def exercise():
        client = AgentClient(container_image=image, reasoning_effort="high", max_turns=1, timeout=30)
        monkeypatch.setenv("CORSI_WORKER_RUN_ID", "slow-worker")
        slow = asyncio.create_task(client.invoke(instruction="SLOW_RUN"))
        try:
            assert await asyncio.to_thread(slow_entered.wait, 15)
            monkeypatch.setenv("CORSI_WORKER_RUN_ID", "fast-worker")
            fast = asyncio.create_task(client.invoke(instruction="FAST_RUN"))
            await asyncio.sleep(0)
            slow.cancel()
            result = await fast
            assert result["error"] is None and result["output"].strip() == "42"
            with pytest.raises(asyncio.CancelledError):
                await slow
        finally:
            release_slow.set()
            if not slow.done():
                slow.cancel()
                await asyncio.gather(slow, return_exceptions=True)

    with provider(host="0.0.0.0", transform=reply) as (llm, calls):
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {"target-test": gateway(address(llm))}, [image])
        with service(broker) as url:
            secret = tmp_path / "auth"
            secret.write_text(SECRET)
            monkeypatch.setenv("CORSI_BROKER_URL", url)
            monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
            monkeypatch.setenv("MODEL_NAME", "target-test")
            asyncio.run(exercise())
        records = [json.loads(path.read_bytes()) for path in (tmp_path / "broker").glob("*.json")]
        assert {record["run_id"] for record in records} == {"slow-worker", "fast-worker"}
        assert len(calls) == 2
        for record in records:
            assert record["cleanup_confirmed"]
            assert_removed(DockerAPI(), record["resources"])


@pytest.mark.parametrize("recovery_point", ["running", "delivery"])
def test_managed_native_worker_recovery_uses_execution_ownership(tmp_path, monkeypatch, recovery_point):
    from corsi.kernel.dispatch.worker import ProcessExecutor

    image = os.environ.get("CORSI_WORKER_TEST_IMAGE")
    if not image:
        pytest.skip("Requires an image containing the current native Worker entry")
    entered, release = threading.Event(), threading.Event()

    def delay_first(response):
        if recovery_point == "running" and len(calls) == 1:
            entered.set()
            release.wait(20)

    with provider(host="0.0.0.0", transform=delay_first) as (llm, calls):
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {"target-test": gateway(address(llm))}, [image])
        with service(broker) as url:
            secret = tmp_path / "auth"
            secret.write_text(SECRET)
            for name, value in {
                "CORSI_BROKER_URL": url,
                "CORSI_BROKER_SECRET_FILE": str(secret),
                "CORSI_WORKER_RUN_ID": "managed-native-recovery",
                "MODEL_NAME": "target-test",
            }.items():
                monkeypatch.setenv(name, value)
            executor = ProcessExecutor(tmp_path / "executions")
            operator = dict(module=__name__, name="NativeWorkerRecoveryProbe")
            marker = tmp_path / "delivery-taken"
            args = [image, str(marker)] if recovery_point == "delivery" else [image]

            def cancelled():
                return entered.is_set() or marker.is_file()

            try:
                first = executor.execute("first", operator, "run", args, timeout=30, cancelled=cancelled)
            finally:
                release.set()
            recovered = executor.recover("first")
            assert len(calls) == 1
            records = list((tmp_path / "broker").glob("*.json"))
            assert len(records) == 1
            old = json.loads(records[0].read_bytes())
            assert old["cleanup_confirmed"]
            assert_removed(DockerAPI(), old["resources"])
            assert first["status"] == recovered["status"] == "failed"
            assert "value" not in recovered
            if recovery_point == "delivery":
                assert marker.read_text() == old["execution_id"]
                assert "result" in old
            replay = executor.execute("replacement", operator, "run", [image], timeout=30)
            assert replay["status"] == "completed" and replay["value"] == "42"
            reopened = ProcessExecutor(tmp_path / "executions")
            assert reopened.recover("replacement") == replay
            assert len(calls) == 2
            receipts = [json.loads(path.read_bytes()) for path in (tmp_path / "broker").glob("*.json")]
            (replacement,) = [row for row in receipts if row["execution_id"] != old["execution_id"]]
            assert replacement["cleanup_confirmed"]
            assert_removed(DockerAPI(), replacement["resources"])


def test_native_worker_model_failure_delivers_no_files_and_releases_resources(tmp_path, monkeypatch):
    import asyncio

    from corsi.adapters.worker.client import AgentClient

    image = os.environ.get("CORSI_WORKER_TEST_IMAGE")
    if not image:
        pytest.skip("Requires an image containing the current native Worker entry")
    with provider(host="0.0.0.0", failures=1, failure_status=401) as (llm, calls):
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {"target-test": gateway(address(llm))}, [image])
        engine = DockerAPI()
        receipts = set()

        def check_new_receipt():
            paths = set((tmp_path / "broker").glob("*.json"))
            (path,) = paths - receipts
            assert receipts <= paths
            receipts.add(path)
            record = json.loads(path.read_bytes())
            assert record["cleanup_confirmed"]
            assert_removed(engine, record["resources"])

        with service(broker) as url:
            secret = tmp_path / "auth"
            secret.write_text(SECRET)
            monkeypatch.setenv("CORSI_BROKER_URL", url)
            monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
            monkeypatch.setenv("MODEL_NAME", "target-test")
            client = AgentClient(container_image=image, reasoning_effort="high", max_turns=1, timeout=30)
            receipt = asyncio.run(
                client.invoke(
                    operation="edit",
                    instruction="Edit the allowed file.",
                    files={"editable.txt": b"original"},
                    editable=["editable.txt"],
                )
            )
            assert receipt["error"] and receipt["files"] == {}
            assert not receipt["agent_usage"]["complete"]
            assert len(calls) == 1
            check_new_receipt()
            recovery = asyncio.run(client.invoke(instruction="Answer with 42."))
            assert recovery["error"] is None and recovery["output"].strip() == "42"
        assert len(calls) == 2
        check_new_receipt()


@pytest.mark.parametrize("settle", [True, False])
@pytest.mark.parametrize("deadline_kill", [False, True])
def test_real_timeout_keeps_late_usage_but_never_late_answer(tmp_path, monkeypatch, settle, deadline_kill):
    image = os.environ["CORSI_TASK_IMAGE"]
    entered = threading.Event()
    release = threading.Event()
    if deadline_kill:
        # Expire the persisted deadline only after a model request really starts.
        # This avoids testing cold Docker startup speed instead of late billing.
        from corsi.substrate.sandbox import broker as lifecycle

        monkeypatch.setattr(
            lifecycle,
            "time",
            SimpleNamespace(
                time=lambda: time.time() + (60 if entered.is_set() else 0),
                monotonic=time.monotonic,
                sleep=time.sleep,
            ),
        )

    def delay(_response):
        entered.set()
        assert release.wait(10), "Broker did not finish the timeout probe"

    with provider(host="0.0.0.0", transform=delay) as (llm, calls):
        broker = ExperimentBroker(tmp_path, SECRET, {"target-test": gateway(address(llm))}, [image])
        broker.gateways["target-test"]["timeout"] = 8
        broker.settlement_seconds = 5 if settle else 0.05
        if settle:
            wait = broker.wait

            def release_during_settlement(run_id, execution_id):
                observation = wait(run_id, execution_id)
                if observation.get("settling"):
                    release.set()
                return observation

            monkeypatch.setattr(broker, "wait", release_during_settlement)
        task_code = """import json
import os
import sys
import urllib.request

request = urllib.request.Request(
    os.environ["OPENAI_BASE_URL"] + "/chat/completions",
    json.dumps({"messages": [{"role": "user", "content": "q"}]}).encode(),
    {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
    },
)
with urllib.request.urlopen(request, timeout=float(sys.argv[1])) as response:
    response.read()
print("LATE_ANSWER_MUST_NOT_BE_ACCEPTED")
"""
        task = dict(
            config=dict(model_name="target-test", max_tokens=128, reasoning_effort="high"),
            max_turns=1,
            upstream_stream=True,
        )
        request = dict(
            run_id="timeout-acceptance",
            execution_id=uuid.uuid4().hex,
            task_id="one",
            profile="container",
            deadline=time.time() + 30,
            image=image,
            argv=["/opt/corsi-env/bin/python", "-c", task_code, "8" if deadline_kill else "0.1"],
            files={"corsi-task-request.json": base64.b64encode(json.dumps(task).encode()).decode()},
            result_paths=[],
            gateway_ref="target-test",
        )
        with service(broker) as url:
            try:
                observed = ExperimentClient(url, SECRET).execute(request)
            finally:
                release.set()
        result = observed["result"]
        assert observed["cleanup_confirmed"] and result["exit_code"] != 0
        assert result["timed_out"] is deadline_kill
        (record_path,) = tmp_path.glob("*.json")
        record = json.loads(record_path.read_bytes())
        assert (record["run_id"], record["execution_id"]) == (request["run_id"], request["execution_id"])
        assert record["deadline"] == request["deadline"]
        audit = json.loads(decode_files(result["audit"])["corsi-gateway-audit.json"])
        assert len(calls) == len(audit["records"]) == 1 and calls[0]["stream"]
        assert b"LATE_ANSWER_MUST_NOT_BE_ACCEPTED" not in base64.b64decode(result["logs"])
        if settle:
            assert audit["records"][0]["usage"]["total_tokens"] == 6
        else:
            assert audit["records"][0]["usage"] is None
            assert audit["records"][0]["error_kind"] == "unsettled"
        assert_removed(DockerAPI(), observed["resources"])


@contextmanager
def owned_broker_service(broker):
    """Close the test server, then reclaim resources even after CLI interruption."""
    try:
        with service(broker) as url:
            yield url
    finally:
        for path in broker.directory.glob("*.json"):
            record = json.loads(path.read_bytes())
            if not record["cleanup_confirmed"]:
                receipt = broker.delete(record["run_id"], record["execution_id"])
                assert receipt["cleanup_confirmed"]
                assert_removed(broker.engine, record["resources"])


def test_public_gepa_baseline_evolution_frozen_transfer_with_real_broker(tmp_path, monkeypatch, searchqa_source):
    import re
    import shutil
    import subprocess
    import sys

    from corsi.application.verify_experiment_pair import verify
    from corsi.report.reporting import read_report

    dataset = {}
    from corsi.adapters.benchmark.searchqa import data

    source = data.definition()
    cache = tmp_path / "cache"
    shutil.copytree(searchqa_source, cache / source["cache_key"])
    fixture = tmp_path / "fixture-runtime"
    fixture.mkdir()
    (fixture / "sitecustomize.py").write_text(
        f"from corsi.adapters.benchmark.searchqa import data\ndata.definition = lambda: {source!r}\n"
    )
    monkeypatch.syspath_prepend(str(fixture))
    dataset["dataset_cache"] = cache

    def run_experiment(output, *, evaluate_only=False, config=None, resume=False, audit_final=False, transfer=None):
        command = [
            sys.executable,
            "-m",
            "corsi",
            "evaluate" if evaluate_only else "run",
            "--output",
            str(output),
            "--format",
            "json",
            "--offline",
        ]
        command += ["--resume"] if resume else ["--config", str(config)]
        if audit_final:
            command += ["--audit-final"]
        if transfer:
            command += ["--from-run", transfer["from"], "--resources", ",".join(transfer["resources"])]
        if not resume:
            command += ["--dataset-cache", str(cache)]
        result = subprocess.run(
            command,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            # Allow the configured evaluation deadline and container teardown on Docker Desktop.
            timeout=options["evaluation"]["total_timeout"] + 30,
            env=dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, sys.path))),
        )
        assert result.returncode == 0, result.stderr or result.stdout
        return json.loads(result.stdout), result.returncode

    image = os.environ["CORSI_TASK_IMAGE"]
    worker_image = os.environ.get("CORSI_WORKER_TEST_IMAGE")
    if not worker_image:
        pytest.skip("Requires an image containing the current LiteAgent Worker entry")
    marker = "BROKER_REUSABLE_RULE"
    calls, workers = [], []
    worker_model = "gpt-worker-fixture"

    def reply(response):
        request = calls[-1]
        text = str(request["messages"])
        if request["model"] == worker_model:
            workers.append(request)
            assert "dev question" not in text and "test question" not in text
            train_ids = re.findall(r"train question (\d+)\?", text)
            assert train_ids
            if "[GEPA: diagnose]" in text:
                content = dict(
                    summary="Improve using Train",
                    findings=[
                        dict(
                            observation="Train failed",
                            hypothesis="Apply a reusable rule",
                            task_ids=[f"train-{train_ids[0]}"],
                            paths=["prompts/system.md"],
                            components=["instruction"],
                            insufficient_evidence="",
                        )
                    ],
                )
            else:
                content = dict(
                    operations=[
                        dict(
                            op="write",
                            path="prompts/system.md",
                            content="Follow the requested format. " + marker,
                        )
                    ]
                )
            response["choices"][0]["message"]["content"] = json.dumps(content)
        else:
            match = re.search(r"(?:train|dev|test) question (\d+)\?", text)
            assert match
            answer = "alias " + match[1]
            response["choices"][0]["message"]["content"] = answer if marker in text else "wrong"

    options = dict(
        benchmark=dict(config=dict(counts=dict(train=2, val=1, test=1))),
        agent=dict(
            target=dict(container_image=image, max_tokens=256, max_turns=1, max_calls=10, timeout=30),
            worker=dict(
                container_image=worker_image,
                max_tokens=4096,
                model_api="auto",
                upstream_stream=False,
            ),
        ),
        evaluation=dict(execution_timeout=60, total_timeout=300),
    )
    base = write_config(tmp_path / "baseline.yaml", mode="baseline", dataset="sampled", overrides=options)
    evolution = write_config(
        tmp_path / "evolution.yaml",
        method="gepa",
        dataset="sampled",
        overrides=dict(
            orchestrator=dict(config=dict(num_epochs=1, reflection_minibatch_size=1)),
            **options,
        ),
    )
    with provider(host="0.0.0.0", transform=reply) as (llm, recorded):
        calls = recorded
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
            WORKER_MODEL_NAME=worker_model,
        ).items():
            monkeypatch.setenv(key, value)
        gateways = {name: gateway(address(llm)) for name in ("target-test", worker_model)}
        gateways[worker_model]["llm"]["model_name"] = worker_model
        broker = ExperimentBroker(
            tmp_path / "broker",
            SECRET,
            gateways,
            sorted({image, worker_image}),
        )
        with owned_broker_service(broker) as url:
            secret = tmp_path / "auth"
            secret.write_text(SECRET)
            monkeypatch.setenv("CORSI_BROKER_URL", url)
            monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
            baseline, code = run_experiment(tmp_path / "baseline", config=base, evaluate_only=True)
            assert code == 0 and baseline["metrics"]["correct"] == 0
            assert baseline["usage_context"]["incomplete_usage"] == 0
            assert baseline["usage_context"]["unknown_call_counts"] == 0
            result, code = run_experiment(tmp_path / "evolution", config=evolution, audit_final=True)
            assert code == 0 and result["metrics"]["correct"] == 1
            assert result["usage_context"]["incomplete_usage"] == 0
            assert result["usage_context"]["unknown_call_counts"] == 0
            assert result["usage_context"]["deterministic_grading_records"] > 0
            assert "用量记录不完整" not in (tmp_path / "evolution/README.md").read_text()
            assert verify(tmp_path / "baseline", tmp_path / "evolution", require_complete=True)["passed"]
            before = len(calls)
            _, code = run_experiment(tmp_path / "evolution", resume=True, audit_final=True)
            assert code == 0 and len(calls) == before
            transfer = tmp_path / "transfer.yaml"
            transfer_config = yaml.safe_load(evolution.read_text(encoding="utf-8"))
            transfer_config.pop("scope", None)
            transfer_config.pop("worker", None)
            transfer_config["orchestrator"] = dict(use="evaluation", config={}, operators={})
            transfer_config["loop"]["max_attempts"] = 0
            transfer.write_text(yaml.safe_dump(transfer_config), encoding="utf-8")
            worker_calls = len(workers)
            migrated, code = run_experiment(
                tmp_path / "transfer",
                config=transfer,
                evaluate_only=True,
                transfer={"from": str(tmp_path / "evolution/run"), "resources": ["prompt"]},
            )
            assert code == 0 and migrated["metrics"]["correct"] == 1 and len(workers) == worker_calls
            selected = read_report(tmp_path / "evolution/run")
            transfer_input = tmp_path / "transfer/input"
            imported = json.loads((transfer_input / "transfer-provenance.json").read_bytes())
            assert imported["source_run_id"] == selected["run_id"]
            assert imported["selected_version"] == selected["selected_version"]
            assert (transfer_input / "source/prompts/system.md").read_text() == (
                "Follow the requested format. " + marker
            )
        assert workers
        assert all(call["_test_path"] == "/v1/chat/completions" for call in calls)
        assert all(not call.get("stream", False) and call["reasoning_effort"] == "high" for call in workers)
        assert all(
            call["stream"] and call["max_tokens"] == 256 and call["reasoning_effort"] == "high"
            for call in calls
            if call["model"] == "target-test"
        )
        docker = DockerAPI()
        worker_image_id = docker.json("GET", f"/images/{quote(worker_image, safe='')}/json")["Id"]
        task_image_id = docker.json("GET", f"/images/{quote(image, safe='')}/json")["Id"]
        worker_receipts = 0
        task_receipts = 0
        for path in (tmp_path / "broker").glob("*.json"):
            record = json.loads(path.read_text())
            if ":worker:" in record["execution_id"]:
                worker_receipts += 1
                assert record["image_id"] == worker_image_id
            else:
                task_receipts += 1
                assert record["image_id"] == task_image_id
            assert record["result"]["exit_code"] == 0
            assert record["cleanup_confirmed"]
            assert_removed(docker, record["resources"])
        assert worker_receipts == len(workers)
        assert task_receipts == sum(call["model"] == "target-test" for call in calls)


class NativeWorkerRecoveryProbe:
    @staticmethod
    def run(image, marker=None):
        import asyncio
        from pathlib import Path

        from corsi.adapters.worker.client import AgentClient

        worker = AgentClient(container_image=image, reasoning_effort="high", max_turns=1, timeout=30)
        result = asyncio.run(worker.invoke(instruction="Answer with 42."))
        if result["error"]:
            raise RuntimeError(result["error"])
        if marker is not None:
            Path(marker).write_text(result["sandbox"]["execution_id"])
            time.sleep(60)
        return result["output"].strip()


@pytest.mark.parametrize(
    ("capture_artifacts", "artifact_limit"),
    [(False, None), (True, None), (True, 8)],
    ids=["inline-only", "full-artifacts", "truncated-optional-log"],
)
def test_real_broker_resources_through_public_baseline(
    tmp_path,
    monkeypatch,
    searchqa_source,
    capture_artifacts,
    artifact_limit,
):
    import shutil
    import subprocess
    import sys

    from corsi.adapters.benchmark.searchqa import data

    source = data.definition()
    cache = tmp_path / "cache"
    shutil.copytree(searchqa_source, cache / source["cache_key"])
    fixture = tmp_path / "fixture-runtime"
    fixture.mkdir()
    (fixture / "sitecustomize.py").write_text(
        f"from corsi.adapters.benchmark.searchqa import data\ndata.definition = lambda: {source!r}\n"
    )
    monkeypatch.syspath_prepend(str(fixture))
    image = os.environ["CORSI_TASK_IMAGE"]
    resources = dict(memory_mib=768, cpus=1, pids=256)
    configuration = write_config(
        tmp_path / "baseline.yaml",
        mode="baseline",
        dataset="sampled",
        overrides=dict(
            agent=dict(
                target=dict(
                    container_image=image,
                    max_tokens=256,
                    max_turns=1,
                    max_calls=10,
                    timeout=30,
                    model_request_timeout=5,
                    container_resources=resources,
                    gateway_binding="evaluation-target",
                    **({"execution_artifacts": {}} if capture_artifacts else {}),
                    **({"max_artifact_bytes": artifact_limit} if artifact_limit is not None else {}),
                )
            ),
            benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1))),
        ),
    )
    with provider(host="0.0.0.0") as (llm, calls):
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
        ).items():
            monkeypatch.setenv(key, value)
        broker = ExperimentBroker(
            tmp_path / "broker",
            SECRET,
            {"evaluation-target": gateway(address(llm))},
            [image],
        )
        with owned_broker_service(broker) as url:
            secret = tmp_path / "auth"
            secret.write_text(SECRET)
            monkeypatch.setenv("CORSI_BROKER_URL", url)
            monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "corsi",
                    "evaluate",
                    "--output",
                    str(tmp_path / "result"),
                    "--format",
                    "json",
                    "--offline",
                    "--config",
                    str(configuration),
                    "--dataset-cache",
                    str(cache),
                ],
                cwd=tmp_path,
                capture_output=True,
                text=True,
                timeout=45,
                env=dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, sys.path))),
            )
            assert result.returncode == 0, result.stderr or result.stdout
        assert len(calls) == 1
        (receipt,) = [json.loads(path.read_text()) for path in broker.directory.glob("*.json")]
        assert receipt["container_resources"] == resources
        assert receipt["gateway_ref"] == "evaluation-target"
        assert receipt["cleanup_confirmed"]
        if capture_artifacts:
            (manifest_path,) = (tmp_path / "result").rglob("execution-artifacts/*/manifest.json")
            manifest = json.loads(manifest_path.read_bytes())
            assert manifest["complete"] and manifest["execution_id"] == receipt["execution_id"]
            (log,) = manifest["artifacts"]
            assert log["name"] == "@logs" and log["retained_bytes"] > 0
            if artifact_limit is None:
                assert log["complete"]
            else:
                assert not log["complete"] and log["reason"] == "size_limit"
                assert log["retained_bytes"] == artifact_limit < log["length"]
            root = manifest_path.parents[2]
            archived = [json.loads(row)["event"] for row in (root / "archive.jsonl").read_text().splitlines()]
            (evaluation,) = [event for event in archived if event["kind"] == "evaluation_recorded"]
            assert log["reference"] in evaluation["artifacts"]


@pytest.mark.parametrize(
    ("requested", "ceiling", "expected"),
    [(12, None, 12), (None, None, 11), (12, "11", 0)],
    ids=["explicit-twelve", "default-eleven", "deployment-rejects"],
)
def test_local_target_physical_budget(tmp_path, monkeypatch, searchqa_source, requested, ceiling, expected):
    import shutil

    from corsi.adapters.benchmark.searchqa import data
    from corsi.application.experiment_run import execute

    source = data.definition()
    cache = tmp_path / "cache"
    shutil.copytree(searchqa_source, cache / source["cache_key"])
    fixture = tmp_path / "fixture-runtime"
    fixture.mkdir()
    (fixture / "sitecustomize.py").write_text(
        f"from corsi.adapters.benchmark.searchqa import data\ndata.definition = lambda: {source!r}\n"
    )
    monkeypatch.syspath_prepend(str(fixture))
    image = os.environ["CORSI_TASK_IMAGE"]
    output = tmp_path / "result"
    configuration = write_config(
        tmp_path / "baseline.yaml",
        mode="baseline",
        dataset="sampled",
        overrides=dict(
            agent=dict(
                target=dict(
                    container_image=image,
                    max_turns=expected or 11,
                    timeout=60,
                    **({"max_calls": requested} if requested is not None else {}),
                )
            ),
            benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1))),
        ),
    )
    for key in ("CORSI_BROKER_URL", "CORSI_BROKER_SECRET_FILE", "CORSI_BROKER_MAX_CALLS"):
        monkeypatch.delenv(key, raising=False)
    if ceiling is not None:
        monkeypatch.setenv("CORSI_BROKER_MAX_CALLS", ceiling)

    def continue_until_last_call(response):
        if len(calls) < (expected or 1):
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id=f"step-{len(calls)}",
                            type="function",
                            function=dict(name="shell", arguments=json.dumps({"command": "printf budget-step"})),
                        )
                    ],
                ),
            )

    with provider(host="0.0.0.0", transform=continue_until_last_call) as (origin, calls):
        llm = address(origin)
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME=llm["model_name"],
        ).items():
            monkeypatch.setenv(key, value)
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {}, [image])
        with owned_broker_service(broker) as url:
            secret = tmp_path / "auth"
            secret.write_text(SECRET)

            def prepare(images, capabilities, policy, **kwargs):
                assert images == {image}
                assert policy["gateways"][llm["model_name"]]["max_calls"] == expected
                broker.gateways.update(policy["gateways"])
                return url, secret, {"url": url}

            # Keep automatic selection and policy generation. Supply the already
            # running test Broker in place of the image/daemon provisioning step.
            monkeypatch.setattr("corsi.substrate.sandbox.local_broker.prepare", prepare)
            if ceiling is not None:
                with pytest.raises(ValueError, match="max_calls requested 12; Broker allows 1 through 11"):
                    execute(
                        output,
                        config=configuration,
                        dataset_cache=cache,
                        offline=True,
                        evaluate_only=True,
                        local_broker=True,
                    )
                assert broker.gateways == {}
            else:
                _, status = execute(
                    output,
                    config=configuration,
                    dataset_cache=cache,
                    offline=True,
                    evaluate_only=True,
                    local_broker=True,
                )
                assert status == 0
                (receipt_path,) = broker.directory.glob("*.json")
                receipt = json.loads(receipt_path.read_bytes())
                assert receipt["cleanup_confirmed"]
                assert_removed(broker.engine, receipt["resources"])
                (archive,) = output.rglob("archive.jsonl")
                facts = [
                    json.loads((archive.parent / ref["path"]).read_bytes())
                    for line in archive.read_text().splitlines()
                    for event in [json.loads(line)["event"]]
                    if event["kind"] == "usage_recorded"
                    for ref in event["artifacts"]
                ]
                (usage,) = [row for row in facts if row["context"]["purpose"] == "target_usage"]
                assert usage["call_count"] == expected
                assert usage["usage"]["known_tokens"] == 6 * expected
        assert len(calls) == expected
