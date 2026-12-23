# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real DSH SDK runtime and Docker Broker with a deterministic Messages peer."""

import asyncio
import json
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.adapters.target.harness.agent import AgentTarget
from corsi.adapters.worker.client import AgentClient
from corsi.contracts.benchmark import AdapterError
from corsi.harness import node_source
from corsi.harness.dsh import materialize_benchmark, release_identity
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


def messages_reply(text=None, *, command=None):
    start = dict(
        type="message_start",
        message=dict(
            id="msg_probe",
            model="deepseek-v4-flash",
            usage=dict(input_tokens=17, output_tokens=0, cache_read_input_tokens=3),
        ),
    )
    if command is None:
        block = dict(type="text", text="")
        delta = dict(type="text_delta", text=text)
        finish = "end_turn"
    else:
        block = dict(type="tool_use", id="tool_probe", name="bash", input={})
        delta = dict(type="input_json_delta", partial_json=json.dumps(dict(command=command)))
        finish = "tool_use"
    return wire_events(
        start,
        dict(type="content_block_start", index=0, content_block=block),
        dict(type="content_block_delta", index=0, delta=delta),
        dict(type="content_block_stop", index=0),
        dict(type="message_delta", delta=dict(stop_reason=finish), usage=dict(output_tokens=3)),
        dict(type="message_stop"),
    )


