# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Built-in AHE editing preserves scope, manifest, atomicity and model budgets."""

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from corsi.adapters.workers.client import AgentClient
from corsi.contracts.models import DiagnosisReport
from library.algorithms.ahe.operators.optimize.ahe_liteagent_mutator import AHELiteAgentMutator
from tests.support.liteagent_http import provider

DEEPLY_NESTED_JSON = '{"nested":' + "[" * 10000 + "0" + "]" * 10000 + "}"


@pytest.mark.parametrize(
    "case",
    ["valid", "readonly", "deep_manifest_changed"],
)
def test_delivery_is_validated_before_any_candidate_write(case, tmp_path):
    files = {"tools/a.py": b"SOURCE_BODY_ONLY_IN_WORKSPACE", "prompts/system.md": b"fixed"}
    after = dict(files, **{"tools/a.py": b"new"})
    if case == "readonly":
        after["prompts/system.md"] = b"changed"
    editable = sorted(p for p in files if p.startswith("tools/"))
    changed = [p for p in after if files.get(p) != after[p]]
    manifest = dict(
        failure_evidence=["train-0"],
        root_cause="Train issue",
        targeted_fix="general correction",
        changes=[dict(path=p, fix_tasks=["train-0"], risk_tasks=[]) for p in changed],
    )
    requests, writes, records = [], [], {}
    output = json.dumps(manifest)
    if case == "deep_manifest_changed":
        output = DEEPLY_NESTED_JSON

    async def invoke(**kwargs):
        requests.append(kwargs)
        return dict(
            output=output,
            files=after,
            error=None,
            agent_usage=dict(complete=True),
        )

    def write(path, content):
        writes.append(path)
        files[path] = content

    candidate = SimpleNamespace(
        list_paths=lambda: tuple(files),
        read_bytes=lambda p: files[p],
        access=lambda p: "editable" if p in editable else "readonly",
        write_bytes=write,
    )
    ctx = SimpleNamespace(
        model=SimpleNamespace(invoke=invoke),
        record=lambda k, v: records.update({k: v}),
        history=("GATE_PRIVATE_SENTINEL",),
        config=dict(scope=json.dumps(dict(editable_globs=editable))),
    )
    op = AHELiteAgentMutator(objective="Improve from Train", optimization_object=dict(kind="harness"))
    if case == "readonly":
        with pytest.raises((ValueError, RuntimeError)):
            op.optimize(candidate, DiagnosisReport("root", "Train evidence"), ctx)
    else:
        op.optimize(candidate, DiagnosisReport("root", "Train evidence"), ctx)
    assert writes == (["tools/a.py"] if case == "valid" else [])
    instruction = requests[0]["instruction"]
    (tmp_path / "native-ahe-instruction.txt").write_text(instruction)
    assert "## Delivery" in instruction and "<MANIFEST>" in instruction
    assert "Train evidence" in instruction
    assert "WORKSPACE:" not in instruction
    assert "GATE_PRIVATE_SENTINEL" not in instruction
    assert editable[0] in instruction
    assert "SOURCE_BODY_ONLY_IN_WORKSPACE" not in instruction
    assert requests[0]["files"]["tools/a.py"] == b"SOURCE_BODY_ONLY_IN_WORKSPACE"
    assert requests[0]["editable"] == editable
    if case == "deep_manifest_changed":
        assert records["ahe-declined"] == {"problem": "nesting is too deep"}


