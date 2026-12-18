# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Docker output crosses a separate Broker process and an interrupted transfer."""

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from urllib.parse import quote

import pytest

from corsi.substrate.sandbox.client import BrokerClient, SandboxError, reconcile_scopes
from corsi.substrate.sandbox.docker_api import DockerAPI
from corsi.substrate.sandbox.payload import ARTIFACT_CHUNK
from corsi.substrate.storage.archive import Archive
from tests.support.container_resources import address, assert_removed
from tests.support.liteagent_http import provider
from tests.support.sandbox_broker import SECRET

pytestmark = [
    pytest.mark.skipif(not os.environ.get("CORSI_TASK_IMAGE"), reason="Select a Task image"),
    pytest.mark.live_env,
]

SERVER = """
import json, sys
from http.server import ThreadingHTTPServer
from corsi.substrate.sandbox.experiment_broker import ExperimentBroker
from corsi.substrate.sandbox.service import handler

directory, secret, gateway, image = json.load(sys.stdin)
broker = ExperimentBroker(directory, secret, {"test": gateway}, [image])
with ThreadingHTTPServer(("127.0.0.1", 0), handler(broker)) as server:
    print(server.server_address[1], flush=True)
    server.serve_forever()
"""

TASK = r"""
import sys, time
from pathlib import Path

print("first line", flush=True)
time.sleep(1.5)
block = (b'x' * 1599 + b'\n') * 11001
sys.stdout.buffer.write(block)
sys.stderr.buffer.write(b"terminal line\n")
sys.stderr.buffer.flush()
Path("result.bin").write_bytes(block)
Path("/tmp/outside").mkdir()
Path("/tmp/outside/result.bin").write_text("outside Task result scope")
Path("links").symlink_to("/tmp/outside")
"""


def test_external_broker_recovers_long_execution_artifacts(tmp_path, monkeypatch):
    image = os.environ["CORSI_TASK_IMAGE"]
    broker_directory = tmp_path / "remote"
    archive = Archive(tmp_path / "archive", "run")
    scope = dict(run_id="run", execution_id="task-execution")
    request = dict(
        **scope,
        task_id="sample",
        profile="container",
        deadline=time.time() + 40,
        image=image,
        argv=["/opt/corsi-env/bin/python", "-u", "-c", TASK],
        files={},
        result_paths=[],
        gateway_ref="test",
        execution_artifacts={"result.bin": True, "missing.json": True, "links/result.bin": False},
    )
    with provider(host="0.0.0.0") as (origin, _):
        gateway = dict(llm=address(origin), max_calls=3, timeout=5)
        with subprocess.Popen(
            [sys.executable, "-u", "-c", SERVER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as server:
            server.stdin.write(json.dumps([str(broker_directory), SECRET, gateway, image]))
            server.stdin.close()
            try:
                client = BrokerClient(f"http://127.0.0.1:{int(server.stdout.readline())}", SECRET)
                assert "execution_artifacts_v1" in client.health()["capabilities"]
                ready = client.call("create", request)
                client.call("start", scope)
                docker = DockerAPI()
                container = quote(ready["resources"]["task"], safe="")
                started = time.monotonic() + 1
                while time.monotonic() < started:
                    spool = next(broker_directory.glob("*.artifacts/0.tmp"), None)
                    if spool is not None and b"first line" in spool.read_bytes():
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail("Early log was unavailable during Task execution")
                assert docker.json("GET", f"/containers/{container}/json")["State"]["Running"]

                class Interrupted(BrokerClient):
                    def _call_once(self, operation, data):
                        if operation == "artifact" and data["offset"] == ARTIFACT_CHUNK:
                            raise OSError("simulated download interruption")
                        return super()._call_once(operation, data)

                scopes = tmp_path / "scope-receipts"
                secret_path = tmp_path / "broker-secret"
                secret_path.write_text(SECRET)
                monkeypatch.setenv("CORSI_SANDBOX_SCOPES", str(scopes))
                monkeypatch.setenv("CORSI_BROKER_URL", client.url.geturl())
                monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret_path))
                with pytest.raises(OSError, match="download interruption"):
                    Interrupted(client.url.geturl(), SECRET).execute(request, artifact_archive=archive)
                assert_removed(docker, ready["resources"])
                assert not list(archive.directory.rglob("manifest.json"))
                assert not list(archive.directory.rglob(".archive-*"))
                assert list(broker_directory.glob("*.artifacts"))
                recovered = client.call("logs", scope)
                assert recovered["result"]["failure_kind"] == "evidence_incomplete"
                imported = []
                reconcile_scopes(scopes, archive=archive, execution_artifacts=imported)
                (imported,) = imported
                manifest, references = imported["manifest"], imported["references"]
                assert client.collect_artifacts(recovered, archive) == (manifest, references)
                assert not list(broker_directory.glob("*.artifacts"))
                with pytest.raises(SandboxError):
                    client.call("artifact", dict(scope, artifact_id=0, offset=0, limit=10))
            finally:
                if "client" in locals():
                    client.call("delete", scope)
                server.terminate()
                server.wait(timeout=5)

    rows = {row["name"]: row for row in manifest["artifacts"]}
    assert manifest["visibility"] == "private" and not manifest["complete"]
    assert rows["missing.json"]["reason"] == "missing" and rows["missing.json"]["required"]
    assert rows["links/result.bin"]["reason"] == "capture_failed"
    assert rows["links/result.bin"]["reference"] is None
    block = (b"x" * 1599 + b"\n") * 11001
    log = rows["@logs"]["reference"]["path"]
    combined = (archive.directory / log).read_bytes()
    # The Task writes the marker in one operation. Docker can still place it
    # before the last stdout frame because it multiplexes the streams.
    stderr = b"terminal line\n"
    assert combined.count(stderr) == 1
    assert combined.replace(stderr, b"") == b"first line\n" + block
    assert len(combined) > 16 * 1024 * 1024 and combined.count(b"\n") > 10000
    for name, content in (("@logs", combined), ("result.bin", block)):
        assert rows[name]["complete"] and rows[name]["retained_bytes"] == len(content)
        assert rows[name]["sha256"] == hashlib.sha256(content).hexdigest()
    archive.append(
        dict(
            kind="runtime_recorded",
            record_id="committed-task",
            run_id="run",
            occurred_at=datetime.now(UTC).isoformat(),
            metadata={},
            artifacts=references,
        )
    )
    archive = Archive(archive.directory, "run", read_only=True)
    assert archive.read_artifact_range("committed-task", log, limit=11) == b"first line\n"
    assert archive.read_artifact_range("committed-task", log, offset=len(combined) - 14) == combined[-14:]
    with pytest.raises(ValueError, match="not referenced"):
        archive.read_artifact_range("wrong-record", log, limit=11)


