# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Gateway settlement, Harness receipts and Evaluator recovery."""

import base64
import http.client
import json
from dataclasses import asdict

import pytest

from corsi.adapters.shared import broker_task as broker_target
from corsi.adapters.target.harness.agent import AgentTarget
from corsi.contracts.benchmark import Task
from corsi.harness.codex import materialize_benchmark as materialize_codex
from corsi.harness.codex.runner import CodexAdapter
from corsi.harness.liteagent import materialize_benchmark as materialize_liteagent
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.evaluation.evaluator import Evaluator
from corsi.substrate.metering.llm_meter import UsageMeter, UsageRecorder
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.sandbox.gateways.chat import handler
from corsi.substrate.sandbox.gateways.responses import ResponsesGateway
from corsi.substrate.sandbox.payload import decode_files
from corsi.substrate.storage._archive_storage import artifact_digest
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import (
    FileRules,
    FileState,
    SnapshotStore,
    build_snapshot,
)
from tests.support.benchmark import evaluation_prepared
from tests.support.benchmarks.reference_answer import ReferenceAnswerBenchmark
from tests.support.codex_provider import events, serve
from tests.support.liteagent_http import provider
from tests.support.replay import dynamic_replay_server, split_sse_frames

pytestmark = pytest.mark.replay_e2e


def _local_transport(tmp_path, working, gateway, make_adapter):
    native_results = []

    class LocalTransport:
        @staticmethod
        def execute(request, **kwargs):
            # Consume the actual Broker payload, but run the task locally instead of Docker.
            payload = json.loads(decode_files(request["files"])["corsi-task-request.json"])
            unpacked = tmp_path / "dispatched-source"
            unpacked.mkdir()
            for name, data in decode_files(payload["files"]).items():
                path = unpacked / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            inner = make_adapter(payload)
            answer, steps, usage, error = inner.run_task(unpacked, payload["question"], working)
            value = dict(output=answer, steps=steps, usage=asdict(usage), error=error)
            native_results.append(value)
            raw = json.dumps(value).encode()
            frame = b"\x01\x00\x00\x00" + len(raw).to_bytes(4, "big") + raw
            audit = base64.b64encode(json.dumps(gateway.audit).encode()).decode()
            return dict(
                result=dict(
                    exit_code=0,
                    timed_out=False,
                    logs=base64.b64encode(frame).decode(),
                    audit={"corsi-gateway-audit.json": audit},
                ),
                resources=dict(task="mock-task", gateway="mock-gateway", network="mock-network"),
                run_id=request["run_id"],
                image_id="mock-transport-no-docker",
                cleanup_confirmed=True,
            )

    return LocalTransport, native_results


def _install_local_transport(monkeypatch, tmp_path, working, gateway, make_adapter):
    transport, native_results = _local_transport(tmp_path, working, gateway, make_adapter)
    monkeypatch.setattr(broker_target, "client_from_environment", transport)
    return native_results


