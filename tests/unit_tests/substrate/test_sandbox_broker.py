# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Broker protocol, ownership and crash windows; does not prove Docker isolation."""

import base64
import io
import json
import tarfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from corsi.substrate.sandbox.broker import BrokerUncertain, scope_token
from corsi.substrate.sandbox.client import BrokerClient, SandboxError
from corsi.substrate.sandbox.docker_api import DockerError
from corsi.substrate.sandbox.service import expire
from tests.support.sandbox_broker import SECRET, Broker, Engine, request, service


def test_expiry_retries_failed_cleanup_without_blocking_peers(tmp_path, monkeypatch, caplog):
    sensitive = "private-lease-token"
    monkeypatch.setenv("TEST_API_KEY", sensitive)
    record = dict(deadline=time.time() - 1, cleanup_confirmed=False, status="created", run_id="run")
    (tmp_path / "a-malformed.json").write_text("null")
    (tmp_path / "broken.json").write_text(json.dumps(dict(record, execution_id=f"failed-{sensitive}")))
    healthy = tmp_path / "healthy.json"
    healthy.write_text(json.dumps(dict(record, execution_id="healthy")))
    seen = []

    def delete(run_id, execution_id):
        seen.append(execution_id)
        if execution_id != "healthy":
            raise OSError("diagnostics must not echo the failure body")
        healthy.unlink()

    ticks = iter((False, False, False, True))
    directory = SimpleNamespace(glob=lambda pattern: sorted(tmp_path.glob(pattern)))
    expire(
        SimpleNamespace(directory=directory, delete=delete),
        SimpleNamespace(wait=lambda seconds: next(ticks)),
    )

    assert seen[:3] == [f"failed-{sensitive}", f"failed-{sensitive}", "healthy"]
    assert seen.count(f"failed-{sensitive}") == 6
    assert seen.count("healthy") == 1 and not healthy.exists()
    assert caplog.text.count("Expired sandbox cleanup failed") == 1
    assert "run_id='run'" in caplog.text and "failed-[REDACTED]" in caplog.text
    assert sensitive not in caplog.text and "failure body" not in caplog.text


@pytest.fixture
def broker(tmp_path):
    return Broker(
        tmp_path,
        SECRET,
        {"model": dict(llm=dict(api_key="gateway-only-secret"))},
        ["local:test"],
        engine=Engine(),
    )


def test_roundtrip_keeps_socket_and_key_out_of_task_and_cleans(broker):
    broker.images["local:test"] = "registry.example/team/task:v1"
    with service(broker) as url:
        result = BrokerClient(url, SECRET).execute(request())
    assert result["cleanup_confirmed"] and result["result"]["exit_code"] == 0
    assert not broker.engine.resources
    assert ("GET", "/images/registry.example%2Fteam%2Ftask%3Av1/json", None) in broker.engine.calls
    created = [(urlsplit(path), body) for _, path, body in broker.engine.calls if path.startswith("/containers/create")]
    (gateway_path, gateway), (task_path, task) = created
    assert gateway_path.path == task_path.path == "/containers/create"
    task_name = task["HostConfig"]["NetworkMode"].removesuffix("-network")
    assert parse_qs(task_path.query) == {"name": [task_name]}
    assert parse_qs(gateway_path.query) == {"name": [f"{task_name}-gateway"]}
    assert gateway["HostConfig"]["ReadonlyRootfs"] is True
    assert "/tmp" in gateway["HostConfig"]["Tmpfs"]
    assert "gateway-only-secret" in json.dumps(gateway["Env"])
    assert "gateway-only-secret" not in json.dumps(task)
    assert not task["HostConfig"].get("Binds") and not task.get("Volumes")
    assert task["HostConfig"]["NetworkMode"].endswith("-network")
    assert "gateway-only-secret" not in "".join(p.read_text() for p in broker.directory.glob("*.json"))


