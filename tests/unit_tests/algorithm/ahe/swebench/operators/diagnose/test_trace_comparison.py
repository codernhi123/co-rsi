# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
from copy import deepcopy
from hashlib import sha256

import pytest
import yaml

from corsi.adapters.benchmark.swebench.lite import validate_selection
from corsi.adapters.benchmark.swebench.reference import child_config, validate
from corsi.adapters.benchmark.swebench.trace import scored_trace
from corsi.algorithm.ahe.swebench.operators.diagnose.trace_comparison import (
    TraceComparisonDiagnose,
    trace_excerpt,
)
from corsi.application.experiment import load_experiment
from corsi.contracts.trace_evidence import tool_actions
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.substrate.configuration import ConfigurationError
from corsi.substrate.execution.supervisor import decode, encode
from tests.support.paths import PROJECT
from tests.unit_tests.orchestration.common.operators.component_workspace import config as component_config
from tests.unit_tests.orchestration.common.operators.component_workspace import workspace
from tests.unit_tests.orchestration.common.operators.resource_responses import Model, context

PATCH_EVIDENCE = dict(patch_excerpt_chars=1000, patch_preview_chars=240, trace_preview_chars=256)
PAIRED_EVIDENCE = dict(PATCH_EVIDENCE, patch_preview_chars=120)


def _patch_execution(patch, *, extra_artifacts=(), **output):
    ref = dict(path="agent-outputs/result.patch", sha256=sha256(patch.encode()).hexdigest())
    return dict(
        status="completed",
        artifacts=[*extra_artifacts, ref],
        result_artifacts=dict(git_patch=ref),
        output=dict(output, model_patch=patch),
    )


def test_native_tool_calls_keep_arguments_and_trace_positions():
    jiuwen = dict(
        type="upstream_record",
        record=dict(
            event_type="chat.tool_call",
            payload=dict(
                tool_call=dict(
                    tool_call_id="read",
                    name="read_file",
                    arguments='{"file_path":"module.py"}',
                )
            ),
        ),
    )
    dsh = dict(
        type="runtime_event",
        record=dict(
            type="tool/call",
            data=dict(callId="bash", name="bash", arguments='{"command":"cat module.py"}'),
        ),
    )
    assert tool_actions([{}, jiuwen], "jiuwenswarm") == [
        dict(trace_index=1, phase="call", call_id="read", tool="read_file", action="inspect", file_path="module.py"),
    ]
    assert tool_actions([dsh], "dsh")[0]["command"] == "cat module.py"


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("Error: File has not been fully read yet. You have read 400 of 550 lines.", "full_file_read_required"),
        (
            "file system operation execution error, execution: write_file, "
            "reason: Cannot operate on a closed database.",
            "file_lock_closed",
        ),
        ("Unknown write error for a private path", None),
    ],
)
def test_native_write_errors_keep_only_verified_failure_reasons(message, reason):
    call = dict(
        type="upstream_record",
        record=dict(
            event_type="chat.tool_call",
            payload=dict(
                tool_call=dict(tool_call_id="write", name="write_file"),
            ),
        ),
    )
    result = dict(
        type="upstream_record",
        record=dict(
            event_type="chat.tool_result",
            payload=dict(
                tool_call_id="write",
                success=False,
                rendered_result=message,
            ),
        ),
    )
    actions = tool_actions([call, result], "jiuwenswarm")
    assert actions[1]["ok"] is False
    assert actions[1].get("failure_reason") == reason
    assert actions[1].get("result_text") == (message if reason else None)


def test_scored_zero_is_kept_and_facility_failure_is_excluded():
    trace = dict(path="agent-outputs/trace.json", sha256="trace")
    grade = dict(path="grading-evidence/call/swebench-grades/grade.json", sha256="grade")
    item = dict(
        task_id="task",
        repetition=0,
        snapshot_id="root",
        status="graded",
        score_source="graded",
        scores=dict(resolved=0),
        calls=[
            dict(
                stage="execute",
                result=_patch_execution(
                    "",
                    extra_artifacts=[trace],
                    task_id="task",
                    repetition=0,
                    snapshot_id="root",
                    content_id="input",
                    trace=[dict(type="workspace_stop", reason="turn_limit")],
                ),
            ),
            dict(stage="grade", result=dict(artifacts=[grade])),
        ],
    )
    scored = scored_trace(item, backend="jiuwenswarm", content_id="input", private_grade=True)
    assert (scored["resolved"], scored["trace"], scored["grade"]) == (0, trace, grade)
    assert scored["patch_empty"] is True
    assert scored["termination"] == "turn_limit"
    public = operator_feedback(dict(split="train", items=[item]))["items"][0]
    assert scored_trace(public, backend="jiuwenswarm", content_id="input")["resolved"] == 0
    assert scored_trace(public, backend="dsh", content_id="input", private_grade=True) is None
    item.update(status="error", score_source="failure")
    assert scored_trace(item, backend="jiuwenswarm", content_id="input") is None


def test_public_comparison_and_control_share_the_frozen_dataset():
    root = PROJECT / "examples/swebench"
    control = load_experiment(root / "jiuwenswarm-component.yaml")["config"]
    paired = load_experiment(root / "jiuwenswarm-trace-comparison.yaml")["config"]
    reference = child_config(paired)
    assert paired["evaluation"]["benchmark"]["config"]["counts"] == {"train": 24, "val": 12, "test": 24}
    roles = paired["evaluation"]["benchmark"]["config"]["instances"]
    assert reference["evaluation"]["benchmark"]["config"]["instances"] == {
        "train": [],
        "val": [],
        "test": roles["train"],
    }
    for config in (control, paired):
        config.pop("name")
        config.pop("trace_reference", None)
        config["orchestrator"]["operators"].pop("diagnose")
    assert paired == control


def test_lite_selection_refuses_cross_role_leakage():
    selection = dict(train=["task"], val=["task"], test=["another"])
    with pytest.raises(ValueError, match="distinct tasks"):
        validate_selection(selection, dict(train=1, val=1, test=1))