@pytest.mark.parametrize(
    "fail_first",
    [
        pytest.param(False, id="first-request-succeeds"),
        pytest.param(True, id="502-stops-before-provider-retry"),
    ],
)
def test_codex_gateway_failure_agrees_with_broker_settlement(tmp_path, monkeypatch, fail_first):
    pytest.importorskip("openai_codex")
    expected_answer = "Worcester Cathedral"
    native_results = []
    faults = (
        {0: {"status": 502, "body": {"error": {"message": "synthetic temporary upstream failure"}}}}
        if fail_first
        else None
    )

    def respond(_req):
        return {
            "status": 200,
            "headers": {"content-type": "text/event-stream"},
            "sse_chunks": split_sse_frames(events(expected_answer)),
        }

    source = materialize_codex(tmp_path / "source")
    working = tmp_path / "task"
    working.mkdir()
    with dynamic_replay_server(respond, faults=faults, protocol="responses", model="mock-model") as upstream_srv:
        requests = upstream_srv.requests
        config = dict(model_name="mock-model", api_key="fixture", base_url=upstream_srv.base_url, max_tokens=128)
        gateway = ResponsesGateway(
            dict(llm=config, max_calls=3, timeout=5, downstream_sse=True),
            tmp_path / "gateway-audit.json",
        )
        with serve(handler(gateway)) as routed:
            native_results = _install_local_transport(
                monkeypatch,
                tmp_path,
                working,
                gateway,
                lambda payload: CodexAdapter(
                    dict(payload["config"], base_url=routed),
                    timeout=payload["timeout"],
                    max_calls=payload["max_calls"],
                    allow_web_search=payload["allow_web_search"],
                    _isolated_task=True,
                ),
            )
            adapter = CodexAdapter(
                config,
                timeout=20,
                container_image="mock:unused",
                model_only_network=True,
                trusted_model_gateway=True,
                upstream_stream=True,
                max_calls=3,
            )
            answer, steps, usage, error = adapter.run_task(
                source,
                "Context: King John is buried in Worcester Cathedral. "
                "Question: In which English cathedral is the tomb"
                " of King John? Return only the short answer.",
                working,
            )

    assert len(native_results) == 1
    native = native_results[0]
    records = gateway.audit["records"]
    assert [r["status_code"] for r in records] == ([502] if fail_first else [200])
    assert len(requests) == len(records) == 1
    assert gateway.audit["stopped"] is fail_first
    if fail_first:
        assert not native["output"] and "502" in native["error"]
        assert not answer and "Model HTTP 502" in error
        assert records[0]["error"] == "Model HTTP 502" and records[0]["usage"] is None
        assert usage.total_tokens == 0
    else:
        assert native["output"] == answer == expected_answer and native["error"] is error is None
        assert not gateway.audit["violations"]
        assert any(
            s.get("record", {}).get("type") == "codex.completed" and s["record"].get("status") == "completed"
            for s in native["steps"]
        )
        assert records[0]["error"] is None and records[0]["terminal_type"] == "response.completed"
        assert records[0]["terminal_usage"] is True and usage.total_tokens == 23
    assert usage.llm_calls == len(requests)
    assert usage.missing_usage_calls == int(fail_first) and usage.usage_unknown is fail_first
    assert next(s for s in steps if s["type"] == "trusted_model_gateway")["records"] == records
    evidence = dict(
        fail_first=fail_first,
        upstream_statuses=[r["status_code"] for r in records],
        native_answer=native["output"],
        native_error=native["error"],
        broker_answer=answer,
        broker_error=error,
        usage=asdict(usage),
    )
    (tmp_path / "reproduction.json").write_text(json.dumps(evidence, indent=2))


class BeforeUsageCommit(BaseException):
    pass