@pytest.mark.parametrize("limit", [16000, 60000])
def test_workspace_receives_bounded_structured_diagnosis(monkeypatch, limit):
    from library.algorithms.ahe.operators.optimize import workspace_editor
    from library.algorithms.ahe.operators.optimize.workspace_protocol import MAX_WORKSPACE_ACTIONS, WORKSPACE_ACTIONS

    requests = []

    def invoke(ctx, key, **request):
        requests.append(request)
        return '{"manifest":{}}', {}

    monkeypatch.setattr(workspace_editor, "invoke_worker", invoke)
    ctx = SimpleNamespace(
        model=object(),
        record=lambda *_: None,
        config=dict(scope=json.dumps(dict(editable_globs=["src/**"]))),
    )
    candidate = SimpleNamespace(list_paths=lambda: [])
    summary = dict(
        patch_path_examples={"train-0": "details " * 2000},
        agent_debugger_reports={"train-0": "KEPT_TASK_REPORT"},
        rollouts={"train-0": "KEPT_TRACE"},
    )
    AHELiteAgentMutator(
        objective="Improve repository repair",
        optimization_object={"kind": "harness"},
        workspace_rounds=1,
        workspace_diagnosis_chars=limit,
    ).optimize(candidate, DiagnosisReport("root", json.dumps(summary)), ctx)

    prompt = requests[0]["instruction"]
    examples = prompt.split("Actions:\n", 1)[1].split("\nUse the manifest schema", 1)[0]
    operations = tuple(json.loads(line.removeprefix("- "))["op"] for line in examples.splitlines())
    assert operations == WORKSPACE_ACTIONS == ("list", "search", "read", "patch", "diff", "create", "delete")
    assert f"At most {MAX_WORKSPACE_ACTIONS} actions per turn." in prompt
    assert "put this object inside the manifest field" in prompt
    with pytest.raises(ValueError, match="Unknown workspace action"):
        workspace_editor.WorkspaceEditor(candidate).act(dict(op="write"))
    diagnosis_text = prompt.split("DIAGNOSIS:\n", 1)[1].split("\n\n## Delivery", 1)[0]
    assert len(diagnosis_text) <= limit
    delivered = json.loads(diagnosis_text)["summary"]
    assert delivered["agent_debugger_reports"]["train-0"] == "KEPT_TASK_REPORT"
    assert delivered["rollouts"]["train-0"] == "KEPT_TRACE"
    if limit == 60000:
        assert delivered == summary


@pytest.mark.parametrize("case", ["nested_json", "invalid_manifest"])
def test_workspace_records_why_no_edit_was_delivered(monkeypatch, case):
    from corsi.substrate.storage._archive_storage import encode_json
    from library.algorithms.ahe.operators.optimize import workspace_editor

    path = "src/agent.py"
    body = b"VALUE = 1\n"
    explanation = "No supported edit. "
    manifest = dict(
        failure_evidence=["train-0"],
        root_cause="Uncertain repair strategy",
        targeted_fix="  No supported edit.\t\n" + "x" * 260,
        changes=[],
    )
    patch = dict(op="patch", path=path, old="VALUE = 1", new="VALUE = 2")
    declared = dict(manifest, changes=[dict(path=path)])
    replies, reason = {
        "explicit_decline": (
            [dict(manifest=manifest)],
            "The editor declared no changes. " + explanation + "x" * (240 - len(explanation)),
        ),
        "invalid_unicode": (
            [dict(manifest=dict(manifest, targeted_fix="Evidence\ud800 is inconclusive."))],
            "The editor declared no changes. Evidence? is inconclusive.",
        ),
        "exhausted": (
            [dict(actions=[patch]), "not a workspace reply"],
            "The workspace editor reached its 2-turn limit without an accepted final manifest.",
        ),
        "nested_json": (
            [dict(actions=[patch]), DEEPLY_NESTED_JSON],
            "The workspace editor reached its 2-turn limit without an accepted final manifest.",
        ),
        "empty_diff": (
            [dict(actions=[dict(patch, new=patch["old"])], manifest=declared)],
            "The manifest declared edits and the delivered diff was empty.",
        ),
        "invalid_manifest": (
            [dict(manifest=dict(manifest, targeted_fix=""))] * 2,
            "The editor delivered no changes and an invalid manifest (targeted_fix must be nonempty text).",
        ),
    }[case]
    pending = iter(replies)
    records, writes = {}, []

    def invoke_worker(ctx, key, **request):
        assert request["operation"] == "workspace_turn"
        reply = next(pending)
        return json.dumps(reply) if isinstance(reply, dict) else reply, {}

    monkeypatch.setattr(workspace_editor, "invoke_worker", invoke_worker)
    candidate = SimpleNamespace(
        list_paths=lambda: [path],
        read_bytes=lambda _: body,
        access=lambda _: "editable",
        write_bytes=lambda *args: writes.append(args),
        delete=writes.append,
    )
    ctx = SimpleNamespace(
        model=object(),
        record=records.__setitem__,
        config=dict(scope=json.dumps(dict(editable_globs=[path]))),
    )
    AHELiteAgentMutator(
        objective="Improve from Train",
        optimization_object=dict(kind="harness"),
        workspace_rounds=2,
    ).optimize(candidate, DiagnosisReport("root", "Train evidence"), ctx)

    assert list(pending) == []
    assert not writes
    assert records == {
        "ahe-declined": dict(problem="the harness was left unchanged", attempt_reason=reason),
        "optimize-no-change": dict(reason=reason),
    }
    assert json.loads(encode_json(records)) == records


