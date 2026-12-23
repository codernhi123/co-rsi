# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Interrupted container bills survive cleanup and repeated recovery."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.benchmark import AdapterError
from corsi.kernel.dispatch.worker_model import collect_usage
from corsi.kernel.evaluation.managed import ManagedEvaluation
from corsi.substrate.metering.llm_meter import UsageMeter, UsageRecorder
from corsi.substrate.sandbox.audit import aggregate_usage, saved_audits
from corsi.substrate.sandbox.client import BrokerClient, SandboxError, reconcile_scopes
from corsi.substrate.storage.archive import Archive
from tests.support.sandbox_broker import SECRET, Broker, Engine, request, service


class BilledEngine(Engine):
    def request(self, method, path, body=None, **kwargs):
        if "-gateway/logs?" in path:
            audit = dict(
                records=[dict(model="fixture", usage=dict(prompt_tokens=8, completion_tokens=2))],
                violations=[],
                stopped=False,
            )
            raw = json.dumps(dict(corsi_gateway_audit=audit)).encode() + b"\n"
            return b"\x01\x00\x00\x00" + len(raw).to_bytes(4, "big") + raw
        return super().request(method, path, body, **kwargs)


@pytest.mark.parametrize("interruption", ["cancel", "crash"])
def test_interrupted_bill_and_idempotent_worker_collection(tmp_path, monkeypatch, interruption):
    directory = tmp_path / "executions" / "one"
    scopes = directory / "sandbox-scopes"
    scopes.mkdir(parents=True)
    monkeypatch.setenv("CORSI_SANDBOX_SCOPES", str(scopes))
    broker = Broker(
        tmp_path / "broker",
        SECRET,
        {"model": dict(llm=dict(api_key="fixture"))},
        ["local:test"],
        engine=BilledEngine(),
    )
    with service(broker) as url:
        client = BrokerClient(url, SECRET)
        monkeypatch.setattr("corsi.substrate.sandbox.client.client_from_environment", lambda: client)
        if interruption == "crash":
            client.call("create", request())
            client.call("start", dict(run_id="run", execution_id="execution"))
            (scopes / "scope.json").write_text(
                json.dumps(dict(run_id="run", execution_id="execution", url=url, cleanup_confirmed=False))
            )
        else:
            payload = request()
            with pytest.raises(SandboxError, match="cancelled"):
                client.execute(payload, cancelled=lambda: True)
        audits = reconcile_scopes(scopes)
        assert reconcile_scopes(scopes) == audits
        assert not broker.engine.resources
    usage = aggregate_usage(audits, provider="fixture", model="fixture")
    assert usage["usage"] == dict(input_tokens=8, output_tokens=2)
    assert usage["complete"] and usage["call_count"] == 1
    artifacts = directory / "artifacts"
    artifacts.mkdir()
    (artifacts / "agentic-usage.json").write_text(
        json.dumps(dict(attempt_id="attempt", parent_snapshot="snapshot", backend="fixture", model="fixture"))
    )
    (directory / "request.json").write_text(json.dumps(dict(execution_id="execution", method="optimize")))
    archive = Archive(tmp_path / "run", "run")
    recorder = UsageRecorder(archive)
    meter = UsageMeter("run", recorder)
    executor = SimpleNamespace(directory=directory.parent)
    collect_usage(executor, archive, meter)
    collect_usage(executor, archive, meter)
    assert meter.summary()["known_tokens"] == 10
    assert len(recorder.facts()) == 1
    restored = UsageMeter("run", recorder)
    restored.restore(recorder.facts())
    collect_usage(executor, archive, restored)
    assert restored.summary()["known_tokens"] == 10