def test_formal_trace_budget_keeps_action_names_offsets_and_edit_outcomes():
    events = [
        dict(
            trace_index=n,
            phase="call",
            tool="read_file",
            action="inspect",
            file_path="src/" + "long_module_name_" * 16 + ".py",
        )
        for n in range(70)
    ]
    call_id = "call_" + "w" * 36
    events.extend(
        [
            dict(
                trace_index=80,
                phase="call",
                tool="write_file",
                action="edit",
                call_id=call_id,
                file_path="/tmp/corsi-harness-task-example/workspace/src/module.py",
            ),
            dict(
                trace_index=82,
                phase="result",
                tool="write_file",
                action="edit",
                ok=False,
                call_id=call_id,
                failure_reason="full_file_read_required",
            ),
            dict(trace_index=85, phase="result", tool="write_file", action="edit", ok=True),
        ]
    )
    budget = 60000 // (24 * 3)
    compact = trace_excerpt(events, budget)
    assert len(compact) <= budget
    excerpt = json.loads(compact)
    assert excerpt["calls"] == {"inspect": 70, "edit": 1}
    assert excerpt["omitted_events"] + len(excerpt["events"]) == len(events)
    assert {80, 82, 85} <= {event["trace_index"] for event in excerpt["events"]}
    assert {event["action"] for event in excerpt["events"]} == {"inspect", "edit"}
    editor_excerpt = json.loads(trace_excerpt(excerpt["events"], 256))
    rejected = next(event for event in editor_excerpt["events"] if event["trace_index"] == 82)
    assert rejected["ok"] is False and rejected["failure_reason"] == "full_file_read_required"
    assert rejected["call_trace_index"] == 80
    assert {event["trace_index"] for event in editor_excerpt["events"]} == {80, 82}
    original = {event["trace_index"]: event for event in events}
    for event in excerpt["events"]:
        assert event == {key: original[event["trace_index"]][key] for key in event}


@pytest.mark.parametrize(
    ("lines_read", "file_lines", "next_offset", "write_result"),
    [(1697, 1696, 0, 183), (200, 830, 200, 91)],
)
def test_cropped_native_trace_keeps_write_rejection_and_recovery(lines_read, file_lines, next_offset, write_result):
    def call(call_id, name, **arguments):
        return dict(
            type="upstream_record",
            record=dict(
                event_type="chat.tool_call",
                payload=dict(
                    tool_call=dict(tool_call_id=call_id, name=name, arguments=dict(file_path="module.py", **arguments)),
                ),
            ),
        )

    def result(call_id, success, rendered_result):
        return dict(
            type="upstream_record",
            record=dict(
                event_type="chat.tool_result",
                payload=dict(
                    tool_call_id=call_id,
                    success=success,
                    rendered_result=rendered_result,
                ),
            ),
        )

    refusal = (
        f"Error: File has not been fully read yet. You have read {lines_read} of {file_lines} lines. "
        f"Continue with read_file offset={next_offset} before writing.until the whole file is covered, then write. "
        "A full-file overwrite cannot use partial reads — it would lose the unread content."
    )
    trace = [call(str(i), "read_file", offset=i) for i in range(70)] + [{}] * (write_result - 76)
    trace.extend(
        [
            call("denied", "write_file"),
            result("denied", False, refusal),
            call("more", "read_file", offset=next_offset, limit=5),
            result("more", True, "     1\tfirst line"),
            call("accepted", "write_file"),
            {},
            result("accepted", True, "Updated module.py"),
            call("eof", "read_file", offset=2140),
            result(
                "eof", True, "Error: The file exists but no content was returned at offset 2140. Use a smaller offset."
            ),
        ]
    )
    actions = tool_actions(trace, "jiuwenswarm")
    budget = 60000 // (24 * 3)
    excerpt = json.loads(trace_excerpt(actions, budget))
    events = {event["trace_index"]: event for event in excerpt["events"]}
    denied, accepted = events[write_result - 5], events[write_result]
    assert denied["call_trace_index"] == write_result - 6
    assert (denied["lines_read"], denied["file_lines"], denied["next_offset"], denied["result_text"]) == (
        lines_read,
        file_lines,
        next_offset,
        refusal,
    )
    assert accepted["call_trace_index"] == write_result - 2 and accepted["ok"] is True
    eof = actions[-1]
    assert eof["content_returned"] is False and eof["lines_returned"] == 0 and eof["offset"] == 2140
    assert "no content was returned" in eof["result_text"]
    recovered = next(event for event in actions if event["trace_index"] == write_result - 3)
    assert recovered["content_returned"] is True and recovered["lines_returned"] == 1