@pytest.mark.skipif(os.name != "posix", reason="Uses the durable Linux usage ledger")
def test_workspace_editor_uses_bounded_history_and_metered_rounds(tmp_path):
    token_limit = 20
    from dataclasses import asdict

    from corsi.substrate.metering.external_agent_meter import BoundExternalAgent
    from corsi.substrate.metering.llm_meter import BudgetExhausted, CallContext

    source, fixed, new = "src/main.py", "src/locked.py", "src/helper.py"
    files = {source: b"VALUE = 1\r\nONLY_FIRST_EXCERPT\r\n" + b"x\r\n" * 60 + b"UNREAD_TAIL", fixed: b"LOCKED_CONTENT"}
    prompts = []
    replies = [
        dict(actions=[dict(op="search", query="VALUE"), dict(op="read", path=source, start=1, lines=200)]),
        dict(
            actions=[
                dict(op="patch", path=fixed, old="LOCKED_CONTENT", new="BAD"),
                dict(
                    op="patch",
                    path=source,
                    old="VALUE = 1\nONLY_FIRST_EXCERPT",
                    new="VALUE = 2\nONLY_FIRST_EXCERPT",
                ),
                dict(op="create", path=new, text="HELPER = True\n"),
            ]
        ),
        dict(
            manifest=dict(
                failure_evidence=["train-0"],
                root_cause="generic cause",
                targeted_fix="generic fix",
                changes=[dict(path=source), dict(path=new)],
            )
        ),
    ]

    class Model:
        async def invoke(self, **request):
            assert request["operation"] == "workspace_turn"
            prompts.append(request["instruction"])
            return dict(
                output=json.dumps(replies[len(prompts) - 1]),
                records=[],
                agent_usage=dict(
                    complete=True,
                    model="fixture",
                    call_count=1,
                    usage=dict(input_tokens=8, output_tokens=2, total_tokens=10),
                ),
            )

    model = BoundExternalAgent(
        tmp_path,
        dict(
            context=asdict(CallContext(run_id="run", purpose="worker_usage", stage="optimize")),
            meter=dict(token_limit=token_limit),
            facts=[],
            model=dict(provider="fixture", model_name="fixture"),
        ),
        Model(),
    )
    candidate = SimpleNamespace(
        list_paths=lambda: tuple(files),
        read_bytes=files.__getitem__,
        access=lambda p: "editable" if p in (source, new) else "readonly" if p == fixed else "hidden",
        write_bytes=lambda p, b: files.__setitem__(p, b),
    )
    records = {}
    ctx = SimpleNamespace(
        model=model,
        record=lambda k, v: records.update({k: v}),
        config=dict(scope=json.dumps(dict(editable_globs=[source, new], readonly_globs=[fixed]))),
    )
    op = AHELiteAgentMutator(
        objective="Improve general behavior", optimization_object=dict(kind="harness"), workspace_rounds=4
    )
    if token_limit:
        with pytest.raises(BudgetExhausted):
            op.optimize(candidate, DiagnosisReport("root", "Train evidence"), ctx)
        assert len(prompts) == 2 and b"VALUE = 1" in files[source] and new not in files
    else:
        op.optimize(candidate, DiagnosisReport("root", "Train evidence"), ctx)
        assert len(prompts) == 3
        assert files[source] == b"VALUE = 2\r\nONLY_FIRST_EXCERPT\r\n" + b"x\r\n" * 60 + b"UNREAD_TAIL"
        assert files[new] == b"HELPER = True\n"
        assert files[fixed] == b"LOCKED_CONTENT"
        assert "ONLY_FIRST_EXCERPT" not in prompts[2]
        assert "outside the editable workspace" in prompts[2]
    assert "ONLY_FIRST_EXCERPT" not in prompts[0]
    assert "ONLY_FIRST_EXCERPT" in prompts[1]
    assert "next_start" in prompts[1] and "41" in prompts[1]
    assert not any("UNREAD_TAIL" in prompt for prompt in prompts)


def test_workspace_turn_uses_trusted_gateway_and_redacts_reply(monkeypatch):
    def respond(response):
        response["choices"][0]["message"]["content"] = '{"note":"local-test-key"}'

    with provider(transform=respond) as (llm, calls):
        monkeypatch.setattr("corsi.adapters.workers.client.native_llm", lambda _: llm)
        result = asyncio.run(AgentClient().invoke(operation="workspace_turn", instruction="Inspect"))

    assert result["error"] is None
    assert result["agent_usage"]["complete"] is True
    assert result["agent_usage"]["call_count"] == 1
    assert len(calls) == 1
    assert json.loads(result["output"]) == {"note": "[REDACTED]"}