def test_create_reuse_conflict_and_delete_before_create(broker):
    payload = request()
    first = broker.create(payload)
    count = len(broker.engine.calls)
    assert broker.create(payload) == first
    assert len(broker.engine.calls) == count
    with pytest.raises(ValueError, match="Conflicting"):
        broker.create(dict(payload, argv=["different"]))
    late = dict(payload, execution_id="late-orphan")
    assert broker.delete("run", "late-orphan")["cleanup_confirmed"]
    with pytest.raises(ValueError, match="Conflicting"):
        broker.create(late)


@pytest.mark.parametrize("record_format", ["current", "legacy_pending", "legacy_cleaned"])
def test_artifact_expiry_uses_the_policy_at_creation(tmp_path, monkeypatch, record_format):
    monkeypatch.setenv("CORSI_BROKER_ARTIFACT_RETENTION_SECONDS", "20")

    def deployed():
        return Broker(
            tmp_path,
            SECRET,
            {"model": dict(llm=dict(api_key="synthetic"))},
            ["local:test"],
            engine=engine,
        )

    engine = Engine()
    broker = deployed()
    payload = dict(request(), execution_artifacts={})
    scope = (payload["run_id"], payload["execution_id"])
    broker.create(payload)
    key, record = broker._load(*scope)
    retained = broker._artifact_directory(key)
    retained.mkdir()
    (retained / "0").write_bytes(b"retained output")
    clock = 100
    monkeypatch.setattr("corsi.substrate.sandbox.broker.time.time", lambda: clock)
    if record_format == "legacy_cleaned":
        broker.delete(*scope)
        _, record = broker._load(*scope)
        record.pop("artifacts_expire_at")
        record["artifacts_retained_at"] = clock
    if record_format != "current":
        record.pop("artifact_retention_seconds")
        record.pop("max_artifact_bytes")
        broker._save(key, record)

    monkeypatch.setenv("CORSI_BROKER_ARTIFACT_RETENTION_SECONDS", "1")
    broker = deployed()
    assert broker.delete(*scope)["cleanup_confirmed"]
    _, record = broker._load(*scope)
    expiry = clock + (20 if record_format == "current" else 24 * 60 * 60)
    if record_format != "legacy_cleaned":
        assert record["artifacts_expire_at"] == expiry
    clock = expiry - 1
    broker.expire_artifacts(record)
    assert retained.exists()
    clock = expiry
    broker.expire_artifacts(record)
    assert not retained.exists()
    assert broker.logs(*scope)["artifacts_expired"]


def test_worker_history_replies_require_matching_ordered_requests(broker, monkeypatch):
    task = dict(backend="liteagent", worker_operation="edit", worker_history=True)
    payload = dict(
        request(),
        worker_history=True,
        files={
            "corsi-task-request.json": base64.b64encode(json.dumps(task).encode()).decode(),
        },
    )
    state = broker.create(payload)
    scope = (payload["run_id"], payload["execution_id"])
    broker.start(*scope)
    broker.engine.resources[state["resources"]["task"]]["State"]["Running"] = True
    mailbox = {"/tmp/task", "/tmp/task/history", "/tmp/task/history/0002.request.json"}

    @contextmanager
    def stream(url, *, method):
        assert method == "HEAD"
        path = url.split("?path=", 1)[1]
        if path not in mailbox:
            raise DockerError(404)
        meta = dict(linkTarget="", mode=1 << 31 if path.endswith(("task", "history")) else 0, size=2)
        yield SimpleNamespace(
            headers={
                "X-Docker-Container-Path-Stat": base64.b64encode(json.dumps(meta).encode()).decode(),
            }
        )

    monkeypatch.setattr(broker.engine, "stream", stream, raising=False)
    with pytest.raises(ValueError, match="No matching"):
        broker.worker_history(*scope, sequence=1, response={})
    with pytest.raises(ValueError, match="No matching"):
        broker.worker_history(*scope, sequence=2, response={})
    mailbox.add("/tmp/task/history/0001.response.ready")
    before = len([call for call in broker.engine.calls if call[0] == "PUT"])
    broker.worker_history(*scope, sequence=2, response={"content": "public Train"})
    (_, _, encoded) = [call for call in broker.engine.calls if call[0] == "PUT"][before]
    with tarfile.open(fileobj=io.BytesIO(encoded), mode="r:") as archive:
        assert archive.getnames() == ["history", "history/0002.response.json", "history/0002.response.ready"]
    mailbox.add("/tmp/task/history/0002.response.ready")
    broker.worker_history(*scope, sequence=2, response={"content": "public Train"})
    assert len([call for call in broker.engine.calls if call[0] == "PUT"]) == before + 1