@pytest.mark.parametrize(
    ("invalid", "correction", "reason"),
    [
        (None, None, None),
        ("six_fields", "valid", "Invalid finding fields"),
        ("broken_json_fence", "valid", "Invalid structured diagnosis"),
        ("broken_json_fence", "still_invalid", "Invalid structured diagnosis"),
        ("request_97", "still_invalid", "invalid observed fields"),
        ("wrong_exit", "still_invalid", "invalid observed fields"),
        ("write_request_89", "still_invalid", "invalid observed fields"),
        ("wrong_repetition", "deadline_expired", "event was not delivered"),
        ("missing_offset", "valid", "event was not delivered"),
        ("missing_task", "valid", "is absent from its task_ids"),
        ("unknown_task", "valid", "Invalid task_ids references"),
    ],
)
def test_trace_diagnosis_checks_event_phase_and_value_before_component_optimize(
    tmp_path, monkeypatch, invalid, correction, reason
):
    from dataclasses import fields

    from corsi.contracts.models import DiagnosticFinding
    from corsi.orchestration.operator.optimize.component_rca import ComponentOptimize

    store, root, scope = workspace(tmp_path)
    pair = dict(
        task_id="task",
        repetition=0,
        dsh=dict(
            events=json.dumps(
                [
                    dict(trace_index=97, phase="call", tool="bash"),
                    dict(trace_index=98, phase="result", tool="bash", shell_exit_code=127),
                    dict(trace_index=103, phase="result", tool="bash", shell_exit_code=1),
                ]
            )
        ),
        jiuwenswarm=dict(
            events=json.dumps(
                [
                    dict(trace_index=89, phase="call", tool="write_file"),
                    dict(trace_index=91, phase="result", tool="write_file", ok=True),
                ]
            )
        ),
    )
    refs = [
        dict(
            task_id="task", repetition=0, side="dsh", trace_index=98, phase="result", observed=dict(shell_exit_code=127)
        ),
        dict(
            task_id="task", repetition=0, side="dsh", trace_index=103, phase="result", observed=dict(shell_exit_code=1)
        ),
        dict(task_id="task", repetition=0, side="jiuwenswarm", trace_index=91, phase="result", observed=dict(ok=True)),
    ]
    payload = dict(
        summary="Compare tool replies",
        findings=[
            dict(
                observation="The command and write replies differ",
                hypothesis="Reuse the working checkout procedure",
                task_ids=["task"],
                paths=["runtime/agent.py"],
                components=["code"],
                insufficient_evidence="",
                trace_references=refs,
            )
        ],
    )
    rejected = deepcopy(payload)
    finding = rejected["findings"][0]
    invalid_refs = finding["trace_references"]
    if invalid == "request_97":
        invalid_refs[0].update(trace_index=97, phase="call")
    if invalid == "wrong_exit":
        invalid_refs[1]["observed"]["shell_exit_code"] = 127
    if invalid == "write_request_89":
        invalid_refs[2].update(trace_index=89, phase="call")
    if invalid == "wrong_repetition":
        invalid_refs[0]["repetition"] = 1
    if invalid == "missing_offset":
        invalid_refs[0]["trace_index"] = 102
    if invalid == "missing_task":
        finding["task_ids"] = []
    if invalid == "unknown_task":
        finding["task_ids"] = ["other"]
    if invalid == "six_fields":
        del finding["trace_references"]
    rejected_reply = "```json\n{\n```" if invalid == "broken_json_fence" else json.dumps(rejected)
    replies = [rejected_reply]
    if correction == "deadline_expired":
        monkeypatch.setenv("CORSI_EXECUTION_DEADLINE", "0")
    elif correction is not None:
        replies.append(json.dumps(payload) if correction == "valid" else rejected_reply)
    diagnosis_calls = len(replies)
    model, recorded = Model([*replies, '{"operations": []}']), {}
    operator = TraceComparisonDiagnose(
        **component_config(),
        reference=dict(
            run_id="dsh",
            evaluation_id="test",
            snapshot_id="dsh-root",
            items=[dict(task_id="task", repetition=0, evidence=dict(snapshot_id="dsh-root"))],
        ),
    )
    monkeypatch.setattr(operator, "paired_evidence", lambda *_: [pair])
    view = store.view(root, scope)
    if correction in ("still_invalid", "deadline_expired"):
        with pytest.raises(InvalidOperatorOutput, match=reason):
            operator.diagnose(view, {}, context(model, recorded))
    else:
        diagnosis = decode(encode(operator.diagnose(view, {}, context(model, recorded))))
        assert type(diagnosis.findings[0]) is DiagnosticFinding
        expected = [{"finding": 1, "trace_references": refs}]
        plan = json.loads(diagnosis.plan)
        assert (plan["format"],) == operator.provided_plan_formats
        assert plan["evidence_by_finding"] == expected
        with store.edit(root, scope) as candidate:
            ComponentOptimize(**component_config()).optimize(candidate, diagnosis, context(model, recorded))
        sent = json.loads(recorded["mutation-input"]["messages"][-1]["content"])
        assert json.loads(sent["plan"])["evidence_by_finding"] == expected

    assert len(model.requests) == diagnosis_calls + int(correction in (None, "valid"))
    if invalid is not None:
        assert reason in recorded["diagnosis-error"]["reason"]
    if diagnosis_calls == 2:
        first, replacement = (request["messages"] for request in model.requests[:2])
        assert replacement[1] == first[1]
        assert reason in replacement[0]["content"]
        assert "## Correct the diagnosis" in replacement[0]["content"]
        assert recorded["diagnosis-effective-input-correction"] == dict(messages=replacement)
        assert recorded["diagnosis-correction-response"]["content"] == replies[1]
        assert ("diagnosis-correction-error" in recorded) == (correction == "still_invalid")
    else:
        assert "diagnosis-correction-response" not in recorded

    messages = model.requests[0]["messages"]
    (effective,) = [
        value
        for key, value in recorded.items()
        if key.startswith("diagnosis-effective-input-") and key != "diagnosis-effective-input-correction"
    ]
    assert effective == dict(messages=messages)
    assert "system_prompt_suffix" not in model.requests[0]
    assert "effective_input_artifact" not in model.requests[0]
    system = messages[0]["content"]
    fields_expected = [field.name for field in fields(DiagnosticFinding)] + ["trace_references"]
    assert f"objects with exactly {', '.join(fields_expected[:-1])} and\n{fields_expected[-1]}." in system
    assert "all six keys" not in system and "The trace_references list must be nonempty." in system
    assert system.count("## Exact final diagnosis contract") == 1
    assert system.index("## Native diagnosis reference contract") < system.index("## Exact final diagnosis contract")
    example, _ = json.JSONDecoder().raw_decode(system.split("## Exact final diagnosis contract\nReturn ", 1)[1])
    assert list(example["findings"][0]) == fields_expected
    assert example["findings"][0]["trace_references"]


