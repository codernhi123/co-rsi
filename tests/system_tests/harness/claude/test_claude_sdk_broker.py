# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Claude Code SDK runtime and Docker Broker with a deterministic Messages peer."""

import asyncio
import json
import os
import threading
from types import SimpleNamespace

import pytest

from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.adapters.target.harness.agent import AgentTarget
from corsi.adapters.worker.client import AgentClient
from corsi.harness.claude import materialize_benchmark, release_identity
from corsi.substrate.sandbox.payload import decode_files
from corsi.substrate.storage.snapshot_store import (
    FileRules,
    FileState,
    SnapshotStore,
    build_snapshot,
)
from tests.support.codex_provider import provider
from tests.support.sandbox_broker import SECRET, assert_worker_runtime_identity, service

pytestmark = pytest.mark.live_env


def messages_reply(text=None, *, command=None, skill=None):
    start = dict(
        type="message_start",
        message=dict(
            id="msg_probe",
            type="message",
            role="assistant",
            model="claude-sonnet-4-6",
            content=[],
            stop_reason=None,
            stop_sequence=None,
            usage=dict(input_tokens=17, output_tokens=0, cache_read_input_tokens=3),
        ),
    )
    if command is None and skill is None:
        block = dict(type="text", text="")
        delta = dict(type="text_delta", text=text)
        finish = "end_turn"
    else:
        args = dict(command=command) if command is not None else dict(skill=skill)
        name = "Bash" if command is not None else "Skill"
        block = dict(type="tool_use", id="toolu_fixture", name=name, input={})
        delta = dict(type="input_json_delta", partial_json=json.dumps(args))
        finish = "tool_use"
    values = (
        start,
        dict(type="content_block_start", index=0, content_block=block),
        dict(type="content_block_delta", index=0, delta=delta),
        dict(type="content_block_stop", index=0),
        dict(type="message_delta", delta=dict(stop_reason=finish, stop_sequence=None), usage=dict(output_tokens=3)),
        dict(type="message_stop"),
    )
    return b"".join(("event: " + row["type"] + "\ndata: " + json.dumps(row) + "\n\n").encode() for row in values)


@pytest.fixture
def claude(tmp_path, monkeypatch):
    image = os.environ.get("CORSI_CLAUDE_TASK_IMAGE")
    if not image:
        pytest.skip("Select a Claude Code Task image")
    broker = ExperimentBroker(tmp_path / "broker", SECRET, {}, [image])
    secret = tmp_path / "broker-auth"
    secret.write_text(SECRET)
    monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
    monkeypatch.setenv("MODEL_NAME", "claude-sonnet-4-6")
    with service(broker) as url:
        monkeypatch.setenv("CORSI_BROKER_URL", url)
        try:
            yield (
                broker,
                dict(
                    backend="claude",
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
    host = os.environ.get("CORSI_CLAUDE_MODEL_HOST", "host.docker.internal")
    llm = dict(
        model_name="claude-sonnet-4-6",
        api_key="fixture-upstream-key",
        base_url=url.replace("127.0.0.1", host),
        max_tokens=256,
    )
    broker.gateways[llm["model_name"]] = dict(llm=llm, max_calls=2, timeout=20)


def test_claude_worker_ask_edit_and_usage(claude):
    broker, config = claude
    worker = AgentClient(**config)
    with provider(
        [
            messages_reply("worker-ready"),
            messages_reply(
                command=(
                    "test ! -e hidden.txt && ! command -v rustc && printf edited > editable.txt && printf TOOL_SEEN"
                )
            ),
            messages_reply("worker-edited"),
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
    assert all(path == "/v1/messages" and body["max_tokens"] == 256 for path, body in requests)
    assert "Bash" not in {tool["name"] for tool in requests[0][1].get("tools", [])}
    assert "TOOL_SEEN" in json.dumps(requests[2][1]["messages"])
    assert edited["agent_usage"]["call_count"] == 2
    for result in (asked, edited):
        assert_worker_runtime_identity(
            broker,
            config["container_image"],
            result,
            "claude",
            release_identity(),
            ("cli_sha256",),
        )


def _target(tmp_path, config, files):
    run = tmp_path / "run"
    store = SnapshotStore(run, FileRules(lambda _: True, "claude-probe"))
    snapshots = [
        store.save(build_snapshot({name: FileState(value) for name, value in candidate.items()})) for candidate in files
    ]
    target = AgentTarget(run, "claude-snapshots", config)
    task = SimpleNamespace(
        public_input={"prompt": "Return the selected candidate result."},
        task_id="same-task",
        content_id="same-content",
        repetition=0,
    )
    return target, task, snapshots


def test_claude_fixed_target_reads_each_snapshot_plugin(tmp_path, claude):
    broker, config = claude
    seed = materialize_benchmark(tmp_path / "seed")
    files = {path.relative_to(seed).as_posix(): path.read_bytes() for path in seed.rglob("*") if path.is_file()}
    skill_path = "plugins/corsi-task/skills/probe/SKILL.md"
    target, task, snapshots = _target(
        tmp_path,
        config,
        [
            dict(files, **{"AGENTS.md": b"CLAUDE_AGENT_A", skill_path: files[skill_path] + b"\nCLAUDE_PLUGIN_A_ONLY"}),
            dict(files, **{"AGENTS.md": b"CLAUDE_AGENT_B", skill_path: files[skill_path] + b"\nCLAUDE_PLUGIN_B_ONLY"}),
        ],
    )
    call_skill = messages_reply(skill="corsi-task:probe")
    with provider([call_skill, messages_reply("a"), call_skill, messages_reply("b")], host="0.0.0.0") as (
        url,
        requests,
    ):
        gateway(broker, url)
        values = [target.execute(snapshot.snapshot_id, task, timeout=90) for snapshot in snapshots]
    assert len(requests) == 4, values
    assert "CLAUDE_AGENT_A" in json.dumps(requests[0][1]["system"])
    assert "CLAUDE_AGENT_B" in json.dumps(requests[2][1]["system"])
    texts = [json.dumps(requests[index][1]["messages"]) for index in (1, 3)]
    assert "CLAUDE_PLUGIN_A_ONLY" in texts[0] and "CLAUDE_PLUGIN_B_ONLY" not in texts[0]
    assert "CLAUDE_PLUGIN_B_ONLY" in texts[1] and "CLAUDE_PLUGIN_A_ONLY" not in texts[1]


def test_claude_worker_cancel_while_model_pending(claude):
    broker, config = claude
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
    assert record["usage"] is None and record["error"] == "incomplete model request"