def test_cleanup_failure_and_foreign_labels_fail_closed(broker):
    state = broker.create(request())
    task = broker.engine.resources[state["resources"]["task"]]
    task["Config"]["Labels"]["corsi.run"] = "foreign"
    with pytest.raises(BrokerUncertain, match="ownership"):
        broker.delete("run", "execution")
    assert state["resources"]["task"] in broker.engine.resources
    task["Config"]["Labels"]["corsi.run"] = "run"
    broker.engine.conflict = True
    with pytest.raises(DockerError):
        broker.delete("run", "execution")
    assert not broker.logs("run", "execution")["cleanup_confirmed"]


def test_creation_intent_survives_response_loss_without_recreation(broker):
    payload = request()
    original = broker.engine.request

    def fail(method, path, body=None, **kwargs):
        result = original(method, path, body, **kwargs)
        if path.startswith("/containers/create"):
            raise ConnectionError("response lost")
        return result

    broker.engine.request = fail
    with pytest.raises(ConnectionError):
        broker.create(payload)
    count = len(broker.engine.calls)
    assert broker.create(payload)["status"] == "setup_failed"
    assert len(broker.engine.calls) == count
    broker.engine.request = original
    assert broker.delete("run", "execution")["cleanup_confirmed"]
    assert not broker.engine.resources


@pytest.mark.parametrize("role", ["network", "gateway", "task"])
@pytest.mark.parametrize(
    ("failure", "expected", "message"),
    [
        (TimeoutError(), BrokerUncertain, "timed out"),
        (DockerError(408), DockerError, "HTTP 408"),
        (DockerError(504), DockerError, "HTTP 504"),
        (ConnectionResetError("connection reset"), ConnectionResetError, "connection reset"),
    ],
    ids=["timeout", "http408", "http504", "reset"],
)
def test_late_docker_creation_blocks_cleanup_until_owned_resource_is_seen(broker, role, failure, expected, message):
    payload = request()
    original = broker.engine.request
    delayed = []

    def delay(method, path, body=None, **kwargs):
        if method == "POST" and (body or {}).get("Labels", {}).get("corsi.role") == role:
            delayed.append((method, path, body))
            raise failure
        return original(method, path, body, **kwargs)

    broker.engine.request = delay
    with pytest.raises(expected, match=message):
        broker.create(payload)
    with pytest.raises(BrokerUncertain, match="outcome unknown"):
        broker.delete("run", "execution")
    assert not broker.create(payload)["cleanup_confirmed"]
    assert len(delayed) == 1
    original(*delayed[0])
    ticks = iter((False, True))
    expire(broker, SimpleNamespace(wait=lambda seconds: next(ticks)))
    assert not broker.engine.resources
    assert broker.delete("run", "execution")["cleanup_confirmed"]


def test_docker_create_timeout_reports_uncertain_state_over_http(broker):
    original = broker.engine.request

    def timeout(method, path, body=None, **kwargs):
        if path == "/networks/create":
            raise TimeoutError
        return original(method, path, body, **kwargs)

    broker.engine.request = timeout
    with service(broker) as url:
        client = BrokerClient(url, SECRET)
        with pytest.raises(SandboxError, match="HTTP 409"):
            client.call("create", request())
        with pytest.raises(SandboxError, match="HTTP 409"):
            client.call("delete", dict(run_id="run", execution_id="execution"))