@pytest.mark.parametrize(
    ("failure_kind", "policy", "variant", "skips_failure"),
    [
        ("model_call_budget", "score_on_model_call_budget", "valid", True),
        ("model_call_budget", "score_on_model_call_budget", "no_valid_pair", True),
        ("model_call_budget", None, "valid", False),
        ("transient", "score_on_model_call_budget", "valid", False),
        ("model_call_budget", "score_on_model_call_budget", "fatal", False),
        ("execution_timeout", "score_on_execution_timeout", "valid", True),
        ("execution_timeout", "score_on_execution_timeout", "no_valid_pair", True),
        ("execution_timeout", "score_on_model_call_budget", "valid", False),
        ("execution_timeout", "score_on_execution_timeout", "fatal", False),
        ("execution_timeout", "score_on_execution_timeout", "wrong_receipt", False),
        ("execution_timeout", "score_on_execution_timeout", "reference_conflict", False),
    ],
)
def test_trace_diagnosis_uses_only_scored_pairs_after_an_opted_in_execution_failure(
    tmp_path, failure_kind, policy, variant, skips_failure
):
    store, root, scope = workspace(tmp_path)
    view = store.view(root, scope)

    def scored(task, snapshot_id):
        return dict(
            task_id=task,
            repetition=0,
            snapshot_id=snapshot_id,
            status="graded",
            score_source="graded",
            scores=dict(resolved=0),
            calls=[
                dict(
                    stage="execute",
                    result=_patch_execution(
                        "",
                        extra_artifacts=[dict(path="agent-outputs/trace.json", sha256="trace")],
                        task_id=task,
                        repetition=0,
                        snapshot_id=snapshot_id,
                        content_id=task,
                        trace=[],
                    ),
                ),
                dict(stage="grade", result=dict(artifacts=[])),
            ],
        )

    valid_pair = variant != "no_valid_pair"
    tasks = ["scored", "failed"] if valid_pair else ["failed"]
    reference_items = [
        dict(
            task_id=task,
            content_id=task,
            repetition=0,
            evidence=scored_trace(scored(task, "dsh-root"), backend="dsh", content_id=task),
        )
        for task in tasks
    ]
    if variant == "reference_conflict":
        reference_items[-1]["content_id"] = "other"
    timeout = failure_kind == "execution_timeout"
    retries = 3 if timeout else 0
    receipt_kind = "transient" if variant == "wrong_receipt" else failure_kind
    terminal_call = dict(
        stage="execute",
        fatal=variant == "fatal",
        cancelled=False,
        retryable=timeout,
        failure_facts=dict(task_failure_kind=receipt_kind),
    )
    failed = dict(
        task_id="failed",
        repetition=0,
        status="error",
        score_source="failure",
        failed_stage="execute",
        failure_kind=failure_kind,
        retries=retries,
        calls=[dict(terminal_call, ordinal=ordinal) for ordinal in range(retries + 1)],
    )
    conditions = dict(tasks=[(task, task) for task in tasks])
    if policy is not None:
        conditions[policy] = True
    rollout = dict(
        split="train",
        snapshot_id=view.snapshot_id,
        run_id="jiuwen",
        evaluation_id="attempt-0:train",
        conditions=conditions,
        recovery=dict(max_retries=3),
        items=[scored("scored", view.snapshot_id), failed] if valid_pair else [failed],
    )
    operator = TraceComparisonDiagnose(
        **component_config(),
        reference=dict(run_id="dsh", evaluation_id="test", snapshot_id="dsh-root", items=reference_items),
    )
    model, recorded = Model(['{"summary": "No findings yet", "findings": []}']), {}
    if skips_failure and valid_pair:
        result = operator.diagnose(view, rollout, context(model, recorded))
        assert result.findings == ()
        (request,) = model.requests
        data = json.loads(request["messages"][1]["content"])
        assert [pair["task_id"] for pair in data["rollout"]["items"]] == ["scored"]
        assert "origin" not in data["rollout"]["items"][0]["dsh"]
        assert '"task_ids": ["scored"]' in request["messages"][0]["content"]
    else:
        with pytest.raises(ValueError, match="Train batch lacks complete scored trace pairs"):
            operator.diagnose(view, rollout, context(model, recorded))
        assert not model.requests
    record = recorded["trajectory-pairs"]
    entries = [dict(task_id="failed", repetition=0, reason=failure_kind)] if skips_failure else []
    assert record["skipped_model_call_budget"] == (entries if failure_kind == "model_call_budget" else [])
    assert record.get("skipped_execution_timeout", []) == (entries if timeout else [])
    if skips_failure:
        assert record["missing"] == []
    else:
        assert record["missing"] == [dict(task_id="failed", repetition=0, reason="missing_scored_pair")]


def test_duplicate_historical_trace_fails_identity_validation_before_reading_content():
    dsh = dict(task_id="task", content_id="input", repetition=0, evidence=dict(snapshot_id="dsh-root"))
    jiuwen = dict(dsh, evidence=dict(snapshot_id="jiuwen-root"))
    reference = dict(
        run_id="dsh-run",
        evaluation_id="frozen-test",
        snapshot_id="dsh-root",
        items=[dsh],
        historical_parent=dict(
            run_id="jiuwen-run",
            evaluation_id="attempt-0:train",
            snapshot_id="jiuwen-root",
            items=[jiuwen, dict(task_id="task", repetition=0)],
        ),
    )
    with pytest.raises(ValueError, match="Historical JiuwenSwarm Train identity differs"):
        TraceComparisonDiagnose(
            policy=dict(strategy="component_rca", editable=["prompt"], readonly=[]),
            declarations=dict(prompt=["prompts/system.md"]),
            reference=reference,
        )


def test_source_requires_paired_ahe_and_retains_archive_mode():
    root = PROJECT / "examples/swebench"
    legacy = load_experiment(root / "jiuwenswarm-trace-comparison.yaml")["config"]
    legacy["target"]["backend"] = "jiuwenswarm-source"
    with pytest.raises(ValueError, match="SwebenchAHEDebugger"):
        validate(legacy)
    config = yaml.safe_load((root / "jiuwenswarm-dsh-ahe-formal.yaml").read_bytes())
    validate(config)
    assert (
        child_config(config)["evaluation"]["benchmark"]["config"]["instances"]["test"]
        == (config["evaluation"]["benchmark"]["config"]["instances"]["train"])
    )
    config["trace_reference"] = {"archive_env": "CORSI_SWEBENCH_PAIRED_ARCHIVE"}
    validate(config)
    config["target"]["backend"] = "jiuwenswarm"
    with pytest.raises(ValueError, match="requires the JiuwenSwarm source Target"):
        validate(config)