@pytest.mark.parametrize("expected,limit", [("42", 13), ("43", 13), ("42", 12)])
def test_liteagent_timeout_retries_inside_logical_step(tmp_path, monkeypatch, expected, limit):
    source = materialize_liteagent(tmp_path / "source")
    original = http.client.HTTPConnection

    with provider(editing=True) as (llm, requests):
        attempts = []

        class TimeoutOnce(original):
            def getresponse(self):
                attempts.append(1)
                if len(attempts) == 1:
                    raise TimeoutError("injected upstream timeout")
                return super().getresponse()

        monkeypatch.setattr(http.client, "HTTPConnection", TimeoutOnce)
        for key, value in (
            ("OPENAI_API_KEY", llm["api_key"]),
            ("OPENAI_BASE_URL", llm["base_url"]),
            ("MODEL_NAME", llm["model_name"]),
        ):
            monkeypatch.setenv(key, value)
        target = AgentTarget(
            tmp_path,
            "run",
            dict(
                backend="liteagent",
                model_api="chat_completions",
                max_turns=2,
                timeout=20,
                llm_max_retries=2,
                enable_file_tools=True,
                max_calls=3,
                trusted_model_gateway=True,
                upstream_stream=True,
            ),
        )
        store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
        snapshot = store.save(
            build_snapshot(
                {
                    path.relative_to(source).as_posix(): FileState(path.read_bytes())
                    for path in source.rglob("*")
                    if path.is_file()
                }
            )
        )
        directory = tmp_path
        archive = Archive(directory, "run", snapshots={"run": store})
        answers = tmp_path / "answers.jsonl"
        answers.write_text(
            json.dumps(
                dict(
                    task_id="task",
                    group="content",
                    prompt="Edit editable.txt, then answer.",
                    expected=expected,
                    grading="exact",
                )
            )
            + "\n"
        )
        config = dict(test=str(answers))
        prepared = ReferenceAnswerBenchmark.prepare(config, PreparationContext(directory, "run", "prepare-test", None))
        task = Task(**prepared["tasks"][0])
        prepared["conditions"]["grading_metering"] = dict(mode="none", no_model=True)
        benchmark = ReferenceAnswerBenchmark.create(
            prepared,
            ScoringContext(
                prepared,
                config,
                directory=directory,
                run_id="run",
                root_id=snapshot.snapshot_id,
            ),
        )
        options = dict(
            run_id="run",
            evaluation_id="test",
            snapshot_id=snapshot.snapshot_id,
            split="test",
        )
        grade_calls = []
        grade = benchmark.grade

        def count_grade(task, output, *, timeout):
            grade_calls.append(task.task_id)
            return grade(task, output, timeout=timeout)

        benchmark.grade = count_grade

        def interrupt(fact):
            assert fact["context"]["purpose"] == "target_usage"
            raise BeforeUsageCommit

        def evaluate(archive, meter):
            return Evaluator(
                (task,),
                target,
                benchmark,
                EvaluationRecorder(archive),
                prepared=prepared,
                usage_meter=meter,
            ).evaluate(**options)

        with pytest.raises(BeforeUsageCommit):
            evaluate(archive, UsageMeter("run", interrupt, token_limit=limit))
        assert UsageRecorder(archive).facts() == []
        assert grade_calls == [] and len(attempts) == 3
        assert [row["call"]["stage"] for row in EvaluationRecorder(archive).load("test") if row["kind"] == "call"] == [
            "execute"
        ]

        archive = Archive(directory, "run", snapshots={"run": store})
        ledger = UsageRecorder(archive)
        meter = UsageMeter("run", ledger, token_limit=limit)
        report = evaluate(archive, meter)
        bills = ledger.facts()
        (target_bill,) = [row for row in bills if row["context"]["purpose"] == "target_usage"]
        assert target_bill["usage"]["known_tokens"] == 12
        assert target_bill["usage"]["complete"] is False and target_bill["call_count"] == 3
        assert target_bill["context"]["snapshot_id"] == snapshot.snapshot_id
        assert target_bill["context"]["task_id"] == task.task_id
        assert meter.summary(purpose="target_usage")["incomplete_usage"] == 1
        assert len(attempts) == 3
        again = UsageMeter("run", ledger, token_limit=limit)
        again.restore(bills)
        assert evaluate(archive, again) == report
        assert ledger.facts() == bills and len(attempts) == 3

    (item,) = report["items"]
    if limit == 12:
        assert item["status"] == "cancelled" and item["score_source"] == "failure"
        assert report["valid"] == 0 and report["failure_scored"] == 1
        assert report["metrics"]["correct"] == 0 and grade_calls == []
        assert [call["stage"] for call in item["calls"]] == ["execute"]
        assert bills == [target_bill]
    else:
        assert item["status"] == "graded" and report["valid"] == 1
        assert report["failure_scored"] == 0 and grade_calls == [task.task_id]
        assert report["metrics"]["correct"] == int(expected == "42")
        assert report["metrics"]["tokens"] == 12
    result = item["calls"][0]["result"]
    assert result["token_usage"]["complete"] is False
    (reference,) = result["artifacts"]
    assert reference["sha256"] == artifact_digest(directory, reference["path"])
    output = json.loads((directory / reference["path"]).read_text())
    assert output["answer"] == "42" and output["error"] is None
    assert output["recovered_gateway_timeout"] and output["external_usage_complete"] is False
    usage = output["usage"]
    assert len(attempts) == usage["llm_calls"] == 3
    assert usage["missing_usage_calls"] == 1 and usage["total_tokens"] == 12
    turns = {
        step["record"]["turn"]
        for step in output["trace"]
        if step["type"] == "runtime_event" and step["record"]["kind"] == "model_turn"
    }
    assert turns == {1, 2}
    audit = next(step for step in output["trace"] if step["type"] == "trusted_model_gateway")
    assert audit["records"][0]["retryable_timeout"]
    assert [row["finish_reason"] for row in audit["records"][1:]] == ["tool_calls", "stop"]
    assert requests[-1]["messages"][-1]["role"] == "tool"
    assert next(step for step in output["trace"] if step["type"] == "trusted_model_gateway")["max_calls"] == 3

    # The accepted output and partial bill are independent of the private answer.
    matching_answer = tmp_path / "matching-answer.json"
    matching_answer.write_text(
        json.dumps({task.task_id: dict(split=task.split, content_id=task.content_id, expected="42", grading="exact")})
    )
    reference = dict(path=matching_answer.name, sha256=artifact_digest(tmp_path, matching_answer.name))
    matching_prepared = dict(
        public_artifacts=[],
        private_artifacts=[reference],
        conditions=dict(grader_id=ReferenceAnswerBenchmark.grader_id, grading=dict(answers=reference)),
    )
    alternative = ReferenceAnswerBenchmark.create(
        matching_prepared,
        ScoringContext(matching_prepared, {}, directory=tmp_path, run_id="run", root_id=snapshot.snapshot_id),
    )
    assert alternative.grade(task, result, timeout=5)["scores"] == {"correct": 1}


