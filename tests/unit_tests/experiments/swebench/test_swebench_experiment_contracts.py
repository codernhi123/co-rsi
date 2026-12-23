# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated SWE-bench evolution summary, historical reference, trace projection, and preflight contracts."""

import json
import subprocess
import sys
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest
import yaml

from corsi.adapters.benchmark.swebench import reference as preparation
from corsi.adapters.benchmark.swebench.benchmark import SWEBench
from corsi.adapters.benchmark.swebench.official import EVALUATOR_VERSION
from corsi.adapters.benchmark.swebench.reference import broker_readiness, child_config, validate
from corsi.adapters.benchmark.swebench.reports import reference as swebench_reference
from corsi.adapters.benchmark.swebench.reports.evolution_summary import audit_evolution, compare, verify_resume
from corsi.adapters.benchmark.swebench.reports.reference import read_evaluation, read_historical_parent, read_reference
from corsi.adapters.benchmark.swebench.trace import scored_trace
from corsi.contracts.models import FileState
from corsi.harness.dsh import release_identity
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run import FORMAT_FILE, RECORD_FORMAT
from corsi.kernel.state.run import validate as validate_format
from corsi.substrate.sandbox.client import BrokerClient
from corsi.substrate.sandbox.payload import TRANSPORT
from corsi.substrate.storage.archive import Archive, ArchiveError
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.paths import PROJECT


def _write_json(root, path, value):
    destination = root / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(value).encode()
    destination.write_bytes(content)
    return sha256(content).hexdigest()


def _prepared_run(root, reference=None):
    gate = {"value": {"$type": "Decision", "fields": {"accepted": False, "reason": "unchanged"}}}
    gate_path = "runtime/gate.json"
    gate_ref = {"path": gate_path, "sha256": _write_json(root / "run", gate_path, gate)}
    store = SnapshotStore(root / "run", FileRules(lambda _: True, "test"))
    initial = store.save(
        build_snapshot(
            {
                "prompts/system.md": FileState(b"parent"),
                "configuration": FileState(b"fixed"),
            }
        )
    )
    candidate = store.save(
        build_snapshot(
            {
                "prompts/system.md": FileState(b"revised"),
                "configuration": FileState(b"fixed"),
            },
            parent=initial,
        )
    )
    terminal = dict(kind="attempt_finished", status="rejected_gate", reason="unchanged")
    run = dict(
        status="stopped",
        complete_read=True,
        run_id=root.name,
        root_id=initial.snapshot_id,
        selected_version=initial.snapshot_id,
        usage={"known_calls": 4, "known_tokens": 23},
        attempts=[
            dict(
                attempt_id="attempt-0",
                terminal=dict(event=terminal),
                records=[dict(event=dict(stage="gate", status="rejected", artifacts=[gate_ref]))],
            )
        ],
        evaluations=[
            dict(
                evaluation_id=name,
                split=split,
                complete=True,
                snapshot_id=candidate.snapshot_id if name.endswith(":candidate-val") else initial.snapshot_id,
                conditions=dict(grader="swebench:4.1.0", tasks=[[split, "content"]]),
                metrics=dict(resolved=0.0),
            )
            for name, split in (
                ("baseline", "val"),
                ("attempt-0:train", "train"),
                ("attempt-0:parent-val", "val"),
                ("attempt-0:candidate-val", "val"),
                ("test-audit", "test"),
            )
        ],
        call_artifacts={},
    )
    if reference is not None:
        path = "executions/call/artifacts/paired-reference.json"
        run["call_artifacts"]["attempt-0:diagnose"] = [
            dict(path=path, sha256=_write_json(root / "run", path, reference)),
        ]
    _write_json(root, "reports/report.json", run)
    return run