def test_ahe_debugger_exposes_paired_traces_and_previous_attribution(monkeypatch):
    from types import SimpleNamespace

    from corsi.algorithm.ahe.operators.diagnose import ahe_debugger
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchAHEDebugger

    pair = dict(
        task_id="task",
        repetition=0,
        jiuwenswarm=dict(resolved=0, patch_empty=True, patch_sha256="a" * 64, events="[]"),
        dsh=dict(resolved=1, patch_empty=False, patch_sha256="b" * 64, events="[]"),
    )
    debugger = SwebenchAHEDebugger.__new__(SwebenchAHEDebugger)
    debugger.evidence_options = PAIRED_EVIDENCE
    debugger.source_hints = dict(dsh_bash=None, read_coverage=[])
    debugger.comparison = SimpleNamespace(
        paired_evidence=lambda *_, **__: [pair],
        policy={"editable_components": ["prompt"], "readonly_components": []},
        declarations={"prompt": ["prompts/system.md"]},
    )
    monkeypatch.setattr(ahe_debugger, "task_scores", lambda *_: {"task": 0})
    requests, stored = {}, {}
    monkeypatch.setattr(
        ahe_debugger,
        "invoke",
        lambda ctx, key, prompt, payload: requests.setdefault(key, (prompt, payload))[0],
    )
    ctx = SimpleNamespace(
        config=dict(
            primary_metric="resolved",
            ahe=json.dumps(
                dict(
                    max_evidence_chars=60000,
                    use_debugger=True,
                    debugger_max_tasks=1,
                )
            ),
        ),
        record=stored.__setitem__,
    )
    report = debugger.diagnose(
        SimpleNamespace(snapshot_id="root", files={}),
        {"items": []},
        ctx,
        train_inputs={},
        declined_edits=[],
        previous_attribution=dict(changes=["prior"]),
        previous_manifest=dict(edits=["source.py"]),
        rollback_sources={"source.py": "old"},
    )
    assert "agent.code.normal" in requests["ahe-task-0"][0]
    assert "git_patch" in requests["ahe-task-0"][0]
    assert "scored_answers" not in requests["ahe-task-0"][0]
    debugger_input = json.loads(requests["ahe-task-0"][1]["evidence"])
    assert debugger_input["trace_pairs"][0]["dsh"]["resolved"] == 1
    assert debugger_input["trace_pairs"][0]["jiuwenswarm"]["resolved"] == 0
    assert debugger_input["execution_constraints"]["target_tools"] == [
        "bash",
        "read_file",
        "edit_file",
        "grep",
        "glob",
        "write_file",
        "list_files",
    ]
    assert debugger_input["execution_constraints"]["editable_components"] == {"prompt": ["prompts/system.md"]}
    assert stored["ahe-evidence"]["previous_change_evaluation"]["changes"] == ["prior"]
    assert "source.py" in report.summary and "prior" in report.summary


