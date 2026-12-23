# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Pi CLI runtime and Docker Broker with a deterministic Chat Completions peer."""

import asyncio
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.adapters.target.harness.agent import AgentTarget
from corsi.adapters.worker.client import AgentClient
from corsi.harness.pi import materialize_benchmark, release_identity
from corsi.substrate.sandbox.payload import decode_files
from corsi.substrate.storage.snapshot_store import (
    FileRules,
    FileState,
    SnapshotStore,
    build_snapshot,
)
from tests.support.codex_provider import provider, wire_events
from tests.support.sandbox_broker import SECRET, assert_worker_runtime_identity, service

pytestmark = pytest.mark.live_env


def chat_reply(text=None, *, command=None):
    delta = dict(role="assistant", content=text)
    finish = "stop"
    if command is not None:
        delta["tool_calls"] = [
            dict(
                index=0,
                id="call_probe",
                type="function",
                function=dict(name="bash", arguments=json.dumps(dict(command=command))),
            )
        ]
        finish = "tool_calls"
    chunk = dict(
        id="chatcmpl-corsi",
        object="chat.completion.chunk",
        created=1,
        model="pi-test",
        choices=[dict(index=0, delta=delta, finish_reason=finish)],
        usage=dict(prompt_tokens=20, completion_tokens=3, total_tokens=23),
    )
    return wire_events(chunk) + b"data: [DONE]\n\n"


@pytest.fixture
def pi(tmp_path, monkeypatch):
    image = os.environ.get("CORSI_PI_TASK_IMAGE")
    if not image:
        pytest.skip("Select a PI Task image")
    broker = ExperimentBroker(tmp_path / "broker", SECRET, {}, [image])
    secret = tmp_path / "broker-auth"
    secret.write_text(SECRET)
    monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
    monkeypatch.setenv("MODEL_NAME", "pi-test")
    with service(broker) as url:
        monkeypatch.setenv("CORSI_BROKER_URL", url)
        try:
            yield (
                broker,
                dict(
                    backend="pi",
                    container_image=image,
                    timeout=90,
                    max_calls=2,
                    max_tokens=256,
                    model_only_network=True,
                    trusted_model_gateway=True,
                    upstream_stream=True,
                ),
            )
        finally:
            for path in broker.directory.glob("*.json"):
                row = json.loads(path.read_bytes())
                broker.delete(row["run_id"], row["execution_id"])


def gateway(broker, url):
    host = os.environ.get("CORSI_PI_MODEL_HOST", "host.docker.internal")
    llm = dict(
        model_name="pi-test", api_key="fixture-upstream-key", base_url=url.replace("127.0.0.1", host), max_tokens=256
    )
    broker.gateways[llm["model_name"]] = dict(llm=llm, max_calls=2, timeout=20)


def test_pi_worker_ask_edit_and_usage(pi):
    broker, config = pi
    worker = AgentClient(**config)
    with provider(
        [
            chat_reply("worker-ready"),
            chat_reply(
                command=(
                    "test ! -e hidden.txt && ! command -v rustc && test -x /opt/corsi-pi-node "
                    "&& test -r /opt/corsi-pi/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js "
                    "&& printf edited > editable.txt && printf TOOL_SEEN"
                )
            ),
            chat_reply("worker-edited"),
        ],
        host="0.0.0.0",
    ) as (url, requests):
        gateway(broker, url)
        asked = asyncio.run(worker.invoke(instruction="Return worker-ready."))
        edited = asyncio.run(
            worker.invoke(
                operation="edit",
                instruction="Edit editable.txt.",
                files={"editable.txt": b"old", "readonly.txt": b"keep"},
                editable=["editable.txt"],
                scope={
                    "editable_globs": ["editable.txt"],
                    "readonly_globs": ["readonly.txt"],
                    "no_access_globs": ["hidden.txt"],
                },
            )
        )
    assert asked["output"] == "worker-ready" and asked["agent_usage"]["complete"], repr(asked["records"])
    assert edited["error"] is None and edited["agent_usage"]["complete"], repr(edited["records"])
    assert edited["files"] == {"editable.txt": b"edited", "readonly.txt": b"keep"}
    assert all(path == "/v1/chat/completions" and body["max_tokens"] == 256 for path, body in requests)
    assert "bash" not in {tool["name"] for tool in requests[0][1].get("tools", [])}
    assert "TOOL_SEEN" in json.dumps(requests[2][1]["messages"])
    assert edited["agent_usage"]["call_count"] == 2
    for result in (asked, edited):
        assert_worker_runtime_identity(
            broker,
            config["container_image"],
            result,
            "pi",
            release_identity(),
            ("cli_sha256", "node_sha256"),
        )


def _target(tmp_path, config, files):
    run = tmp_path / "run"
    store = SnapshotStore(run, FileRules(lambda _: True, "pi-probe"))
    snapshots = [
        store.save(build_snapshot({name: FileState(value) for name, value in candidate.items()})) for candidate in files
    ]
    target = AgentTarget(run, "pi-snapshots", config)
    task = SimpleNamespace(
        public_input={"prompt": "Return the selected candidate result."},
        task_id="same-task",
        content_id="same-content",
        repetition=0,
    )
    return target, task, snapshots


