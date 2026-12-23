# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise an on-demand history tool in the actual Broker editing Worker."""

import json
import os
from dataclasses import asdict

import pytest

from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.contracts.models import DiagnosisReport, FileState, OperatorContext, ScopeSpec
from corsi.kernel.state.history import HistoryService
from corsi.orchestration.operator.optimize.native_agent import NativeOptimize
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.sandbox.docker_api import DockerAPI
from corsi.substrate.storage._archive_storage import artifact_digest, read_regular
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import build_snapshot
from tests.support.container_resources import address, assert_removed
from tests.support.liteagent_http import provider
from tests.support.sandbox_broker import SECRET, service
from tests.unit_tests.kernel.runtime_scenarios import Benchmark, Target, make_kernel

pytestmark = pytest.mark.live_env


class ArtifactTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        result = super().execute(snapshot_id, task, timeout=timeout)
        archive = Archive(self.log.parent / "run" / "execution-output", "run")
        reference = archive.write_json_artifact(
            f"{snapshot_id}/{task.task_id}.json",
            {"observation": "Observed valid formatting", "private_log": "NEVER_EXPOSE_LOG"},
        )
        return dict(result, artifacts=[dict(reference, path=f"execution-output/{reference['path']}")])


class PublicFeedbackBenchmark(Benchmark):
    @classmethod
    def create(cls, prepared, context):
        benchmark = super().create(prepared, context)
        benchmark.context = context
        return benchmark

    def grade(self, task, output, *, timeout):
        (reference,) = output["artifacts"]
        assert artifact_digest(self.context.directory, reference["path"]) == reference["sha256"]
        raw = json.loads(read_regular(self.context.directory, reference["path"]))
        public = dict(
            hint="Use a reusable format",
            execution_artifacts={
                "summary": raw["observation"] + "\napi_key=EXAMPLE_PRIVATE_TOKEN",
            },
        )
        return dict(super().grade(task, output, timeout=timeout), public_feedback=public)


class PriorCandidateOptimize:
    def optimize(self, candidate, diagnosis, ctx):
        candidate.write_bytes("prompts/system.md", b"# other candidate\n")


def tool_call(name, arguments, index):
    return dict(
        id=f"tool-{index}",
        type="function",
        function=dict(name=name, arguments=json.dumps(arguments)),
    )