def test_swebench_comparison_import_is_independent_of_reports_and_official_adapter():
    script = """
import sys
from corsi.adapters.benchmark.swebench.reports.comparison import compare
assert callable(compare)
assert "corsi.application" not in sys.modules
assert "corsi.adapters.benchmark.swebench.official" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_summary_checks_gate_reference_and_matched_evaluations(tmp_path):
    ref = dict(
        run_id="dsh",
        evaluation_id="frozen-test",
        snapshot_id="dsh-root",
        items=[
            dict(task_id="train", content_id="content", repetition=0, resolved=1),
        ],
    )
    autonomous, paired = tmp_path / "autonomous", tmp_path / "paired"
    _prepared_run(autonomous)
    report = _prepared_run(paired, ref)
    left = audit_evolution(autonomous)
    right = audit_evolution(paired, reference=ref)
    assert compare(left, right)["paired"]["outcome"] == "rejected_gate"
    assert right["candidate_scope"]["paths"] == ["prompts/system.md"]

    report["evaluations"][-1]["conditions"]["tasks"] = [["different", "other"]]
    _write_json(paired, "reports/report.json", report)
    with pytest.raises(ValueError, match="different evaluation conditions"):
        compare(left, audit_evolution(paired, reference=ref))

    _write_json(paired / "run", "executions/call/artifacts/paired-reference.json", {})
    with pytest.raises(ValueError, match="Artifact changed"):
        audit_evolution(paired, reference=ref)


def test_verify_resume_accepts_reuse_and_rejects_new_bill(tmp_path, monkeypatch):
    report = _prepared_run(tmp_path)
    archive = tmp_path / "run" / "archive.jsonl"
    archive.write_bytes(b'{"sequence":1}\n')
    calls = []

    def invoke(command, *, check, timeout):
        calls.append(command)

    monkeypatch.setattr("subprocess.run", invoke)
    result = verify_resume(tmp_path)
    assert result["archive_unchanged"] is True
    assert result["known_calls"] == 4
    assert "--resume" in calls[0] and "--audit-final" in calls[0]

    def charged(command, *, check, timeout):
        report["usage"]["known_calls"] += 1
        _write_json(tmp_path, "reports/report.json", report)

    monkeypatch.setattr("subprocess.run", charged)
    with pytest.raises(ValueError, match="Resume changed"):
        verify_resume(tmp_path)


def _archived_reference(directory, *, evaluation_id, split, backend, runtime=None, events=()):
    run = directory / "run"
    store = SnapshotStore(run, FileRules(lambda _: True, "fixture"))
    snapshot = store.save(build_snapshot({"solver.py": FileState(b"pass\n")}))
    archive = Archive(run, "reference-run", snapshots={"reference-run": store})
    snapshot_id = snapshot.snapshot_id
    journal = Journal(archive)
    journal.put(
        "recipe:identity",
        dict(
            run_id=archive.run_id,
            implementations={},
            config=dict(orchestrator={}, loop=dict(budget=dict(currency="USD", cost_basis="estimate"))),
        ),
    )
    journal.put("recipe:root", dict(root_id=snapshot_id))
    archive.write_json_artifact(
        FORMAT_FILE,
        dict(
            schema_version=1,
            record_format=RECORD_FORMAT,
            framework_version="0.0.1",
        ),
    )

    grader = f"swebench:{EVALUATOR_VERSION}"
    output = dict(
        task_id="task",
        content_id="content",
        repetition=0,
        snapshot_id=snapshot_id,
        model_patch="preview",
        trace=[dict(agent_id=backend), *events],
    )
    if runtime is not None:
        output["trace"].append(runtime)
    trace = archive.write_json_artifact("agent-outputs/result.json", output)
    patch = archive.write_artifact("agent-outputs/git.patch", b"fixed patch")
    execution = dict(status="completed", output=output, artifacts=[trace, patch], result_artifacts={"git_patch": patch})
    grade = archive.write_json_artifact("grading-evidence/call/swebench-grades/result.json", dict(resolved=1))
    conditions = dict(
        grader=grader,
        runtime="fixture",
        tasks=[["task", "content"]],
        repetitions=1,
        failure_scores={name: metric["failure_score"] for name, metric in SWEBench.metrics.items()},
        metrics=SWEBench.metrics,
        primary_metric="resolved",
        grading_metering=dict(mode=SWEBench.metering, no_model=SWEBench.no_model),
    )
    scores = dict(resolved=1, tokens=1)
    journal.put("recipe:benchmark", dict(schema_version=2, tasks=[dict(split=split)], conditions=conditions))
    report = dict(
        run_id=archive.run_id,
        evaluation_id=evaluation_id,
        snapshot_id=snapshot_id,
        split=split,
        attempt_id=None,
        complete=True,
        conditions=conditions,
        conditions_id="fixture",
        items=[
            dict(
                task_id="task",
                snapshot_id=snapshot_id,
                repetition=0,
                status="graded",
                score_source="graded",
                scores=scores,
                calls=[
                    dict(stage="execute", result=execution),
                    dict(stage="grade", result=dict(artifacts=[grade])),
                ],
            )
        ],
        planned=1,
        valid=1,
        errors=0,
        cancelled=0,
        not_started=0,
        coverage=1,
        denominator=1,
        failure_scored=0,
        missing_policy="failure_score",
        metrics=scores,
    )
    EvaluationRecorder(archive)(dict(kind="report", report=report))
    return snapshot_id, grade


@pytest.mark.parametrize(
    ("evaluation_id", "split", "backend"),
    [("frozen-test", "test", "dsh"), ("attempt-0:train", "train", "jiuwenswarm")],
)
def test_reference_is_read_only_and_requires_committed_evidence(
    tmp_path,
    evaluation_id,
    split,
    backend,
):
    snapshot_id, grade = _archived_reference(
        tmp_path,
        evaluation_id=evaluation_id,
        split=split,
        backend=backend,
    )
    run = tmp_path / "run"
    before = {path.relative_to(run): path.read_bytes() for path in run.rglob("*") if path.is_file()}

    def reference():
        if backend == "dsh":
            return read_reference(tmp_path, {"task"}, allow_subset=True)
        return read_historical_parent(tmp_path, {"task"})

    result = reference()
    assert (result["run_id"], result["snapshot_id"], result["evaluation_id"]) == (
        "reference-run",
        snapshot_id,
        evaluation_id,
    )
    (item,) = result["items"]
    assert item["evidence"]["patch_sha256"] == sha256(b"fixed patch").hexdigest()
    assert item["evidence"]["grade"] == grade
    assert item["evidence"]["resolved"] == 1
    _, _, eval_report = read_evaluation(tmp_path, evaluation_id)
    assert eval_report["evaluation_id"] == evaluation_id
    validate_format(run, None)
    assert {path.relative_to(run): path.read_bytes() for path in run.rglob("*") if path.is_file()} == before

    patch = run / "agent-outputs/git.patch"
    patch.write_bytes(b"changed patch")
    with pytest.raises((ArchiveError, ValueError), match="differ|changed"):
        reference()
    patch.write_bytes(b"fixed patch")

    (run / grade["path"]).write_text('{"resolved":0}')
    with pytest.raises((ArchiveError, ValueError), match="changed"):
        reference()


@pytest.mark.parametrize("error, status", [("transient target failure", "completed"), (None, "failed")])
@pytest.mark.parametrize("stop_event", ["workspace_stop", "swebench_stop"])
def test_scored_pair_uses_only_final_successful_calls(error, status, stop_event):
    old_ref = dict(path="agent-outputs/failed.json", sha256="old")
    old_grade = dict(path="grading-evidence/call/swebench-grades/failed.json", sha256="old")
    trace = dict(path="agent-outputs/recovered.json", sha256="new")
    grade = dict(path="grading-evidence/call/swebench-grades/recovered.json", sha256="new")
    patch = dict(path="agent-outputs/recovered.patch", sha256="a" * 64)
    output = dict(task_id="task", repetition=0, snapshot_id="root", content_id="input", model_patch="")
    failed_output = dict(output, trace=[dict(type=stop_event, reason="output_limit")])
    completed_output = dict(output, trace=[dict(type=stop_event, reason="turn_limit")])
    completed = dict(
        status="completed", output=completed_output, artifacts=[trace, patch], result_artifacts={"git_patch": patch}
    )
    item = dict(
        task_id="task",
        repetition=0,
        snapshot_id="root",
        status="graded",
        score_source="graded",
        scores=dict(resolved=0),
        calls=[
            dict(stage="execute", error=error, result=dict(status=status, output=failed_output, artifacts=[old_ref])),
            dict(stage="execute", result=completed),
            dict(stage="grade", error="transient grader failure", result=dict(artifacts=[old_grade])),
            dict(stage="grade", result=dict(artifacts=[grade])),
        ],
    )
    private = scored_trace(item, backend="dsh", content_id="input", private_grade=True)
    assert (private["trace"], private["grade"], private["resolved"]) == (trace, grade, 0)
    assert private["termination"] == "turn_limit"
    public = operator_feedback(dict(split="train", items=[item]))["items"][0]
    assert scored_trace(public, backend="jiuwenswarm", content_id="input")["trace"] == trace
    assert scored_trace(public, backend="dsh", content_id="input", private_grade=True) is None
    item["calls"].pop(1)
    assert scored_trace(item, backend="dsh", content_id="input", private_grade=True) is None
    item["calls"].insert(1, dict(stage="execute", result=dict(completed, result_artifacts={})))
    assert scored_trace(item, backend="dsh", content_id="input", private_grade=True) is None


def test_reference_preflight_checks_the_dsh_broker(monkeypatch, tmp_path):
    config = yaml.safe_load((PROJECT / "examples/swebench/jiuwenswarm-trace-comparison-smoke.yaml").read_text())
    config["trace_reference"].update(
        broker_url_env="CORSI_DSH_BROKER_URL",
        broker_secret_file_env="CORSI_DSH_BROKER_SECRET_FILE",
    )
    monkeypatch.delenv("CORSI_DSH_BROKER_URL", raising=False)
    monkeypatch.delenv("CORSI_DSH_BROKER_SECRET_FILE", raising=False)
    monkeypatch.setenv("CORSI_BROKER_URL", "http://jiuwen.invalid")

    (missing,) = broker_readiness(config)
    assert missing["id"] == "broker.dsh_reference"
    assert missing["status"] == "fail"
    assert "CORSI_DSH_BROKER_URL" in missing["remediation"]

    secret = tmp_path / "auth"
    secret.write_text("a" * 32, encoding="utf-8")
    monkeypatch.setenv("CORSI_DSH_BROKER_URL", "http://dsh.invalid")
    monkeypatch.setenv("CORSI_DSH_BROKER_SECRET_FILE", str(secret))
    monkeypatch.setenv("MODEL_NAME", "model")
    capabilities = ["physical_max_calls"]

    def health(client):
        assert client.url.hostname == "dsh.invalid"
        return dict(transport=TRANSPORT, capabilities=capabilities, gateway_max_calls={"model": 24})

    monkeypatch.setattr(BrokerClient, "health", health)
    (unavailable,) = broker_readiness(config)
    assert unavailable["status"] == "fail"
    assert "transport capabilities" in unavailable["remediation"]
    capabilities.append("messages_sse")
    (ready,) = broker_readiness(config)
    assert ready["status"] == "pass"

    config["trace_reference"] = {"archive_env": "CORSI_SWEBENCH_PAIRED_ARCHIVE"}
    assert broker_readiness(config) == []


def test_reference_uses_its_own_gateway_and_inherits_workspace_cache(monkeypatch):
    config = yaml.safe_load((PROJECT / "examples/swebench/jiuwenswarm-dsh-ahe-smoke.yaml").read_text())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://host.docker.internal:8080/anthropic")
    monkeypatch.setenv("MODEL_NAME", "fixture")
    monkeypatch.setenv("CORSI_BROKER_URL", "http://primary.invalid")
    assert broker_readiness(config)[0]["status"] == "pass"
    child = child_config(config)
    assert child["broker"] == {
        "max_calls": 24,
        "artifact_stores": {
            "CORSI_GIT_WORKSPACE_ARTIFACTS": {"dataset_cache": "workspaces"},
        },
    }
    assert child["target"]["runtime"]["api_key_env"] == "ANTHROPIC_API_KEY"


def test_summary_requires_committed_candidate_validation(tmp_path):
    paired = tmp_path / "paired"
    report = _prepared_run(paired)
    original_id = "attempt-0:candidate-val"
    recovered_id = f"{original_id}:recovery:1"
    original = next(item for item in report["evaluations"] if item["evaluation_id"] == original_id)
    original["complete"] = False
    recovered = dict(original, evaluation_id=recovered_id, complete=True)
    report["evaluations"].append(recovered)
    report["attempts"][0]["terminal"]["event"]["evaluation_refs"] = [dict(evaluation_id=recovered_id)]
    _write_json(paired, "reports/report.json", report)

    with pytest.raises(ValueError, match="Missing complete official evaluation: attempt-0:candidate-val"):
        audit_evolution(paired)


def test_reference_rejects_previous_record_format(tmp_path):
    _archived_reference(tmp_path, evaluation_id="frozen-test", split="test", backend="dsh")
    marker = tmp_path / "run" / FORMAT_FILE
    marker.write_text(
        json.dumps(dict(schema_version=1, record_format="recipe-v1-orchestrator", framework_version="old"))
    )
    with pytest.raises(ValueError, match="record_format"):
        read_reference(tmp_path, {"task"})


def test_source_reference_requires_the_same_fixed_dsh_release(tmp_path):
    release = dict(commit="a" * 40, version="fixture")
    runtime = dict(type="runtime_identity", agent_id="dsh", release=release, artifact=None)
    _archived_reference(tmp_path, evaluation_id="frozen-test", split="test", backend="dsh", runtime=runtime)

    assert (
        read_reference(tmp_path, {"task"}, allow_subset=True, expected_release=release)["items"][0]["evidence"][
            "resolved"
        ]
        == 1
    )
    with pytest.raises(ValueError, match="Scored DSH runtime differs"):
        read_reference(tmp_path, {"task"}, allow_subset=True, expected_release=dict(release, version="different"))


def test_reference_counts_complete_bash_trace_before_freezing_events(tmp_path):
    from corsi.algorithm.ahe.swebench.operators.diagnose.trace_comparison import _prompt_trace

    events = []
    for index in range(24):
        events.extend(
            [
                dict(
                    type="runtime_event",
                    record=dict(
                        type="tool/call",
                        data=dict(name="bash", callId=str(index), arguments=dict(command="cat module.py")),
                    ),
                ),
                dict(
                    type="runtime_event",
                    record=dict(
                        type="tool/result",
                        data=dict(
                            message=dict(
                                toolCallId=str(index),
                                isError=False,
                                content=[dict(type="text", text="[Command finished with exit code 0]")],
                            )
                        ),
                    ),
                ),
            ]
        )
    events.extend(
        [
            dict(type="workspace_stop", reason="physical_call_limit"),
            dict(type="trusted_model_gateway", records=[dict(finish_reason="tool_use")]),
        ]
    )
    _archived_reference(tmp_path, evaluation_id="frozen-test", split="test", backend="dsh", events=events)

    reference = read_reference(tmp_path, {"task"})["items"][0]["evidence"]
    assert len(reference["events"]) == 48
    frozen = read_reference(tmp_path, {"task"}, max_frozen_events=4)["items"][0]["evidence"]
    omitted, *retained = frozen["events"]
    assert omitted == {"omitted_events": 44}
    assert [event["phase"] for event in retained] == ["call", "result", "call", "result"]
    assert frozen["call_counts"] == reference["call_counts"] == {"bash": 24}
    side = _prompt_trace(reference, 1000)
    assert json.loads(side["events"])["calls"] == {"bash": 24}
    assert side["call_counts"] == {"bash": 24} and side["call_counts_exact"] is True
    assert side["retained_events"] + side["omitted_events"] == side["event_count"] == 48
    assert side["model_gateway"] == {"calls": 1, "finish_reason": "tool_use"}
    assert side["termination"] == "physical_call_limit"


@pytest.fixture
def source_component_config():
    directory = PROJECT / "examples/swebench"
    config = yaml.safe_load((directory / "jiuwenswarm-trace-comparison-smoke.yaml").read_bytes())
    source = yaml.safe_load((directory / "jiuwenswarm-dsh-ahe-smoke.yaml").read_bytes())
    config["target"] = source["target"]
    config["worker"] = source["worker"]
    optimize = source["orchestrator"]["operators"]["optimize"]
    optimize["config"].pop("require_trace_evidence")
    config["orchestrator"]["operators"]["optimize"] = optimize
    return config


def test_source_reference_requires_the_jiuwenswarm_editor():
    directory = PROJECT / "examples/swebench"
    paired = yaml.safe_load((directory / "jiuwenswarm-dsh-ahe-formal.yaml").read_bytes())
    legacy = yaml.safe_load((directory / "jiuwenswarm-ahe-control-formal.yaml").read_bytes())
    paired["orchestrator"]["operators"]["optimize"] = legacy["orchestrator"]["operators"]["optimize"]
    with pytest.raises(ValueError, match="requires AHEJiuwenSwarmMutator"):
        validate(paired)


def test_source_reference_requires_a_worker_that_supports_ask():
    path = PROJECT / "examples/swebench/jiuwenswarm-dsh-ahe-formal.yaml"
    paired = yaml.safe_load(path.read_bytes())
    paired["worker"]["operations"] = ["edit"]
    with pytest.raises(ValueError, match="JiuwenSwarm Worker with ask enabled"):
        validate(paired)


def test_source_reference_requires_one_shared_workspace_root():
    path = PROJECT / "examples/swebench/jiuwenswarm-dsh-ahe-formal.yaml"
    paired = yaml.safe_load(path.read_bytes())
    validate(paired)
    operators = paired["orchestrator"]["operators"]
    optimize = operators["optimize"]["config"]
    optimize["reference_workspace_root"] = "different/reference"
    with pytest.raises(ValueError, match="workspace_root must match Optimize reference_workspace_root"):
        validate(paired)
    optimize.pop("reference_workspace_root")
    with pytest.raises(ValueError, match="DSH reference source requires Optimize reference_workspace_root"):
        validate(paired)


def test_source_component_keeps_live_dsh_preparation_and_requires_compatible_optimize(source_component_config):
    config = source_component_config
    validate(config)
    config["trace_reference"]["source"] = {}
    validate(config)
    train = config["evaluation"]["benchmark"]["config"]["instances"]["train"]
    assert child_config(config)["evaluation"]["benchmark"]["config"]["instances"]["test"] == train
    config["orchestrator"]["operators"]["optimize"]["config"]["require_trace_evidence"] = True
    with pytest.raises(ValueError, match="TraceComparisonDiagnose requires Optimize require_trace_evidence"):
        validate(config)


@pytest.mark.parametrize("limit", [False, 0, 1.5, None])
def test_reference_freeze_event_limit_requires_positive_integer(limit):
    path = PROJECT / "examples/swebench/jiuwenswarm-dsh-ahe-formal.yaml"
    paired = yaml.safe_load(path.read_bytes())
    paired["trace_reference"]["max_frozen_events"] = limit
    with pytest.raises(ValueError, match="trace_reference.max_frozen_events"):
        validate(paired)


def test_scored_dsh_release_must_match_the_source_reference(monkeypatch, tmp_path):
    expected = release_identity()
    patch = dict(path="agent-outputs/fixture.patch", sha256=sha256(b"").hexdigest())
    (tmp_path / patch["path"]).parent.mkdir()
    (tmp_path / patch["path"]).write_bytes(b"")
    item = dict(
        task_id="task",
        repetition=0,
        status="graded",
        score_source="graded",
        calls=[
            dict(
                stage="execute",
                result=dict(status="completed", output={}, artifacts=[patch], result_artifacts={"git_patch": patch}),
            )
        ],
    )
    report = dict(
        split="test",
        complete=True,
        conditions=dict(tasks=[["task", "content"]]),
        items=[item],
        evaluation_id="frozen-test",
        snapshot_id="seed",
    )
    monkeypatch.setattr(
        swebench_reference, "_read_evaluation", lambda *_, **__: (tmp_path, SimpleNamespace(run_id="dsh"), report)
    )
    evidence = dict(trace="trace", grade="grade", patch_sha256=sha256(b"").hexdigest(), resolved=0, events=[])
    monkeypatch.setattr(swebench_reference, "scored_trace", lambda *_, **__: dict(evidence))
    identity = dict(type="runtime_identity", agent_id="dsh", release=expected, artifact=None)
    original = dict(trace=[identity], model_patch="")
    monkeypatch.setattr(
        swebench_reference, "_read_verified", lambda _, artifact: original if artifact == "trace" else dict(resolved=0)
    )

    assert swebench_reference.read_reference(tmp_path, ["task"], expected_release=expected)["items"]
    identity["release"] = dict(expected, commit="a" * 40)
    with pytest.raises(ValueError, match="runtime differs from the reference source for task"):
        swebench_reference.read_reference(tmp_path, ["task"], expected_release=expected)
    assert swebench_reference.read_reference(tmp_path, ["task"])["items"]


@pytest.mark.parametrize("source_reference", [False, True])
def test_source_component_archive_binds_only_dsh(source_component_config, monkeypatch, tmp_path, source_reference):
    config = source_component_config
    config["trace_reference"] = {"archive_env": "CORSI_COMPONENT_ARCHIVE", "max_frozen_events": 12}
    if source_reference:
        config["trace_reference"]["source"] = {}
    validate(config)
    with pytest.raises(ValueError, match="archive environment reference"):
        config["trace_reference"]["reuse_initial_train"] = True
        validate(config)
    del config["trace_reference"]["reuse_initial_train"]
    monkeypatch.setenv("CORSI_COMPONENT_ARCHIVE", str(tmp_path))
    tasks = config["evaluation"]["benchmark"]["config"]["instances"]["train"]
    reference = dict(run_id="source-dsh", evaluation_id="frozen-test", snapshot_id="reference", items=[])

    def fetch(run, selected_tasks, **options):
        expected = dict(allow_subset=True, max_frozen_events=12)
        if source_reference:
            expected["expected_release"] = release_identity()
        assert (run, selected_tasks, options) == (tmp_path / "dsh-reference", tasks, expected)
        return reference

    monkeypatch.setattr(preparation, "read_reference", fetch)
    from corsi.application.experiment import load_experiment

    output = tmp_path / "output"
    frozen = preparation.prepare_reference(
        output, config, dataset_cache=None, offline=True, cancelled=lambda: False, load_experiment=load_experiment
    )
    assert frozen == reference
    assert not output.exists()
    plan = dict(profile=deepcopy(config), recipe=deepcopy(config), base_dir=output)
    monkeypatch.setattr("corsi.kernel.recipe.normalize_recipe", lambda recipe, **_kwargs: recipe)
    source = dict(path="reference.gz", sha256="dsh-source-digest", commit="release") if source_reference else None
    preparation.bind_reference(plan, frozen, cancelled=lambda: False, source=source)
    for definition in (plan["profile"], plan["recipe"]):
        flow = definition["orchestrator"]
        assert "archived_initial_train" not in flow.get("config", {})
        assert flow["operators"]["diagnose"]["config"]["reference"] == reference
        assert flow["operators"]["optimize"]["config"].get("reference_source") == source