def test_cleanup_success_does_not_hide_failed_audit_fetch(tmp_path, monkeypatch):
    path = tmp_path / "scope.json"
    path.write_text(
        json.dumps(dict(run_id="run", execution_id="execution", url="http://local", cleanup_confirmed=False))
    )
    calls = []
    available = False

    def call(operation, scope):
        calls.append(operation)
        if operation == "delete":
            return dict(cleanup_confirmed=True)
        if not available:
            raise SandboxError("logs unavailable")
        return dict(audit_missing=True)

    client = SimpleNamespace(url=SimpleNamespace(geturl=lambda: "http://local"), call=call)
    monkeypatch.setattr("corsi.substrate.sandbox.client.client_from_environment", lambda: client)
    with pytest.raises(SandboxError, match="logs unavailable"):
        reconcile_scopes(tmp_path)
    assert json.loads(path.read_text())["cleanup_confirmed"]
    with pytest.raises(ValueError, match="incomplete"):
        saved_audits(tmp_path)
    available = True
    usage = aggregate_usage(reconcile_scopes(tmp_path), provider="fixture", model="fixture")
    assert calls == ["delete", "logs", "logs"]
    assert usage["usage"] == dict(input_tokens=None, output_tokens=None)
    assert not usage["complete"] and usage["call_count"] is None


def test_refused_target_can_retry_after_broker_confirms_non_admission(tmp_path, monkeypatch):
    scopes = tmp_path / "scopes"
    scopes.mkdir()
    broker = Broker(
        tmp_path / "broker",
        SECRET,
        {"model": dict(llm=dict(api_key="fixture"))},
        ["local:test"],
        engine=Engine(),
    )
    with service(broker) as url:
        client = BrokerClient(url, SECRET)
        monkeypatch.setattr("corsi.substrate.sandbox.client.client_from_environment", lambda: client)
        (scopes / "scope.json").write_text(
            json.dumps(
                dict(
                    run_id="run",
                    execution_id="execution",
                    url=url,
                    cleanup_confirmed=False,
                )
            )
        )
        audits = reconcile_scopes(scopes)
        assert reconcile_scopes(scopes) == audits
        assert audits[0]["not_admitted"] is True and not broker.engine.resources

    managed = object.__new__(ManagedEvaluation)
    managed.target = SimpleNamespace(usage_provider="target", usage_model="fixture")
    failed = dict(
        status="failed",
        failure_kind="ConnectionRefusedError",
        execution=dict(method="execute_with_recovery"),
    )
    with pytest.raises(AdapterError) as retry:
        managed._value(dict(failed, sandbox_audits=audits))
    assert retry.value.retryable
    assert retry.value.facts["token_usage"]["call_count"] == 0
    billed = dict(audit=dict(records=[dict(usage=dict(prompt_tokens=8, completion_tokens=2))]))
    with pytest.raises(AdapterError) as interrupted:
        managed._value(dict(failed, sandbox_audits=[billed]))
    assert interrupted.value.retryable
    assert interrupted.value.facts["token_usage"]["usage"] == dict(input_tokens=8, output_tokens=2)
    with pytest.raises(AdapterError) as uncertain:
        managed._value(dict(failed, sandbox_audits=[dict(audit=None)]))
    assert not uncertain.value.retryable


@pytest.mark.parametrize("method,provider", [("execute", "target"), ("grade", "benchmark")])
def test_failed_managed_call_preserves_trusted_bill(method, provider):
    managed = object.__new__(ManagedEvaluation)
    managed.target = SimpleNamespace(usage_provider="target", usage_model="fixture")
    managed.benchmark = SimpleNamespace(usage_provider="benchmark", usage_model="fixture")
    result = dict(
        status="failed",
        reason="timeout",
        execution=dict(method=method, termination_reason="timeout"),
        sandbox_audits=[dict(audit=dict(records=[dict(usage=dict(prompt_tokens=8, completion_tokens=2))]))],
    )
    with pytest.raises(AdapterError) as failure:
        managed._value(result)
    assert failure.value.facts["token_usage"]["provider"] == provider
    assert failure.value.facts["token_usage"]["usage"] == dict(input_tokens=8, output_tokens=2)