@pytest.mark.skipif(
    not os.environ.get("CORSI_WORKER_HISTORY_IMAGE"), reason="Requires a history-capable LiteAgent image"
)
def test_optimize_delegates_history_queries_to_broker_edit_worker(tmp_path, monkeypatch):
    image = os.environ["CORSI_WORKER_HISTORY_IMAGE"]
    worker = dict(
        backend="liteagent",
        container_image=image,
        model_api="chat_completions",
        reasoning_effort="high",
        max_turns=5,
        edit_max_turns=5,
        edit_timeout=35,
        max_calls=5,
    )
    prompt_path = "prompts/system.md"
    kernel, root = make_kernel(
        tmp_path / "run",
        root_path=prompt_path,
        model=dict(
            provider="openai",
            model_name="local-test",
            client=dict(module="corsi.adapters.worker.client", name="AgentClient", config=worker),
        ),
    )
    kernel.benchmark.update(module=__name__, name="PublicFeedbackBenchmark")
    kernel.target.update(module=__name__, name="ArtifactTarget")
    scope = ScopeSpec(
        editable_globs=(prompt_path,),
        readonly_globs=("docs/guide.md",),
        no_access_globs=("secret.txt",),
    )
    kernel.scope = ScopeGuard(scope)
    kernel.config["scope"] = asdict(scope)
    root = kernel.snapshots.save(
        build_snapshot(
            {
                **root.files,
                "docs/guide.md": FileState(b"READONLY_GUIDE"),
                "secret.txt": FileState(b"NEVER_EXPOSE_SNAPSHOT_SECRET"),
            }
        )
    )
    binding = dict(
        module=NativeOptimize.__module__,
        name="NativeOptimize",
        config=NativeOptimize.normalize_config(dict(history_enabled=True, history_max_queries=24), base_dir=None),
    )
    kernel.operators["optimize"] = kernel.config["operators"]["optimize"] = dict(
        module=__name__,
        name="PriorCandidateOptimize",
        config={},
    )
    runtime = OrchestrationRuntime(kernel)
    baseline = runtime.evaluate("root-train", root.snapshot_id, "train")
    runtime.start("attempt-other", parent=root.snapshot_id)
    mutation = runtime.call(
        runtime.operators.optimize,
        key="attempt-other:optimize",
        stage_input=dict(
            attempt="attempt-other",
            parent=root.snapshot_id,
            ctx=OperatorContext(call_id="attempt-other"),
            diagnosis=DiagnosisReport(root.snapshot_id, "Prepare historical candidate."),
            history=(),
        ),
    )
    other_id = mutation["snapshot_id"]
    runtime.record_candidate("attempt-other", root.snapshot_id, mutation, baseline)
    other_train = runtime.evaluate("other-train", other_id, "train", "attempt-other")
    execution = other_train["items"][0]["calls"][0]
    assert execution["result"] is not None, execution
    raw_ref = execution["result"]["artifacts"][0]
    assert "public_feedback" in other_train["items"][0], other_train["items"][0]
    publication = other_train["items"][0]["public_feedback"]["execution_artifacts"]["summary"]
    assert publication == "Observed valid formatting\napi_key=[REDACTED]"
    runtime.evaluate("sealed-val", other_id, "val", "attempt-other")
    kernel.evaluate("sealed-test", other_id, "test", "attempt-other")
    kernel.evaluate_owned(other_id, "train", evaluation_id="manual-train", initialization={"deadline": None})
    runtime.commit_candidate_decision(
        "attempt-other",
        candidate_id=other_id,
        status="dead",
        reason="PRIVATE_VERDICT_REASON",
        candidate_evaluations=["other-train"],
    )
    kernel.operators["optimize"] = kernel.config["operators"]["optimize"] = binding
    runtime = OrchestrationRuntime(kernel)

    snapshot_view = dict(kind="snapshot_view", snapshot_id=other_id)
    artifacts = dict(kind="execution_artifacts", evaluation_id="other-train", task_id="train", repetition=0)
    discover = [
        dict(kind="candidates", status="dead"),
        snapshot_view,
        dict(snapshot_view, path=prompt_path),
        dict(snapshot_view, path="docs/guide.md"),
        dict(snapshot_view, path="secret.txt"),
        dict(snapshot_view, path="../archive.jsonl"),
        dict(kind="evaluation", evaluation_id="sealed-val"),
        dict(artifacts, evaluation_id="sealed-test", task_id="test"),
        dict(artifacts, evaluation_id="manual-train"),
        dict(artifacts, name=raw_ref["path"]),
        dict(artifacts, **raw_ref),
        dict(artifacts, repetition=1),
    ]
    local = HistoryService(
        kernel,
        parent_id=root.snapshot_id,
        config=binding["config"],
        train_feedback_only=True,
    )
    expected = [local.query(query) for query in discover]
    (candidate,) = json.loads(expected[0]["content"])
    assert candidate["snapshot_id"] == other_id != root.snapshot_id
    assert (candidate["status"], candidate["search_status"]) == ("search_decided", "dead")
    assert "search_decision" not in candidate and "reason" not in candidate
    assert json.loads(expected[1]["content"]) == ["docs/guide.md", prompt_path]
    assert expected[2]["content"] == "# other candidate\n"
    assert expected[3]["content"] == "READONLY_GUIDE"
    assert all("error" in result for result in expected[4:])
    train_query = dict(kind="evaluation", evaluation_id="other-train", limit=100)
    train_page = local.query(train_query)
    names = local.query(artifacts)
    assert json.loads(names["content"]) == ["summary"]
    artifact_query = dict(artifacts, name="summary", limit=12)
    artifact_page = local.query(artifact_query)
    train_rest = local.query(dict(train_query, offset=train_page["next_offset"], limit=12000))
    artifact_rest = local.query(dict(artifact_query, offset=artifact_page["next_offset"], limit=12000))
    public = json.loads(train_page["content"] + train_rest["content"])["items"][0]["public_feedback"]
    assert public == {"hint": "Use a reusable format"}
    assert artifact_page["content"] + artifact_rest["content"] == publication
    hint = public["hint"]

    observed = []

    def scripted_provider(response):
        previous = [
            json.loads(row["content"])
            for row in calls[-1]["messages"]
            if row["role"] == "tool" and row["tool_call_id"].startswith("tool-") and row["tool_call_id"] != "tool-edit"
        ]
        observed[:] = previous
        turn = len(calls)
        if turn == 1:
            requests = [tool_call("history_query", discover[0], 0)]
        elif turn == 2:
            (entry,) = json.loads(previous[0]["content"])
            (evaluation,) = entry["evaluations"]
            queries = [
                dict(query, snapshot_id=entry["snapshot_id"]) if "snapshot_id" in query else query
                for query in discover[1:]
            ]
            requests = [
                *(tool_call("history_query", query, i) for i, query in enumerate(queries, 1)),
                tool_call("history_query", dict(train_query, evaluation_id=evaluation["evaluation_id"]), "train"),
                tool_call("history_query", artifacts, "names"),
                tool_call("history_query", artifact_query, "artifact"),
            ]
        elif turn == 3:
            requests = [
                tool_call(
                    "history_query",
                    dict(
                        train_query,
                        offset=previous[-3]["next_offset"],
                        limit=12000,
                    ),
                    "train-rest",
                ),
                tool_call(
                    "history_query",
                    dict(
                        artifact_query,
                        offset=previous[-1]["next_offset"],
                        limit=12000,
                    ),
                    "artifact-rest",
                ),
            ]
        elif turn == 4:
            feedback = json.loads(previous[-5]["content"] + previous[-2]["content"])
            learned = feedback["items"][0]["public_feedback"]["hint"]
            evidence = (previous[-3]["content"] + previous[-1]["content"]).splitlines()[0]
            historical = previous[2]["content"].strip()
            requests = [
                tool_call(
                    "write_file",
                    dict(
                        path=prompt_path,
                        content=f"{historical}\n# {learned}\n# {evidence}\n",
                    ),
                    "edit",
                )
            ]
        else:
            return
        response["choices"][0].update(
            message=dict(role="assistant", content=None, tool_calls=requests),
            finish_reason="tool_calls",
        )

    with provider(host="0.0.0.0", transform=scripted_provider) as (origin, calls):
        gateway = dict(llm=address(origin), max_calls=5, timeout=10)
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {"local-test": gateway}, [image])
        with service(broker) as url:
            secret = tmp_path / "secret"
            secret.write_text(SECRET)
            for key, value in dict(
                CORSI_BROKER_URL=url,
                CORSI_BROKER_SECRET_FILE=str(secret),
                OPENAI_API_KEY=origin["api_key"],
                OPENAI_BASE_URL=origin["base_url"],
                MODEL_NAME="local-test",
            ).items():
                monkeypatch.setenv(key, value)
            runtime.start("attempt-edit", parent=root.snapshot_id)
            result = runtime.call(
                runtime.operators.optimize,
                key="edit-with-history",
                stage_input=dict(
                    attempt="attempt-edit",
                    parent=root.snapshot_id,
                    ctx=OperatorContext(call_id="attempt-edit"),
                    diagnosis=DiagnosisReport(root.snapshot_id, "Improve source."),
                    history=(),
                ),
            )
    assert observed == [*expected, train_page, names, artifact_page, train_rest, artifact_rest]
    assert len(calls) == 5
    tools = calls[0]["tools"]
    (tool,) = [tool for tool in tools if tool["function"]["name"] == "history_query"]
    assert "snapshot_view" in tool["function"]["parameters"]["properties"]["kind"]["enum"]
    assert kernel.snapshots.load(result["snapshot_id"]).files[prompt_path].content == (
        f"# other candidate\n# {hint}\n# Observed valid formatting\n".encode()
    )
    exposed = json.dumps(observed)
    assert all(
        secret not in exposed
        for secret in (
            "EXAMPLE_PRIVATE_TOKEN",
            "NEVER_EXPOSE_LOG",
            "NEVER_EXPOSE_SNAPSHOT_SECRET",
            "PRIVATE_VERDICT_REASON",
            raw_ref["path"],
            raw_ref["sha256"],
        )
    )
    (record,) = [json.loads(path.read_text()) for path in broker.directory.glob("*.json")]
    assert record["worker_history"] and record["cleanup_confirmed"]
    assert_removed(DockerAPI(), record["resources"])