@pytest.mark.parametrize("paired", [False, True])
def test_formal_ahe_editor_keeps_direct_scores_patches_and_action_offsets(monkeypatch, paired):
    from types import SimpleNamespace

    from corsi.algorithm.ahe.operators.diagnose import ahe_debugger
    from corsi.algorithm.ahe.operators.optimize import ahe_liteagent_mutator as mutator
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import (
        SwebenchAHEDebugger,
        SwebenchPatchDebugger,
    )

    command = "perl -0pi -e 's/old_value/new_value/g' " + "project_implementation/" * 7 + "backend.py"
    frozen_omissions = 7

    def trace_side(index, score, *, dsh=False, historical=False):
        read_count = 1 if historical else 30
        events = [
            dict(
                trace_index=index + n,
                phase="call",
                tool="read_file",
                action="inspect",
                path="src/" + "long_module_name_" * 16 + ".py",
            )
            for n in range(1, read_count + 1)
        ]
        if dsh:
            events.extend(
                [
                    dict(
                        trace_index=index + 31,
                        phase="call",
                        tool="bash",
                        action="edit",
                        call_id="edit",
                        command=command,
                    ),
                    dict(
                        trace_index=index + 32,
                        phase="result",
                        tool="bash",
                        action="edit",
                        call_id="edit",
                        ok=True,
                        tool_ok=True,
                        shell_exit_code=0,
                    ),
                ]
            )
        else:
            write = dict(trace_index=index, phase="result", tool="write_file", action="edit", ok=bool(score))
            if not score:
                write["failure_reason"] = "full_file_read_required"
            events.append(write)
        if historical:
            events.insert(0, dict(omitted_events=frozen_omissions))
        return dict(
            resolved=score,
            patch_empty=not score,
            patch_sha256="a" * 64,
            termination="completed" if score else "turn_limit",
            events=trace_excerpt(events, 800),
        )

    ids = [f"repo__project-{index}" for index in range(24)]
    pairs = [
        dict(
            task_id=task,
            repetition=0,
            jiuwenswarm=trace_side(100 * index, index % 2),
            dsh=trace_side(100 * index + 50, 1, dsh=True),
            historical_jiuwenswarm=trace_side(100 * index + 90, 0, historical=True),
        )
        for index, task in enumerate(ids)
    ]
    trace = [
        {"raw_event": "trace " * 15000},
        dict(
            type="upstream_record",
            record=dict(
                event_type="chat.tool_call",
                payload=dict(
                    tool_call=dict(tool_call_id="write", name="write_file", arguments='{"path":"src/fix.py"}'),
                ),
            ),
        ),
    ]
    model_patch = "+patch\n" * 1000
    items = [
        dict(
            task_id=task,
            repetition=0,
            status="graded",
            score_source="graded",
            scores={"resolved": index % 2},
            calls=[
                dict(
                    stage="execute",
                    result=_patch_execution(model_patch, trace=trace),
                )
            ],
        )
        for index, task in enumerate(ids)
    ]
    if paired:
        debugger = SwebenchAHEDebugger.__new__(SwebenchAHEDebugger)
        debugger.evidence_options = PAIRED_EVIDENCE
        debugger.source_hints = dict(dsh_bash=None, read_coverage=[])
        debugger.comparison = SimpleNamespace(
            paired_evidence=lambda *_, **__: pairs,
            policy={"editable_components": [], "readonly_components": []},
            declarations={},
        )
    else:
        debugger = SwebenchPatchDebugger(PATCH_EVIDENCE)
    stored, prompts = {}, []
    limit = 60000
    ctx = SimpleNamespace(
        config=dict(
            primary_metric="resolved",
            ahe=json.dumps(
                dict(
                    max_evidence_chars=limit,
                    use_debugger=True,
                    debugger_max_tasks=8,
                )
            ),
            scope=json.dumps(dict(editable_globs=["src/**"])),
        ),
        inputs=dict(
            train_inputs={},
            declined_edits=[],
            previous_attribution={"changes": "Prior " * 12000},
            previous_manifest={},
            rollback_sources={},
        ),
        record=stored.__setitem__,
        llm=object(),
    )
    monkeypatch.setattr(ahe_debugger, "invoke", lambda *_: "Debugger report " * 500)
    report = debugger.diagnose(SimpleNamespace(snapshot_id="a" * 64), {"items": items}, ctx)

    def edit(candidate, context, prompt, rounds, *, limits, manifest_parser):
        assert limits["read_default_lines"] <= limits["read_max_lines"]
        assert callable(manifest_parser)
        prompts.append(prompt)
        return "", {}

    monkeypatch.setattr(mutator, "edit_workspace", edit)
    editor = mutator.AHELiteAgentMutator(
        objective="Improve repository repair",
        optimization_object={"kind": "harness"},
        workspace_rounds=14,
        workspace_diagnosis_chars=limit,
    )
    editor.optimize(None, report, ctx)
    delivered = prompts[0].split("DIAGNOSIS:\n", 1)[1].split("\n\n## Delivery", 1)[0]
    assert len(delivered) <= limit
    summary = json.loads(delivered)["summary"]
    assert set(summary["rollouts"]) == set(ids)
    assert summary["agent_debugger_overview"].startswith("Debugger report ")
    assert len(summary["agent_debugger_reports"]) == 8
    for index, task in enumerate(ids):
        row = summary["rollouts"][task]
        assert row["score"] == index % 2
        patch = row["scored_patches"][0]
        assert "patch_sha256" in patch and patch["patch_excerpt_incomplete"] is True
        assert patch["patch_excerpt"] and model_patch.startswith(patch["patch_excerpt"])
        archived = stored["ahe-evidence"]["rollouts"][task]
        assert archived["items"] == [items[index]]
        if paired:
            assert "scored_actions" not in row
            pair = row["trace_pairs"][0]
            for side, offset in (("jiuwenswarm", 0), ("dsh", 50), ("historical_jiuwenswarm", 90)):
                assert pair[side]["resolved"] == pairs[index][side]["resolved"]
                assert pair[side]["patch_empty"] == pairs[index][side]["patch_empty"]
                assert pair[side]["termination"] == pairs[index][side]["termination"]
                if side != "dsh":
                    write = next(
                        event for event in pair[side]["events"] if event["trace_index"] == index * 100 + offset
                    )
                    if not pairs[index][side]["resolved"]:
                        assert write["failure_reason"] == "full_file_read_required"
            history = pair["historical_jiuwenswarm"]
            assert history["omitted_events"] + len(history["events"]) == frozen_omissions + 2
            dsh = pair["dsh"]
            assert dsh["omitted_events"] + len(dsh["events"]) == 32
            edit = [event for event in dsh["events"] if event["action"] == "edit"]
            if task in stored["ahe-evidence"]["agent_debugger_reports"]:
                assert [event["trace_index"] for event in edit] == [index * 100 + 81, index * 100 + 82]
                observed_command = edit[0].get("command") or edit[0]["command_prefix"]
                assert command.startswith(observed_command)
                assert edit[1]["tool_ok"] is True and edit[1]["shell_exit_code"] == 0
            else:
                assert all(event.get("command") != command for event in edit)
            assert archived["trace_pairs"] == [pairs[index]]
        else:
            events = row["scored_actions"][0]["events"]
            assert events[0]["trace_index"] == 1 and events[0]["action"] == "edit"


def test_swebench_ahe_control_uses_the_scored_checkout_patch(monkeypatch):
    from types import SimpleNamespace

    from corsi.algorithm.ahe.operators.diagnose import ahe_debugger
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchPatchDebugger

    patch = "diff --git a/file.py b/file.py\n" + "+test\n" * 200
    calls = [
        dict(
            stage="execute",
            result=_patch_execution(candidate, answer="Separate conversational reply"),
        )
        for candidate in ("Prior execution", patch)
    ]
    items = [
        dict(task_id="task", repetition=0, status="graded", score_source="graded", scores=dict(resolved=1), calls=calls)
    ]
    requests = {}

    def invoke(ctx, key, prompt, payload):
        requests[key] = prompt, json.loads(payload["evidence"])
        return "Review repository edit"

    monkeypatch.setattr(ahe_debugger, "invoke", invoke)
    ctx = SimpleNamespace(
        config=dict(
            primary_metric="resolved",
            ahe=json.dumps(
                dict(
                    max_evidence_chars=60000,
                    use_debugger=True,
                    debugger_max_tasks=1,
                )
            ),
        ),
        inputs=dict(train_inputs={}, declined_edits=[]),
        record=lambda *_: None,
    )
    patch_limit = 720
    debugger = SwebenchPatchDebugger(dict(PATCH_EVIDENCE, patch_excerpt_chars=patch_limit))
    report = debugger.diagnose(SimpleNamespace(snapshot_id="root"), {"items": items}, ctx)
    prompt, task_evidence = requests["ahe-task-0"]
    assert "as git_patch" in prompt and "scored_answers" not in prompt
    assert task_evidence["scored_patches"] == [
        dict(
            repetition=0,
            patch_empty=False,
            patch_sha256=sha256(patch.encode()).hexdigest(),
            patch_excerpt=patch[:patch_limit],
            patch_excerpt_incomplete=True,
            resolved=1,
        )
    ]
    assert (
        json.loads(report.summary)["patch_path_examples"]["task"]["scored_patches"] == (task_evidence["scored_patches"])
    )