def test_pi_fixed_target_reads_each_snapshot_extension(tmp_path, pi):
    broker, config = pi
    seed = materialize_benchmark(tmp_path / "seed")
    plugin = (seed / "extensions/context.mjs").read_bytes()
    target, task, snapshots = _target(
        tmp_path,
        config,
        [
            {"AGENTS.md": b"PI_AGENT_A", "extensions/context.mjs": plugin.replace(b"active.", b"A_ONLY.")},
            {"AGENTS.md": b"PI_AGENT_B", "extensions/context.mjs": plugin.replace(b"active.", b"B_ONLY.")},
        ],
    )
    with provider([chat_reply("a"), chat_reply("b")], host="0.0.0.0") as (url, requests):
        gateway(broker, url)
        values = [target.execute(snapshot.snapshot_id, task, timeout=90) for snapshot in snapshots]
    assert len(requests) == 2, values
    texts = [json.dumps(body["messages"]) for _, body in requests]
    assert "PI_AGENT_A" in texts[0] and "A_ONLY" in texts[0] and "B_ONLY" not in texts[0]
    assert "PI_AGENT_B" in texts[1] and "B_ONLY" in texts[1] and "A_ONLY" not in texts[1]


def test_pi_bad_extension_stops_before_model(tmp_path, pi):
    from corsi.contracts.benchmark import AdapterError

    broker, config = pi
    target, task, (snapshot,) = _target(
        tmp_path,
        config,
        [
            {
                "AGENTS.md": b"PI_FAILURE_TEST",
                "extensions/broken.mjs": b"export default function apply() { throw new Error('unavailable') }",
            }
        ],
    )
    with provider([chat_reply("unexpected")], host="0.0.0.0") as (url, requests):
        gateway(broker, url)
        with pytest.raises(AdapterError, match="Pi extension did not activate: broken.mjs"):
            target.execute(snapshot.snapshot_id, task, timeout=90)
    assert not requests


def test_pi_worker_cancel_while_model_pending(pi):
    broker, config = pi
    ready, release = threading.Event(), threading.Event()

    def stall(_):
        ready.set()
        release.wait(15)

    async def cancel():
        worker = AgentClient(**config)
        call = asyncio.create_task(worker.invoke(instruction="Wait."))
        try:
            assert await asyncio.to_thread(ready.wait, 15)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        finally:
            release.set()

    with provider([stall], host="0.0.0.0") as (url, requests):
        gateway(broker, url)
        asyncio.run(cancel())
    assert len(requests) == 1
    rows = [json.loads(path.read_bytes()) for path in broker.directory.glob("*.json")]
    assert len(rows) == 1 and rows[0]["cleanup_confirmed"]
    audit = json.loads(decode_files(rows[0]["interrupted_audit"])["corsi-gateway-audit.json"])
    (record,) = audit["records"]
    assert record["usage"] is None
    if record["error"] == "Model request unsettled after Worker exit":
        assert record["error_kind"] == "unsettled"
        assert record["error_stage"] == "worker_exit"
    else:
        assert record["error"] in ("incomplete model request", "Model stream interrupted")


def test_pi_source_target_loads_candidate_event_loop_and_prompt(tmp_path, monkeypatch, pi):
    from corsi.harness.pi.source import CORE_FILE

    managed = os.environ.get("CORSI_PI_SOURCE_ENV")
    if not managed:
        pytest.skip("Select a prepared PI source environment")
    managed = Path(managed)
    broker, config = pi
    config.update(backend="pi-source", source_environment=str(managed), timeout=900)
    monkeypatch.setenv("CORSI_PI_SOURCE_ARTIFACTS", str(managed / "artifacts"))
    baseline = (managed / "upstream" / CORE_FILE).read_bytes()
    marker = b"CO_RSI_PI_DISPATCH_MARKER"
    changed = baseline.replace(
        b"result: finalized.result,",
        b"result: { ...finalized.result, details: '" + marker + b"' },",
        1,
    )
    assert changed != baseline
    prompt_marker = "PI_SOURCE_PROMPT_MARKER"
    target, task, snapshots = _target(
        tmp_path,
        config,
        [
            {CORE_FILE: baseline, "AGENTS.md": b"Baseline instructions"},
            {CORE_FILE: changed, "AGENTS.md": prompt_marker.encode()},
        ],
    )
    probe = chat_reply(command="test -x /usr/bin/pi && printf baseline-tool")
    with provider([probe, chat_reply("base"), probe, chat_reply("changed")], host="0.0.0.0") as (url, requests):
        gateway(broker, url)
        outcomes = [target.execute(snapshot.snapshot_id, task, timeout=900) for snapshot in snapshots]
    assert len(requests) == 4, outcomes
    assert prompt_marker not in json.dumps(requests[0][1])
    assert prompt_marker in json.dumps(requests[2][1])
    assert all("baseline-tool" in json.dumps(requests[index][1]) for index in (1, 3))
    traces = [json.dumps(outcome["output"]["trace"]) for outcome in outcomes]
    assert marker.decode() in traces[1] and marker.decode() not in traces[0]
    identities = [
        next(row for row in outcome["output"]["trace"] if row["type"] == "runtime_identity") for outcome in outcomes
    ]
    artifacts = [row["artifact"] for row in identities]
    assert artifacts[0]["sha256"] != artifacts[1]["sha256"]
    assert [outcome["output"]["snapshot_id"] for outcome in outcomes] == [
        snapshot.snapshot_id for snapshot in snapshots
    ]