def test_workspace_patch_rejects_ambiguous_or_inexact_match():
    body, old = b"a\r\nb\r\na\r\nb\r\n", "a\nb"
    from library.algorithms.ahe.operators.optimize.workspace_editor import WorkspaceEditor

    path = "prompts/system.md"
    editor = WorkspaceEditor(
        SimpleNamespace(
            list_paths=lambda: [path],
            read_bytes=lambda _: body,
            access=lambda _: "editable",
        )
    )
    with pytest.raises(ValueError, match="must match exactly once"):
        editor.act(dict(op="patch", path=path, old=old, new="replacement"))
    assert editor.changes() == {}


def test_combined_workspace_reply_stages_actions_before_delivery(monkeypatch):
    source_old = "missing"
    from library.algorithms.ahe.operators.optimize import workspace_editor

    prompt, source = "prompts/system.md", "src/agent.py"
    files = {prompt: b"old\r\nprompt\r\n", source: b"before\n"}
    candidate = SimpleNamespace(
        list_paths=lambda: list(files),
        read_bytes=files.__getitem__,
        access=lambda _: "editable",
    )
    manifest = {"changes": [{"path": prompt}, {"path": source}]}
    reply = dict(
        actions=[
            dict(op="patch", path=prompt, old="old\nprompt", new="new\nprompt"),
            dict(op="patch", path=source, old=source_old, new="after"),
        ],
        manifest=manifest,
    )
    monkeypatch.setattr(workspace_editor, "invoke_worker", lambda *a, **kw: (json.dumps(reply), None))

    output, staged = workspace_editor.edit_workspace(candidate, None, "Edit", max_rounds=1)

    if source_old == "before":
        assert json.loads(output) == manifest
        assert staged == {prompt: b"new\r\nprompt\r\n", source: b"after\n"}
    else:
        assert (output, staged) == ("", {})
    assert files == {prompt: b"old\r\nprompt\r\n", source: b"before\n"}


@pytest.mark.skipif(os.name != "posix", reason="Uses the managed Linux native Worker")
def test_native_editor_retrieves_only_requested_workspace_source(monkeypatch):
    create = True
    pytest.importorskip("openai")
    source = "sources/jiuwenswarm/answer.py"
    unread = "sources/jiuwenswarm/prompt.py"
    created = "sources/jiuwenswarm/helper.py"
    removed = "sources/jiuwenswarm/obsolete.py"
    files = {source: b"REQUESTED_SOURCE_BODY", unread: b"UNREQUESTED_SOURCE_BODY", removed: b"obsolete"}
    requested_tools = iter(
        (
            ("list_files", {}),
            ("read_file", {"path": source}),
            ("write_file", {"path": source, "content": "updated"}),
            ("delete_file", {"path": removed}),
        )
        + ((("write_file", {"path": created, "content": "new"}),) if create else ())
    )

    def respond(response):
        action = next(requested_tools, None)
        if action is None:
            return
        name, arguments = action
        response["choices"][0].update(
            message=dict(
                role="assistant",
                content=None,
                tool_calls=[dict(id=name, type="function", function=dict(name=name, arguments=json.dumps(arguments)))],
            ),
            finish_reason="tool_calls",
        )

    with provider(transform=respond) as (llm, calls):
        monkeypatch.setattr("corsi.adapters.workers.client.native_llm", lambda _: llm)
        editable = [source, removed] + ([created] if create else [])
        client = AgentClient(edit_max_turns=8)
        receipt = asyncio.run(
            client.invoke(
                operation="edit",
                instruction="Inspect the workspace and edit the answer file.",
                files=files,
                editable=editable,
                scope=dict(editable_globs=editable, readonly_globs=[unread], no_access_globs=[]),
            )
        )
    assert receipt["error"] is None
    expected = {source: b"updated", unread: files[unread]}
    if create:
        expected[created] = b"new"
    assert receipt["files"] == expected
    assert len(calls) == 5 + create
    assert "REQUESTED_SOURCE_BODY" not in json.dumps(calls[:2])
    assert "REQUESTED_SOURCE_BODY" in json.dumps(calls[2:])
    assert "UNREQUESTED_SOURCE_BODY" not in json.dumps(calls)