def test_ahe_debugger_prioritizes_reference_wins_and_keeps_a_success():
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchAHEDebugger

    def row(jiuwen, dsh):
        return dict(
            score=jiuwen,
            trace_pairs=[
                dict(jiuwenswarm=dict(resolved=jiuwen), dsh=dict(resolved=dsh)),
            ],
        )

    rows = {"both-lost": row(0, 0), "dsh-win": row(0, 1), "jiuwen-win": row(1, 0)}
    debugger = SwebenchAHEDebugger.__new__(SwebenchAHEDebugger)
    assert debugger.debugger_tasks(rows, 1) == ["dsh-win"]
    assert debugger.debugger_tasks(rows, 2) == ["dsh-win", "jiuwen-win"]


@pytest.mark.parametrize(("historical", "expected"), [(False, 100), (True, 66)])
def test_ahe_trace_budget_uses_diagnose_policy_and_actual_sides(monkeypatch, historical, expected):
    from types import SimpleNamespace

    from corsi.algorithm.ahe.swebench.operators.diagnose import trace_comparison
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchAHEDebugger

    pair_id = ("task", 0)
    reference = dict(snapshot_id="reference", evaluation_id="reference-train", run_id="dsh")
    comparison = TraceComparisonDiagnose.__new__(TraceComparisonDiagnose)
    comparison.reference = reference
    comparison.items = {pair_id: dict(content_id="input", evidence=dict(reference, events=[]))}
    comparison.historical = {pair_id: dict(reference, events=[])} if historical else {}
    comparison.policy = dict(max_evidence_chars=200)
    debugger = SwebenchAHEDebugger.__new__(SwebenchAHEDebugger)
    debugger.comparison = comparison
    monkeypatch.setattr(trace_comparison, "scored_trace", lambda *_, **__: dict(resolved=0, events=[]))
    budgets = []

    def project(evidence, budget):
        budgets.append(budget)
        return evidence

    monkeypatch.setattr(trace_comparison, "_prompt_trace", project)
    rollout = dict(
        split="train",
        snapshot_id="root",
        run_id="run",
        evaluation_id="train",
        items=[dict(task_id="task", repetition=0)],
        conditions={"tasks": [["task", "input"]]},
    )
    parent = SimpleNamespace(snapshot_id="root")
    ctx = SimpleNamespace(config=dict(ahe=json.dumps(dict(max_evidence_chars=3000))), record=lambda *_: None)
    assert debugger.task_evidence(parent, rollout, ctx)["task"][0]["dsh"]["snapshot_id"] == "reference"
    assert budgets == [expected] * (3 if historical else 2)
    budgets.clear()
    ctx.config["ahe"] = json.dumps(dict(max_evidence_chars=120))
    debugger.task_evidence(parent, rollout, ctx)
    assert budgets == ([20] * 3 if historical else [30] * 2)


def test_ahe_hints_and_editor_actions_use_known_facts_and_visible_sources():
    from types import SimpleNamespace

    from corsi.algorithm.ahe.operators.optimize.workspace_protocol import WORKSPACE_ACTIONS
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchAHEDebugger

    skill, prompt = "custom/skill.md", "fixture/prompt.py"
    configured_sources = dict(
        dsh_bash=dict(workspace_root="findings/reference", paths=["shell/dispatch.ts"]),
        read_coverage=[dict(path=skill), dict(path=prompt, symbol="build_prompt")],
    )
    settings = SwebenchAHEDebugger.normalize_config(
        dict(evidence=PAIRED_EVIDENCE, source_hints=configured_sources, **component_config()), base_dir=PROJECT
    )
    debugger = SwebenchAHEDebugger.__new__(SwebenchAHEDebugger)
    debugger.source_hints = settings["source_hints"]
    debugger.comparison = SimpleNamespace(
        policy={"editable_components": ["skill", "prompt"], "readonly_components": ["core"]},
        declarations={"skill": [skill], "prompt": [prompt], "core": [prompt]},
    )
    dsh = dict(call_counts={"bash": 0}, events='[{"phase":"call","tool":"read_file","path":"bash_notes.txt"}]')
    pair = dict(repetition=0, dsh=dsh, jiuwenswarm=dict(behavior=dict(full_read_write_rejections=1)))
    row = dict(trace_pairs=[pair])
    constraints = debugger.execution_constraints(SimpleNamespace(files={prompt: b"read only"}))
    assert constraints["editor_available_separately"] == list(WORKSPACE_ACTIONS)
    assert debugger.source_hypotheses(row, constraints) == []
    constraints = debugger.execution_constraints(SimpleNamespace(files={skill: b"instructions"}))
    (hint,) = debugger.source_hypotheses(row, constraints)
    assert hint["status"] == "verify_scope" and hint["source_entries"] == [skill]
    dsh["events"] = '[{"phase":"call","tool":"bash"}]'
    (hint,) = debugger.source_hypotheses(row, {"dsh_bash_source_candidates": constraints["dsh_bash_source_candidates"]})
    assert hint["status"] == "verify_reference_if_available"
    assert hint["source_entries"] == ["findings/reference/shell/dispatch.ts"]
    dsh["call_counts_exact"] = True
    assert len(debugger.source_hypotheses(row, constraints)) == 1


def test_ahe_source_hints_reject_python_keywords():
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchAHEDebugger

    hints = dict(read_coverage=[dict(path="source.py", symbol="class")])
    config = dict(evidence=PAIRED_EVIDENCE, source_hints=hints, **component_config())
    with pytest.raises(ConfigurationError, match=r"source_hints\.read_coverage\.symbol"):
        SwebenchAHEDebugger.normalize_config(config, base_dir=PROJECT)