def test_executor_returns_audit_after_confirmed_process_timeout(tmp_path):
    from corsi.kernel.dispatch.worker import ProcessExecutor
    from tests.unit_tests.kernel.runtime_scenarios import spec

    executor = ProcessExecutor(tmp_path / "executions")
    result = executor.execute(
        "timeout",
        spec("Operators", tmp_path / "pids"),
        "background",
        [],
        timeout=0.7,
        kwargs={"delay": 60},
    )
    assert result["status"] == "failed"
    directory = next((tmp_path / "executions").glob("*/finished.json")).parent
    scopes = directory / "sandbox-scopes"
    scopes.mkdir()
    (scopes / "scope.json").write_text(
        json.dumps(
            dict(
                run_id="run",
                execution_id="timeout",
                cleanup_confirmed=True,
                audit_saved=True,
                audit=dict(records=[dict(usage=dict(prompt_tokens=8, completion_tokens=2))]),
            )
        )
    )
    recovered = executor.recover("timeout")
    assert recovered["execution"]["method"] == "background"
    assert (
        aggregate_usage(recovered["sandbox_audits"], provider="fixture", model="fixture")["usage"]["input_tokens"] == 8
    )
    assert executor.recover("timeout") == recovered


def test_failed_target_audit_reaches_formal_usage(tmp_path):
    from tests.support.evaluation import run, setup

    evaluator, target, benchmark, facts = setup()
    managed = object.__new__(ManagedEvaluation)
    managed.target, managed.benchmark = target, benchmark
    managed.target_spec = managed.benchmark_spec = {}

    def never_cancelled():
        return False

    managed.cancelled = never_cancelled
    managed.executor = SimpleNamespace(
        execute=lambda *args, **kwargs: dict(
            status="failed",
            reason="cancelled",
            cancelled=True,
            execution=dict(method="execute", termination_reason="cancelled"),
            sandbox_audits=[dict(audit=dict(records=[dict(usage=dict(prompt_tokens=8, completion_tokens=2))]))],
        )
    )
    evaluator.call_runner = managed
    recorder = UsageRecorder(Archive(tmp_path / "run", "run"))
    evaluator.usage_meter = UsageMeter("run", recorder)
    report = run(evaluator)
    assert report["items"][0]["status"] == "cancelled"
    assert evaluator.usage_meter.summary(purpose="target_usage")["known_tokens"] == 10
    assert len(recorder.facts()) == 1


def test_interrupted_worker_attributes_matching_physical_roles_once(tmp_path):
    directory = tmp_path / "executions" / "outer"
    scope_dir, starts = directory / "sandbox-scopes", directory / "usage-starts"
    scope_dir.mkdir(parents=True)
    starts.mkdir()
    context = dict(run_id="run", purpose="worker_usage", stage="optimize")
    (starts / "receipt.json").write_text(
        json.dumps(
            dict(
                call_id="invoke-id",
                context=context,
                provider="fixture",
                model="same",
            )
        )
    )
    audit = dict(
        records=[
            dict(model="same", model_role="proposer", usage=None),
            dict(model="same", model_role="researcher", usage=dict(prompt_tokens=4, completion_tokens=1)),
        ]
    )
    for name, run_id, execution in (
        ("owned", "run", "invoke-id:worker:liteagent:scope:uuid"),
        ("foreign", "other", "invoke-id:worker:liteagent:scope:uuid"),
        ("unrelated", "run", "invoke-id-2:worker:liteagent:scope:uuid"),
    ):
        (scope_dir / f"{name}.json").write_text(
            json.dumps(
                dict(
                    run_id=run_id,
                    execution_id=execution,
                    cleanup_confirmed=True,
                    audit_saved=True,
                    audit=audit,
                )
            )
        )
    archive = Archive(tmp_path / "run", "run")
    recorder = UsageRecorder(archive)
    meter = UsageMeter("run", recorder)
    executor = SimpleNamespace(directory=directory.parent)
    collect_usage(executor, archive, meter)
    collect_usage(executor, archive, meter)
    (fact,) = recorder.facts()
    assert fact["call_count"] == 2
    assert fact["usage"]["known_tokens"] == 5 and not fact["usage"]["complete"]
    assert fact["role_usage"]["proposer"]["input_tokens"] is None
    assert fact["role_usage"]["researcher"]["output_tokens"] == 1