def test_contradictory_terminal_preserves_independent_recovery(tmp_path, monkeypatch):
    pytest.importorskip("openai_codex")
    reason = "max_output_tokens"
    from corsi.adapters.target.harness.agent import classify_failure
    from corsi.kernel.evaluation.evaluator import Recovery
    from tests.support.codex_provider import provider as responses_provider
    from tests.support.codex_provider import wire_events
    from tests.support.evaluation import Benchmark

    terminal = dict(
        type="response.completed",
        response=dict(
            id="limited",
            status="incomplete",
            usage=dict(input_tokens=20, output_tokens=3, total_tokens=23),
            incomplete_details=dict(reason=reason),
        ),
    )
    source = materialize_codex(tmp_path / "source")
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "codex-recovery"))
    snapshot = store.save(
        build_snapshot(
            {p.relative_to(source).as_posix(): FileState(p.read_bytes()) for p in source.rglob("*") if p.is_file()}
        )
    )
    monkeypatch.setenv("MODEL_NAME", "mock-model")
    target = AgentTarget(
        tmp_path / "run",
        "recovery",
        dict(
            backend="codex",
            max_tokens=16,
            max_retry_tokens=32,
            failure_policy="score",
            timeout=20,
            max_calls=3,
            container_image="mock:unused",
            model_only_network=True,
            trusted_model_gateway=True,
            upstream_stream=True,
        ),
    )
    attempts, facts = [], []

    class AnswerBenchmark(Benchmark):
        failure_scores = {"score": 0}

        def grade(self, task, output, *, timeout):
            assert output["answer"] == "42"
            return dict(scores={"score": 1}, artifacts=[])

    with responses_provider([wire_events(terminal), events("42")]) as (upstream, requests):

        class LocalTransport:
            @staticmethod
            def execute(request, **kwargs):
                payload = json.loads(decode_files(request["files"])["corsi-task-request.json"])
                directory = tmp_path / ("execution-" + str(len(attempts)))
                working = directory / "task"
                working.mkdir(parents=True)
                gateway = ResponsesGateway(
                    dict(
                        llm=dict(payload["config"], base_url=upstream, api_key="fixture"),
                        max_calls=3,
                        timeout=5,
                        downstream_sse=True,
                    ),
                    directory / "audit.json",
                )
                attempts.append(dict(execution_id=request["execution_id"], gateway=gateway))
                with serve(handler(gateway)) as routed:
                    transport, native = _local_transport(
                        directory,
                        working,
                        gateway,
                        lambda task: CodexAdapter(
                            dict(task["config"], base_url=routed),
                            timeout=task["timeout"],
                            max_calls=task["max_calls"],
                            allow_web_search=task["allow_web_search"],
                            _isolated_task=True,
                        ),
                    )
                    result = transport().execute(request, **kwargs)
                attempts[-1]["native"] = native[0]
                return result

        monkeypatch.setattr(broker_target, "client_from_environment", LocalTransport)
        tasks = [Task("question", "question", "test", {"prompt": "Return only 42."})]
        benchmark = AnswerBenchmark()
        evaluator = Evaluator(tasks, target, benchmark, facts.append, prepared=evaluation_prepared(benchmark, tasks))
        report = evaluator.evaluate(
            run_id="recovery",
            evaluation_id="eval",
            snapshot_id=snapshot.snapshot_id,
            split="test",
            recovery=Recovery(max_retries=1, initial_delay=0, max_delay=0),
        )

    calls = [call for call in report["items"][0]["calls"] if call["stage"] == "execute"]
    failure = calls[0]["failure_facts"]["output"]
    assert failure["failure_kind"] == classify_failure(failure["error"], failure["trace"]) == "output_limit", failure[
        "error"
    ]
    assert "Upstream Responses protocol error" in failure["error"]
    assert not failure["answer"] and failure["usage"]["total_tokens"] == 23
    native = attempts[0]["native"]
    assert native["output"] == "" and "Upstream Responses protocol error" in native["error"]
    assert any(
        step.get("record", {}).get("type") == "codex.completed" and step["record"].get("status") == "failed"
        for step in native["steps"]
    )
    first = attempts[0]["gateway"]
    (record,) = first.audit["records"]
    assert first.audit["stopped"] and record["finish_reason"] == reason
    assert (
        record["response_status"] == "incomplete"
        and record["incomplete_details"] == terminal["response"]["incomplete_details"]
    )
    status, error = first.invoke(dict(input=[], stream=True))
    assert status == 400 and json.loads(error)["error"]["code"] == "upstream_protocol_error"
    assert len(calls) == len(attempts) == len(requests) == 2
    assert len({attempt["execution_id"] for attempt in attempts}) == 2
    assert all(len(attempt["gateway"].audit["records"]) == 1 for attempt in attempts)
    assert [body["max_output_tokens"] for _, body in requests] == [16, 32]
    assert sum(fact["kind"] == "recovery" for fact in facts) == 1
    assert calls[1]["result"]["output"]["answer"] == "42"
    assert not attempts[1]["gateway"].audit["stopped"]
    assert report["metrics"]["score"] == 1