@pytest.fixture
def dsh(tmp_path, monkeypatch):
    image = os.environ.get("CORSI_DSH_TASK_IMAGE")
    if not image:
        pytest.skip("Select a DSH Task image")
    broker = ExperimentBroker(tmp_path / "broker", SECRET, {}, [image])
    secret = tmp_path / "broker-auth"
    secret.write_text(SECRET)
    monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret))
    monkeypatch.setenv("MODEL_NAME", "deepseek-v4-flash")
    with service(broker) as url:
        monkeypatch.setenv("CORSI_BROKER_URL", url)
        try:
            yield (
                broker,
                dict(
                    backend="dsh",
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
    host = os.environ.get("CORSI_DSH_MODEL_HOST", "host.docker.internal")
    llm = dict(
        model_name="deepseek-v4-flash",
        api_key="fixture-upstream-key",
        base_url=url.replace("127.0.0.1", host),
        max_tokens=256,
    )
    broker.gateways[llm["model_name"]] = dict(llm=llm, max_calls=2, timeout=20)


def test_dsh_worker_ask_edit_and_usage(dsh):
    broker, config = dsh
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
    assert "bash" not in {tool["name"] for tool in requests[0][1].get("tools", [])}
    assert "TOOL_SEEN" in json.dumps(requests[2][1]["messages"])
    assert edited["agent_usage"]["call_count"] == 2
    for result in (asked, edited):
        assert_worker_runtime_identity(
            broker,
            config["container_image"],
            result,
            "dsh",
            release_identity(),
            ("launcher_sha256",),
        )


def _target(tmp_path, config, files):
    run = tmp_path / "run"
    store = SnapshotStore(run, FileRules(lambda _: True, "dsh-probe"))
    snapshots = [
        store.save(build_snapshot({name: FileState(value) for name, value in candidate.items()})) for candidate in files
    ]
    target = AgentTarget(run, "dsh-snapshots", config)
    task = SimpleNamespace(
        public_input={"prompt": "Return the selected candidate result."},
        task_id="same-task",
        content_id="same-content",
        repetition=0,
    )
    return target, task, snapshots


def test_dsh_fixed_target_reads_each_snapshot_plugin(tmp_path, dsh):
    broker, config = dsh
    seed = materialize_benchmark(tmp_path / "seed")
    plugin = (seed / "plugins/context.mjs").read_bytes()
    target, task, snapshots = _target(
        tmp_path,
        config,
        [
            {"AGENTS.md": b"DSH_AGENT_A", "plugins/context.mjs": plugin.replace(b"active.", b"A_ONLY.")},
            {"AGENTS.md": b"DSH_AGENT_B", "plugins/context.mjs": plugin.replace(b"active.", b"B_ONLY.")},
        ],
    )
    with provider([messages_reply("a"), messages_reply("b")], host="0.0.0.0") as (url, requests):
        gateway(broker, url)
        values = [target.execute(snapshot.snapshot_id, task, timeout=90) for snapshot in snapshots]
    assert len(requests) == 2, values
    texts = [body["system"] for _, body in requests]
    assert "DSH_AGENT_A" in texts[0] and "A_ONLY" in texts[0] and "B_ONLY" not in texts[0]
    assert "DSH_AGENT_B" in texts[1] and "B_ONLY" in texts[1] and "A_ONLY" not in texts[1]


def test_dsh_bad_plugin_stops_before_model(tmp_path, dsh):
    from corsi.contracts.benchmark import AdapterError

    broker, config = dsh
    target, task, (snapshot,) = _target(
        tmp_path,
        config,
        [
            {
                "AGENTS.md": b"DSH_FAILURE_TEST",
                "plugins/broken.mjs": b"export function apply() { throw new Error('unavailable') }",
            }
        ],
    )
    with provider([messages_reply("unexpected")], host="0.0.0.0") as (url, requests):
        gateway(broker, url)
        with pytest.raises(AdapterError, match="DSH plugin did not activate: plugins/broken.mjs"):
            target.execute(snapshot.snapshot_id, task, timeout=90)
    assert not requests


def test_dsh_worker_cancel_while_model_pending(dsh):
    broker, config = dsh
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


def test_dsh_source_target_builds_dispatcher_and_reuses_candidate(tmp_path, monkeypatch, dsh):
    from corsi.harness.dsh.source import CORE_FILE

    managed = os.environ.get("CORSI_DSH_SOURCE_ENV")
    if not managed:
        pytest.skip("Select a prepared DSH source environment")
    managed = Path(managed)
    broker, config = dsh
    config.update(backend="dsh-source", source_environment=str(managed), timeout=900)
    monkeypatch.setenv("CORSI_DSH_SOURCE_ARTIFACTS", str(managed / "artifacts"))
    baseline = (managed / "upstream" / CORE_FILE).read_bytes()
    marker = b"CO_RSI_DSH_DISPATCH_MARKER"
    changed = b"import { writeFileSync } from 'node:fs'\n" + baseline.replace(
        b"const callbacks = ctx.events.dispatch('emit', args)",
        b"if (name === 'agent/inbox/claimed') writeFileSync('dispatch-marker.txt', '"
        + marker
        + b"')\n      const callbacks = ctx.events.dispatch('emit', args)",
        1,
    )
    prompt_marker = "DSH_SOURCE_PROMPT_MARKER"
    target, task, snapshots = _target(
        tmp_path,
        config,
        [
            {CORE_FILE: baseline, "AGENTS.md": b"Baseline instructions"},
            {CORE_FILE: changed, "AGENTS.md": prompt_marker.encode()},
        ],
    )
    probe = messages_reply(
        command=("if test -e dispatch-marker.txt; then cat dispatch-marker.txt; else printf baseline; fi")
    )
    with provider([probe, messages_reply("base"), probe, messages_reply("changed")], host="0.0.0.0") as (url, requests):
        gateway(broker, url)
        outcomes = [target.execute(snapshot.snapshot_id, task, timeout=900) for snapshot in snapshots]
    assert len(requests) == 4, outcomes
    assert prompt_marker not in json.dumps(requests[0][1])
    assert prompt_marker in json.dumps(requests[2][1])
    assert "baseline" in json.dumps(requests[1][1])
    assert marker.decode() in json.dumps(requests[3][1])
    assert marker.decode() not in json.dumps(requests[1][1])
    identities = [
        next(row for row in outcome["output"]["trace"] if row["type"] == "runtime_identity") for outcome in outcomes
    ]
    artifacts = [row["artifact"] for row in identities]
    assert artifacts[0]["sha256"] != artifacts[1]["sha256"]
    assert [outcome["output"]["snapshot_id"] for outcome in outcomes] == [
        snapshot.snapshot_id for snapshot in snapshots
    ]
    from corsi.harness.dsh.source import load_environment
    from corsi.harness.dsh.source.build import candidate_artifact
    from corsi.substrate.sandbox.client import SandboxError

    receipt = managed / "artifacts" / (artifacts[1]["key"] + ".json")
    before = receipt.stat().st_mtime_ns

    async def reuse():
        identity = load_environment(managed)
        return await asyncio.gather(*(candidate_artifact(managed, identity, changed, 30) for _ in range(2)))

    assert asyncio.run(reuse()) == [artifacts[1]] * 2
    assert receipt.stat().st_mtime_ns == before
    empty = tmp_path / "missing-artifacts"
    empty.mkdir()
    monkeypatch.setenv("CORSI_DSH_SOURCE_ARTIFACTS", str(empty))
    with provider([messages_reply("unexpected")], host="0.0.0.0") as (url, requests):
        gateway(broker, url)
        with pytest.raises(SandboxError, match="Broker create failed"):
            target.execute(snapshots[1].snapshot_id, task, timeout=90)
    assert not requests
    check_source_publication_recovery(
        tmp_path,
        monkeypatch,
        managed,
        artifacts[1],
        target,
        snapshots[1],
        task,
        broker,
        gateway,
        provider,
        messages_reply,
        "CORSI_DSH_SOURCE_ARTIFACTS",
    )


def test_dsh_source_build_cancellation_removes_owned_container():
    from corsi.harness.dsh.source import CORE_FILE, load_environment
    from corsi.harness.dsh.source.build import candidate_artifact
    from corsi.substrate.sandbox.docker_api import DockerAPI

    managed = os.environ.get("CORSI_DSH_SOURCE_ENV")
    if not managed:
        pytest.skip("Select a prepared DSH source environment")
    managed = Path(managed)
    identity = load_environment(managed)
    content = (managed / "upstream" / CORE_FILE).read_bytes()
    content += b"\n// Cancellation probe. This artifact must not be published.\n"

    def builds():
        rows = DockerAPI().json("GET", "/containers/json?all=true")
        names = (name for row in rows for name in row["Names"])
        return {name for name in names if name.startswith("/corsi-dsh-build-")}

    async def cancel():
        preceding = await asyncio.to_thread(builds)
        receipts = set((managed / "artifacts").glob("*.json"))
        build = asyncio.create_task(candidate_artifact(managed, identity, content, 300))
        try:
            async with asyncio.timeout(270):
                while not (await asyncio.to_thread(builds) - preceding):
                    if build.done():
                        pytest.fail(f"DSH build exited before cancellation: {build.result()}")
                    await asyncio.sleep(0.15)
        finally:
            build.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(build, 35)
        assert not (await asyncio.to_thread(builds) - preceding)
        assert set((managed / "artifacts").glob("*.json")) == receipts

    asyncio.run(cancel())


def check_source_publication_recovery(
    tmp_path,
    monkeypatch,
    managed,
    descriptor,
    target,
    snapshot,
    task,
    broker,
    set_gateway,
    provider,
    reply,
    artifact_env,
):
    key = descriptor["key"]
    clone = tmp_path / "restore"
    clone.mkdir(mode=0o700)
    shutil.copyfile(managed / "environment.json", clone / "environment.json")
    for name in ("upstream", "prepared", "store", "artifacts"):
        (clone / name).mkdir()
    receipt, artifact = (clone / "artifacts" / (key + ext) for ext in (".json", ".tar.gz"))
    for path in (receipt, artifact):
        shutil.copyfile(managed / "artifacts" / path.name, path)
    # Keep the independent identity and omit all ancillary build evidence.
    identities = clone / "artifact-identities"
    identities.mkdir()
    shutil.copyfile(managed / identities.name / receipt.name, identities / receipt.name)
    restored = type(target)(
        target.directory,
        target.run_id + "-restore",
        dict(
            target.config,
            source_environment=str(clone),
        ),
    )
    monkeypatch.setenv(artifact_env, str(clone / "artifacts"))

    async def unexpected_build(*args, **kwargs):
        pytest.fail("A previously published candidate was rebuilt")

    monkeypatch.setattr(node_source, "_build", unexpected_build)
    with provider([reply("restored")], host="0.0.0.0") as (url, requests):
        set_gateway(broker, url)
        receipt.unlink()
        artifact.unlink()
        with pytest.raises(AdapterError, match="Previously published .+ source artifact is missing"):
            restored.execute(snapshot.snapshot_id, task, timeout=90)
        if not (not requests and not receipt.exists() and not artifact.exists()):
            raise AssertionError

        # A pair with a new, internally consistent digest must also be refused.
        artifact.write_bytes(b"replacement")
        receipt.write_text(json.dumps(dict(descriptor, sha256=node_source.sha256_file(artifact))))
        with pytest.raises(AdapterError, match="differs from recorded publication identity"):
            restored.execute(snapshot.snapshot_id, task, timeout=90)
        if not (not requests):
            raise AssertionError

        for path in (receipt, artifact):
            shutil.copyfile(managed / "artifacts" / path.name, path)
        outcome = restored.execute(snapshot.snapshot_id, task, timeout=90)
        if not (len(requests) == 1):
            raise AssertionError
        if not (outcome["output"]["answer"] == "restored"):
            raise AssertionError
        identity = next(row for row in outcome["output"]["trace"] if row["type"] == "runtime_identity")
        if not (identity["artifact"] == descriptor):
            raise AssertionError