@pytest.mark.parametrize(
    "required, requested",
    [(False, 256), (True, 256), (True, None)],
    ids=["optional-truncation", "required-truncation", "deployment-above-64mib"],
)
def test_scoped_artifact_retention_limits(tmp_path, monkeypatch, required, requested):
    import base64

    from corsi.substrate.sandbox.experiment_broker import ExperimentBroker
    from corsi.substrate.sandbox.options import DEFAULT_ARTIFACT_BYTES
    from corsi.substrate.sandbox.payload import MAX_INLINE_BYTES, stdout_bytes
    from tests.support.sandbox_broker import service

    image = os.environ["CORSI_TASK_IMAGE"]
    # Exercise a deployment setting above the historical client and Broker limit.
    deployment_limit = DEFAULT_ARTIFACT_BYTES + ARTIFACT_CHUNK
    monkeypatch.setenv("CORSI_BROKER_MAX_ARTIFACT_BYTES", str(deployment_limit))
    size = 1024 if requested else deployment_limit
    captured = requested or deployment_limit
    code = f"""
from pathlib import Path
print("x" * 1024, flush=True)
with Path("result.bin").open("wb") as output:
    block = b"y" * min({size}, {ARTIFACT_CHUNK})
    for _ in range({size} // len(block)):
        output.write(block)
"""
    archive = Archive(tmp_path / "archive", "run")
    request = dict(
        run_id="run",
        execution_id="artifact-limit",
        task_id="sample",
        profile="container",
        deadline=time.time() + 60,
        image=image,
        argv=["/opt/corsi-env/bin/python", "-u", "-c", code],
        files={},
        result_paths=[],
        gateway_ref="test",
        execution_artifacts={"result.bin": required},
    )
    if requested is not None:
        request["max_artifact_bytes"] = requested
    with provider(host="0.0.0.0") as (origin, calls):
        gateway = dict(llm=address(origin), max_calls=1, timeout=5)
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {"test": gateway}, [image])
        with service(broker) as url:
            client = BrokerClient(url, SECRET)
            assert client.health()["max_artifact_bytes"] == deployment_limit
            with pytest.raises(ValueError, match=f"exceeds Broker limit {deployment_limit}"):
                client.execute(dict(request, max_artifact_bytes=deployment_limit + 1))
            assert not list(broker.directory.glob("*.json"))
            receipt = client.execute(request, artifact_archive=archive)
        assert not calls

    assert receipt["cleanup_confirmed"] and receipt["max_artifact_bytes"] == captured
    assert_removed(broker.engine, receipt["resources"])
    result = receipt["result"]
    inline = base64.b64decode(result["logs"])
    assert len(inline) <= MAX_INLINE_BYTES
    assert stdout_bytes(inline) == b"x" * 1024 + b"\n"
    failed = requested is not None and required
    assert result.get("failure_kind") == ("evidence_incomplete" if failed else None)
    imported = receipt["archived_execution_artifacts"]
    manifest = imported["manifest"]
    assert manifest["complete"] is not failed
    logs, file = manifest["artifacts"]
    for row, length in [(logs, 1025), (file, size)]:
        assert row["length"] == length
        assert row["complete"] is (requested is None)
        assert row["reason"] == ("size_limit" if requested else None)
        assert row["retained_bytes"] == min(captured, length)
    archive.append(
        dict(
            kind="runtime_recorded",
            record_id="committed-task",
            run_id="run",
            occurred_at=datetime.now(UTC).isoformat(),
            metadata={},
            artifacts=imported["references"],
        )
    )
    reopened = Archive(archive.directory, "run", read_only=True)
    path = file["reference"]["path"]
    assert reopened.read_artifact_range("committed-task", path, offset=file["retained_bytes"] - 8, limit=16) == b"y" * 8