def test_ahe_trace_preview_never_raises_the_caller_budget_and_counts_omissions():
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchAHEDebugger

    debugger = SwebenchAHEDebugger.__new__(SwebenchAHEDebugger)
    debugger.evidence_options = PAIRED_EVIDENCE
    trace = [dict(trace_index=2, phase="result", tool="write_file", failure_reason="full_file_read_required")]
    side = dict(resolved=0, patch_empty=True, patch_sha256="sha", behavior=dict(full_read_write_rejections=1))
    side["events"] = json.dumps(dict(events=trace, omitted_events=5))
    row = dict(trace_pairs=[dict(repetition=0, jiuwenswarm=side)])
    limited = debugger.editor_execution_evidence(row, trace_chars=32)["trace_pairs"][0]["jiuwenswarm"]
    assert limited["events"] == [] and limited["omitted_events"] == 6
    assert limited["behavior"]["full_read_write_rejections"] == 1
    summary = debugger.editor_summary({"rollouts": {}}, 80, parent_snapshot_id="a" * 64)
    assert json.loads(summary) == {}


@pytest.mark.parametrize(("offset", "expects_full"), [(-1, False), (0, True)])
def test_ahe_trace_preview_respects_budget_boundary(offset, expects_full):
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchAHEDebugger

    debugger = SwebenchAHEDebugger.__new__(SwebenchAHEDebugger)
    debugger.evidence_options = PAIRED_EVIDENCE
    trace = [dict(trace_index=2, phase="result", tool="write_file", failure_reason="full_file_read_required")]
    side = dict(resolved=0, patch_empty=True, patch_sha256="sha", behavior=dict(full_read_write_rejections=1))
    side["events"] = json.dumps(dict(events=trace, omitted_events=5))
    row = dict(trace_pairs=[dict(repetition=0, jiuwenswarm=side)])
    encoded_size = len(json.dumps(trace, ensure_ascii=False))
    budget = encoded_size + offset
    preview = debugger.editor_execution_evidence(row, trace_chars=budget)["trace_pairs"][0]["jiuwenswarm"]
    assert len(json.dumps(preview["events"], ensure_ascii=False)) <= budget
    assert preview["omitted_events"] + len(preview["events"]) == 6
    assert (preview["events"] == trace) is expects_full


def test_ahe_trace_preview_keeps_omissions_when_diagnose_cannot_include_an_event():
    from corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe import SwebenchAHEDebugger
    from corsi.algorithm.ahe.swebench.operators.diagnose.trace_comparison import _prompt_trace

    event = dict(trace_index=2, phase="call", tool="read_file")
    trace = dict(
        resolved=0,
        patch_empty=True,
        patch_sha256="sha",
        events=[dict(omitted_events=5), event],
        call_counts={"read_file": 1},
        call_counts_exact=False,
        event_count=None,
    )
    side = _prompt_trace(trace, 2)
    assert json.loads(side["events"]) == []
    assert side["omitted_events"] == 6

    debugger = SwebenchAHEDebugger.__new__(SwebenchAHEDebugger)
    row = dict(trace_pairs=[dict(repetition=0, jiuwenswarm=side)])
    preview = debugger.editor_execution_evidence(row, trace_chars=256)["trace_pairs"][0]["jiuwenswarm"]
    assert preview["events"] == [] and preview["omitted_events"] == 6


@pytest.mark.parametrize("scale", ["smoke", "formal"])
def test_ahe_control_and_paired_arms_share_evaluation_and_candidate_scope(scale):
    directory = PROJECT / "examples/swebench"
    paired = yaml.safe_load((directory / f"jiuwenswarm-dsh-ahe-{scale}.yaml").read_bytes())
    control = yaml.safe_load((directory / f"jiuwenswarm-ahe-control-{scale}.yaml").read_bytes())
    validate(paired)
    validate(control)
    assert "audit_initial_version" not in control
    if scale == "formal":
        assert paired.pop("audit_initial_version") is False
    assert "trace_reference" not in control
    assert paired.pop("trace_reference")["source"] == {"checkout_env": "CORSI_DSH_REFERENCE_CHECKOUT"}
    worker = paired.pop("worker")
    assert worker["backend"] == "jiuwenswarm"
    assert worker["execution"] == "acp"
    assert worker["operations"] == ["ask"]
    control.pop("worker")
    paired_editor = paired["orchestrator"]["operators"].pop("optimize")
    assert paired_editor["name"] == "AHEJiuwenSwarmMutator"
    control_editor = control["orchestrator"]["operators"].pop("optimize")
    assert control_editor["name"] == "AHELiteAgentMutator"
    assert paired_editor["workspace"] == control_editor["workspace"]
    assert paired_editor["config"]["workspace_rounds"] == control_editor["config"]["workspace_rounds"]
    paired_sources = paired["orchestrator"]["operators"]["diagnose"]["config"]["source_hints"]
    assert paired_sources["dsh_bash"]["workspace_root"] == paired_editor["config"]["reference_workspace_root"]
    guard = paired["orchestrator"]["operators"]["filter"]["config"]["prompt_source"]
    assert {"path": guard["path"], "symbol": guard["symbols"][0]} in paired_sources["read_coverage"]
    paired.pop("name")
    control.pop("name")
    assert paired["orchestrator"]["operators"].pop("diagnose")["name"] == "SwebenchAHEDebugger"
    assert control["orchestrator"]["operators"].pop("diagnose")["name"] == "SwebenchPatchDebugger"
    assert paired["orchestrator"]["operators"]["rollout"]["config"]["num_epochs"] == paired["loop"]["max_attempts"]
    assert control["orchestrator"]["operators"]["rollout"]["config"]["num_epochs"] == control["loop"]["max_attempts"]
    assert paired == control


def test_jiuwen_code_edit_is_a_successful_write():
    from corsi.algorithm.ahe.swebench.trace import trace_observations

    call = dict(tool=dict(name="edit_file", call_id="a", arguments={"path": "module.py"}))
    result = dict(tool_call_id="a", success=True)
    trace = [
        dict(type="upstream_record", record=dict(event_type="chat.tool_call", payload=call)),
        dict(type="upstream_record", record=dict(event_type="chat.tool_result", payload=result)),
    ]
    events = tool_actions(trace, "jiuwenswarm")
    assert events[0]["action"] == "edit"
    assert events[1]["call_trace_index"] == 0
    assert trace_observations(trace, "jiuwenswarm")["behavior"]["first_successful_write"]["trace_index"] == 1