@pytest.mark.parametrize("failure", [DockerError(400), DockerError(500), ConnectionRefusedError()])
def test_rejected_docker_create_can_confirm_absence(broker, failure):
    original = broker.engine.request

    def reject(method, path, body=None, **kwargs):
        if path == "/networks/create":
            raise failure
        return original(method, path, body, **kwargs)

    broker.engine.request = reject
    with pytest.raises(type(failure)):
        broker.create(request())
    assert broker.delete("run", "execution")["cleanup_confirmed"]


def test_service_auth_whitelist_and_routes_block_before_docker(broker):
    payload = request()
    token = scope_token(SECRET, payload["run_id"], payload["execution_id"])
    with service(broker) as url:
        client = BrokerClient(url, "wrong-secret" * 4)
        with pytest.raises(SandboxError, match="403"):
            client.call("create", payload)
        with pytest.raises(ValueError):
            client.call("exec", payload)
        for path in ("/create", "/v1/create?extra=1", "/v1/exec"):
            call = urllib.request.Request(
                f"{url}{path}",
                data=json.dumps(payload).encode(),
                headers={"Authorization": f"Bearer {token}"},
            )
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(call, timeout=2)
            assert error.value.code == 400
    assert not broker.engine.calls


def test_denied_setup_never_starts_task(broker):
    for extra in (dict(privileged=True), dict(mounts=["/"]), dict(profile="restricted"), dict(deadline=0)):
        with pytest.raises((ValueError, TimeoutError)):
            broker.create(dict(request(), **extra))
    assert not broker.engine.calls


def test_gateway_failure_terminates_running_task(broker):
    state = broker.create(request())
    broker.start("run", "execution")
    task = broker.engine.resources[state["resources"]["task"]]
    task["State"].update(Running=True, Status="running")
    broker.engine.resources[state["resources"]["gateway"]]["State"]["Running"] = False
    broker.wait("run", "execution")
    assert task["State"]["Running"] is False
    with pytest.raises(BrokerUncertain, match="gateway failed"):
        broker.wait("run", "execution")
    assert broker.delete("run", "execution")["cleanup_confirmed"]


def test_run_policy_cannot_change_between_executions(broker):
    payload = request()
    broker.create(payload)
    broker.delete("run", "execution")
    broker.gateways["model"]["llm"]["model_name"] = "changed"
    with pytest.raises(ValueError, match="policy changed"):
        broker.create(dict(payload, execution_id="next"))
    assert not broker.engine.resources


def test_cancelled_client_confirms_owned_cleanup(broker):
    with service(broker) as url:
        with pytest.raises(SandboxError, match="cancelled"):
            BrokerClient(url, SECRET).execute(request(), cancelled=lambda: True)
    assert not broker.engine.resources
    assert broker.logs("run", "execution")["cleanup_confirmed"]


def test_executor_blocks_until_broker_cleanup_is_confirmed(broker, tmp_path, monkeypatch):
    from corsi.kernel.execution.supervisor import ExecutionUncertain, ProcessExecutor

    auth = tmp_path / "auth"
    auth.write_text(SECRET)
    monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(auth))
    broker.engine.conflict = True
    with service(broker) as url:
        monkeypatch.setenv("CORSI_BROKER_URL", url)
        executor = ProcessExecutor(tmp_path / "executions")
        with pytest.raises(ExecutionUncertain, match="Sandbox resource cleanup"):
            executor.execute(
                "outer",
                dict(module="tests.support.container_timeout", name="ContainerWorker"),
                "run",
                [request()],
                timeout=5,
            )
        assert broker.engine.resources
        broker.engine.conflict = False
        assert executor.recover("outer")["status"] == "failed"
        assert not broker.engine.resources
