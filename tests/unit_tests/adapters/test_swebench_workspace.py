# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import asyncio
import base64
import hashlib
import json
import struct
import subprocess
import sys
import tarfile
from contextlib import nullcontext
from dataclasses import replace
from time import time
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.swebench import workspace_source
from corsi.adapters.shared import broker_task, task_workspace
from corsi.adapters.target.harness import dsh, jiuwenswarm
from corsi.adapters.target.harness.agent import (
    AgentTarget,
    classify_failure,
)
from corsi.harness.dsh.failures import dsh_version_probe_timed_out
from corsi.harness.harness_options import normalize_native
from corsi.harness.jiuwenswarm import (
    SWEBENCH_RESOURCE_PROFILE,
    materialize_benchmark,
    validate_container_resources,
)
from corsi.harness.jiuwenswarm.runner import load_agent_resources
from corsi.harness.jiuwenswarm.source import task as source_task
from corsi.kernel.evaluation.evaluator import AdapterError
from corsi.substrate.metering.external_usage import collect_usage
from corsi.substrate.sandbox import git_workspace
from corsi.substrate.sandbox.git_workspace import export_patch
from tests.support.paths import git_executable


@pytest.mark.parametrize("source_build,settled,error", [(False, True, None)])
def test_jiuwen_repository_runner_keeps_runtime_files_outside_patch(
    tmp_path,
    monkeypatch,
    source_build,
    settled,
    error,
):
    private = tmp_path / "private"
    candidate = tmp_path / "candidate"
    checkout = tmp_path / "checkout"
    for directory in (private, candidate, checkout):
        directory.mkdir()

    executable = git_executable()

    def git(*args):
        return subprocess.check_output([executable, *args], cwd=checkout, text=True).strip()

    git("init", "-q")
    tracked = checkout / "tracked.txt"
    tracked.write_text("original\n")
    git("add", "tracked.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    archive = tmp_path / "workspace.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        stream.add(checkout, arcname=".")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    descriptor = dict(base_commit=base, artifact=dict(key=digest, sha256=digest))
    patches = []

    class Adapter:
        def __init__(self, config, *, runs_root=None, **options):
            self.runtime = runs_root / "jw_de123456"

        def run_task(self, source, question, working, *, ctx):
            assert working.parent == private
            assert working != checkout
            assert self.runtime.parent == private / "runs"
            self.runtime.mkdir(parents=True)
            (self.runtime / "runtime.log").write_text("runtime output\n")
            assert export_patch(working, base, timeout=10) == b""
            (working / "tracked.txt").write_text("modified\n")
            (working / "new.txt").write_text("new\n")
            steps = [
                dict(
                    type="process_lifecycle",
                    lifecycle=dict(
                        process_exited=True,
                        scope_closed=settled,
                    ),
                )
            ]
            return "", steps, jiuwenswarm.native.UsageStats(), error

        def verify_artifact_tree(self):
            pass

    def write_patch(task, path, *, timeout):
        assert task == descriptor
        patches.append(export_patch(path, base, timeout=timeout))

    monkeypatch.setattr(git_workspace, "WORKSPACE_ARCHIVE", archive)
    monkeypatch.setattr(git_workspace, "write_patch_result", write_patch)
    monkeypatch.setattr(jiuwenswarm.native, "JiuwenSwarmAdapter", Adapter)
    monkeypatch.setattr(source_task, "source_runtime", lambda *args: (Adapter, {}))
    monkeypatch.setattr(jiuwenswarm.native, "load_agent_resources", lambda *args: ((), ()))
    monkeypatch.setattr(
        jiuwenswarm,
        "preflight",
        lambda task, *, source_build: (
            {},
            {"source_dir": tmp_path, "python_executable": "python"},
            task["deadline"],
        ),
    )
    request = dict(
        backend="jiuwenswarm-source" if source_build else "jiuwenswarm",
        source_artifact={},
        max_turns=1,
        deadline=time() + 15,
        timeout=15,
        execution={"workspace": {"kind": "git"}, "result": {"kind": "git_patch"}},
        execution_input={"workspace": descriptor},
    )
    result = task_workspace._execute(
        request,
        "Repair",
        candidate,
        tmp_path,
        private,
        task_workspace._prepare(request),
    )
    assert tracked.read_text() == "original\n"
    assert not (checkout / "new.txt").exists()
    if settled:
        assert result["error"] is None and len(patches) == 1
        assert [line for line in patches[0].splitlines() if line.startswith(b"diff --git")] == [
            b"diff --git a/new.txt b/new.txt",
            b"diff --git a/tracked.txt b/tracked.txt",
        ]
    else:
        assert result["error"] == error and not patches


def test_dsh_repository_entry_exports_after_native_turn(tmp_path, monkeypatch, capsys):
    from corsi.adapters.target.harness import dsh
    from corsi.substrate.sandbox import task_entry

    archive = dict(base_commit="a" * 40, artifact=dict(key="b" * 64, sha256="c" * 64))
    receipt = dict(output="patched", steps=[], usage={}, error=None)
    events = []
    request = dict(
        backend="dsh",
        execution={"workspace": {"kind": "git"}, "result": {"kind": "git_patch"}},
        execution_input={"workspace": archive},
        question="Repair formatting.",
        files={"AGENTS.md": base64.b64encode(b"fixture").decode()},
        deadline=time() + 10,
        timeout=10,
        config={},
        runtime_identity={"version": "fixture"},
    )
    monkeypatch.setattr(task_entry, "read_request", lambda _: request)

    def prepare(descriptor, checkout, *, timeout):
        assert descriptor == archive
        assert checkout.name == "repository" and checkout.parent != tmp_path
        events.append("checkout")
        checkout.mkdir()
        return checkout

    def native(question, source, working, private, *, settle, **kwargs):
        assert question == request["question"]
        assert (source / "AGENTS.md").read_text() == "fixture"
        assert working == private / "repository"
        assert 0 < kwargs["timeout"] <= request["timeout"]
        (working / "example.txt").write_text("changed")
        events.append("turn")
        settle()
        return receipt

    def export(descriptor, checkout, *, timeout):
        assert descriptor == archive
        assert (checkout / "example.txt").read_text() == "changed"
        events.append("patch")

    monkeypatch.setattr(git_workspace, "stage_workspace", prepare)
    monkeypatch.setattr(git_workspace, "write_patch_result", export)
    monkeypatch.setattr(dsh, "run_task", native)
    runner = task_entry.run_prepared_task
    monkeypatch.setattr(
        task_entry,
        "run_prepared_task",
        lambda execute, **options: runner(
            execute,
            task_root=tmp_path,
            temporary_root=tmp_path,
            **options,
        ),
    )

    task_workspace.main()
    assert events == ["checkout", "turn", "patch"]
    assert json.loads(capsys.readouterr().out) == receipt


def test_registered_harness_processes_git_workspace_as_text(tmp_path, monkeypatch):
    from corsi.harness import registry

    descriptor = dict(base_commit="a" * 40, artifact=dict(key="b" * 64, sha256="c" * 64))
    source = tmp_path / "candidate"
    source.mkdir()
    (source / "instructions.txt").write_text("Use the prepared checkout.")
    private = tmp_path / "private"
    private.mkdir()

    def stage(workspace, destination, *, timeout):
        assert workspace == descriptor
        assert destination == private / "repository"
        destination.mkdir()
        (destination / "input.txt").write_text("hello")
        return destination

    def run(options, question, resources, working, runtime):
        assert options["backend"] == "fixture-target"
        assert "execution_input" not in options
        assert question == "Read input.txt."
        assert runtime == private and working == private / "repository"
        assert resources == source and (resources / "instructions.txt").is_file()
        answer = (working / "input.txt").read_text().upper()
        (working / "input.txt").write_text(answer)
        return dict(output=answer, steps=[], usage={}, error=None, ready_for_result=True)

    monkeypatch.setattr(sys.modules[__name__], "run_workspace_fixture", run, raising=False)
    monkeypatch.setitem(
        registry.HARNESSES,
        "fixture-target",
        replace(
            registry.harness("dsh"),
            workspace_entry=f"{__name__}:run_workspace_fixture",
        ),
    )
    monkeypatch.setattr(git_workspace, "stage_workspace", stage)
    monkeypatch.setattr(
        git_workspace,
        "write_patch_result",
        lambda *args, **kwargs: pytest.fail("Unexpected patch export"),
    )
    request = dict(
        backend="fixture-target",
        timeout=10,
        deadline=time() + 10,
        execution={"workspace": {"kind": "git"}, "result": {"kind": "text"}},
        execution_input={"workspace": descriptor},
    )

    checked = task_workspace._prepare(request)
    result = task_workspace._execute(request, "Read input.txt.", source, tmp_path, private, checked)

    assert result == dict(output="HELLO", steps=[], usage={}, error=None)
    assert (private / "repository" / "input.txt").read_text() == "HELLO"


def test_patch_export_timeout_preserves_native_receipt(tmp_path, monkeypatch, capsys):
    from corsi.substrate.sandbox import task_entry

    request = dict(question="Repair", files={}, deadline=time() + 10, timeout=10)
    steps = [{"type": "dsh_workspace_settled", "finish_reason": "max-tokens"}]
    usage = {"llm_calls": 1, "prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}

    def run(*_):
        return dict(
            output="", steps=steps, usage=usage, error="Native output limit", ready_for_result=True, settled_error=True
        )

    def export(*_, **kwargs):
        raise subprocess.TimeoutExpired("git diff", kwargs["timeout"])

    monkeypatch.setattr(task_entry, "read_request", lambda _: request)
    monkeypatch.setattr(git_workspace, "stage_workspace", lambda *_args, **_kwargs: tmp_path)
    monkeypatch.setattr(git_workspace, "write_patch_result", export)
    task_entry.run_prepared_task(
        task_workspace._execute,
        preflight=lambda _: ({}, "git_patch", run),
        task_root=tmp_path,
        temporary_root=tmp_path,
        error_label="TaskWorkspaceSetupError",
    )
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["error"].startswith("GitPatchExportError: TimeoutExpired:")
    assert receipt["steps"] == steps and receipt["usage"] == usage
    assert set(receipt) == {"output", "steps", "usage", "error"}


def test_repository_workspace_is_rejected_before_worker_dispatch(tmp_path):
    adapter = SimpleNamespace(name="jiuwenswarm")
    with pytest.raises(ValueError, match="supported Harness Target"):
        asyncio.run(
            broker_task.run_task(
                adapter,
                tmp_path,
                "Repair",
                {"repository_workspace": {}},
                worker_operation="edit",
            )
        )


def test_repository_workspace_requires_a_broker_target(tmp_path):
    from corsi.adapters.target.harness.dispatch import dispatch_task

    adapter = SimpleNamespace(container_image=None)
    with pytest.raises(ValueError, match="requires a Broker Task image"):
        asyncio.run(
            dispatch_task(
                adapter,
                tmp_path,
                "Repair",
                tmp_path,
                {"repository_workspace": {}},
            )
        )


@pytest.mark.parametrize("timeouts", [1, 3])
def test_workspace_fetch_retries_timeouts(monkeypatch, tmp_path, timeouts):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    executable = git_executable()
    subprocess.run([executable, "-C", str(checkout), "init", "-q"], check=True)
    subprocess.run(
        [
            executable,
            "-C",
            str(checkout),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
        check=True,
    )
    commit = subprocess.check_output(
        [executable, "-C", str(checkout), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    run = subprocess.run
    fetches = []

    def fetch(command, **kwargs):
        if "fetch" in command:
            fetches.append(command)
            if len(fetches) <= timeouts:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return run(command, **kwargs)

    monkeypatch.setattr(workspace_source.subprocess, "run", fetch)
    monkeypatch.setattr(workspace_source, "sleep", lambda _: None)
    destination = tmp_path / "artifacts"
    if timeouts == 3:
        with pytest.raises(ValueError, match=f"{commit}: Git fetch timed out"):
            workspace_source.publish_workspace(checkout, commit, destination)
        assert not list(destination.iterdir())
    else:
        artifact = workspace_source.publish_workspace(checkout, commit, destination)
        assert (destination / f"{artifact['key']}.tar.gz").is_file()
    assert len(fetches) == min(timeouts + 1, 3)


def test_patch_applies_and_leaves_checkout_index_unchanged(tmp_path, monkeypatch):
    checkout = tmp_path / "original"
    checkout.mkdir()
    executable = git_executable()

    def git(*args):
        return subprocess.check_output([executable, *args], cwd=checkout)

    git("init", "-q")
    git("config", "core.autocrlf", "false")
    (checkout / "remove.txt").write_bytes(b"old\n")
    (checkout / "latin1.txt").write_bytes(b"caf\xe9\n")
    git("add", "remove.txt", "latin1.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD").decode().strip()
    archive = tmp_path / "repo.tar.gz"
    with tarfile.open(archive, "w:gz") as stream:
        stream.add(checkout, arcname=".")
    monkeypatch.setattr(git_workspace, "WORKSPACE_ARCHIVE", archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    task = {"artifact": {"key": digest, "sha256": digest}, "base_commit": base}
    second = git_workspace.stage_workspace(task, tmp_path / "second", timeout=10)
    checkout = git_workspace.stage_workspace(task, tmp_path / "first", timeout=10)
    assert export_patch(checkout, base, timeout=10) == b""

    (checkout / "remove.txt").unlink()
    (checkout / "new.bin").write_bytes(b"\x00new")
    (checkout / "latin1.txt").write_bytes(b"caf\xe9 cr\xe8me\n")
    assert (second / "remove.txt").read_bytes() == b"old\n"
    assert not (second / "new.bin").exists()
    status = git("status", "--porcelain")
    patch = export_patch(checkout, base, timeout=10)
    assert git("status", "--porcelain") == status

    (checkout / "new.bin").unlink()
    git("checkout", "--", "remove.txt", "latin1.txt")
    patch_path = tmp_path / "result.patch"
    patch_path.write_bytes(patch)
    git("apply", "--binary", str(patch_path))
    assert not (checkout / "remove.txt").exists()
    assert (checkout / "new.bin").read_bytes() == b"\x00new"
    assert (checkout / "latin1.txt").read_bytes() == b"caf\xe9 cr\xe8me\n"

    dirty_archive = tmp_path / "dirty.tar.gz"
    with tarfile.open(dirty_archive, "w:gz") as stream:
        stream.add(checkout, arcname=".")
    monkeypatch.setattr(git_workspace, "WORKSPACE_ARCHIVE", dirty_archive)
    dirty_digest = hashlib.sha256(dirty_archive.read_bytes()).hexdigest()
    dirty_task = dict(task, artifact={"key": dirty_digest, "sha256": dirty_digest})
    with pytest.raises(ValueError, match="contains changes relative to its base"):
        git_workspace.stage_workspace(dirty_task, tmp_path / "dirty", timeout=10)


def test_jiuwen_classifies_native_stops():
    native = '{"code":"TURN_LIMIT_EXCEEDED"}'
    assert jiuwenswarm._settled_stop(native) == "turn_limit"
    assert (
        jiuwenswarm._settled_stop(
            '{"code":"RUNTIME_ERROR","message":"Agent tool allowlist denied: bash"}',
        )
        == "tool_denied"
    )
    generation_stop = '{"code":"RUNTIME_ERROR","message":"APIError: Incomplete model response"}'
    assert jiuwenswarm._settled_stop(generation_stop) == "pending_gateway_stop"
    retry = (
        "BadRequestError: Error code: 400 - "
        "{'error': {'message': 'Model output limit reached', 'type': 'generation_limit'}}"
    )
    assert jiuwenswarm._settled_stop(json.dumps(dict(code="RUNTIME_ERROR", message=retry))) == "pending_gateway_stop"
    denied = "PermissionDeniedError: Error code: 403 - Trusted model policy rejected request"
    assert jiuwenswarm._settled_stop(json.dumps(dict(code="RUNTIME_ERROR", message=denied))) is None
    assert not jiuwenswarm._settled_stop('{"code":"RUNTIME_ERROR"}')


def test_swebench_candidate_keeps_the_selected_repair_skill(tmp_path):
    root = materialize_benchmark(tmp_path / "source", profile=SWEBENCH_RESOURCE_PROFILE)
    import yaml

    tools = jiuwenswarm.WORKSPACE_TOOLS
    assert tools == ("bash", "read_file", "edit_file", "grep", "glob", "write_file", "list_files")
    declaration = root / "agent.yaml"
    agent = yaml.safe_load(declaration.read_text())
    assert agent["mode"] == "agent.code.normal"
    agent["mode"] = "agent.work.normal"
    declaration.write_text(yaml.safe_dump(agent))
    validate_container_resources(root, allowed_tools=tools)
    assert (root / "skills/repository_repair/SKILL.md").is_file()
    jiuwenswarm._select_workspace_tools(root)
    assert yaml.safe_load(declaration.read_text())["mode"] == "agent.code.normal"
    assert load_agent_resources(root, tools) == (
        list(tools),
        ["repository_repair"],
    )


def test_swebench_prompt_and_skill_changes_reach_instructions_without_changing_tools(tmp_path):
    evidence = []
    tools = jiuwenswarm.WORKSPACE_TOOLS
    for name in ("first", "second"):
        root = materialize_benchmark(tmp_path / name, profile=SWEBENCH_RESOURCE_PROFILE)
        path = root / "skills/repository_repair/SKILL.md"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"\n{name} candidate skill marker.\n")
        prompt = root / "prompts/system.md"
        with prompt.open("a", encoding="utf-8") as stream:
            stream.write(f"\n{name} candidate prompt marker.\n")
        jiuwenswarm._select_workspace_tools(root)
        _, skills = load_agent_resources(root, tools)
        bound = jiuwenswarm._bind_skill_instructions(root, skills)
        instructions = prompt.read_bytes()
        assert f"{name} candidate prompt marker".encode() in instructions
        assert f"{name} candidate skill marker".encode() in instructions
        assert b"inside the checked-out repository" in instructions
        assert b"paths relative to the checkout root" in instructions
        assert b"Reserve calls to write and verify the patch" in instructions
        assert b"use consecutive `read_file` windows with `offset` and `limit`" in instructions
        assert b"re-read the changed region to verify the file contents" in instructions
        assert bound["instructions_sha256"] == hashlib.sha256(instructions).hexdigest()
        assert load_agent_resources(root, tools) == (list(tools), [])
        evidence.append(bound)
    assert evidence[0]["files"] != evidence[1]["files"]
    assert evidence[0]["instructions_sha256"] != evidence[1]["instructions_sha256"]


def test_repository_workspace_guards_reject_worker_and_missing_image(tmp_path):
    from corsi.adapters.target.harness.dispatch import dispatch_task

    with pytest.raises(ValueError, match="supported Harness Target"):
        asyncio.run(
            broker_task.run_task(
                SimpleNamespace(name="jiuwenswarm"),
                tmp_path,
                "Repair",
                {"repository_workspace": {}},
                worker_operation="edit",
            )
        )
    with pytest.raises(ValueError, match="requires a Broker Task image"):
        asyncio.run(
            dispatch_task(
                SimpleNamespace(container_image=None), tmp_path, "Repair", tmp_path, {"repository_workspace": {}}
            )
        )


def test_dsh_limit_requires_native_settlement_and_trusted_billing():
    steps = [{"type": "dsh_workspace_settled", "finish_reason": "error"}]
    ledger = dict(
        violations=["Trusted Messages call limit reached"],
        records=[dict(error=None, usage=dict(total_tokens=2))],
    )
    assert dsh.workspace_patch_stop(steps, ledger, 1) == "physical_call_limit"
    assert not dsh.workspace_patch_stop(steps, ledger, 2)
    assert not dsh.workspace_patch_stop([], ledger, 1)
    ledger["records"][0]["error"] = "upstream closed early"
    assert not dsh.workspace_patch_stop(steps, ledger, 1)
    ledger["violations"] = []
    ledger["records"][0].update(
        finish_reason="max_tokens",
        error="Messages generation stopped: max_tokens",
    )
    steps[0]["finish_reason"] = "max-tokens"
    assert dsh.workspace_patch_stop(steps, ledger, 1) == "output_limit"

    role_steps = [dict(type="dsh_workspace_settled", finish_reason="error")]
    role_ledger = dict(
        violations=[],
        records=[dict(error=None, usage=dict(total_tokens=2))],
        role_budget_rejections={"reader": {"reason": "model_role_call_budget", "count": 1}},
    )
    assert dsh.workspace_patch_stop(role_steps, role_ledger, 1) is None
    role_ledger.update(budget_exhausted=True, task_budget_rejections={"default": 1})
    assert dsh.workspace_patch_stop(role_steps, role_ledger, 1) == "physical_call_limit"
    assert dsh.workspace_patch_stop(role_steps, dict(role_ledger, violations=["policy violation"]), 1) is None


def test_jiuwen_output_limit_requires_native_settlement_and_trusted_billing():
    steps = [dict(type="jiuwen_workspace_settled", reason="pending_gateway_stop")]
    usage = dict(prompt_tokens=10, completion_tokens=32, total_tokens=42)
    last = dict(status_code=200, usage=usage, finish_reason="length", error="Model generation did not complete: length")
    audit = dict(violations=[], records=[dict(usage=usage, error=None), last])
    assert jiuwenswarm.workspace_patch_stop(steps, audit, 2) == "output_limit"
    assert not jiuwenswarm.workspace_patch_stop([], audit, 2)
    assert not jiuwenswarm.workspace_patch_stop(steps, dict(audit, violations=["policy violation"]), 2)
    last["usage"] = None
    assert not jiuwenswarm.workspace_patch_stop(steps, audit, 2)
    last.update(usage=usage, error="Model transport/protocol failure")
    assert not jiuwenswarm.workspace_patch_stop(steps, audit, 2)


def test_swebench_failure_classification_retryable_and_permanent():
    transport = [dict(type="model_usage", error_kind="transport", error_stage="request")]
    assert classify_failure("gateway error", transport, scoreable_workspace=True) == "transient"
    assert classify_failure("gateway error", transport) == "execution"

    record = dict(type="model_usage", status_code=200, error_kind="http_protocol", error_stage="response_stream")
    assert classify_failure("gateway error", [record], scoreable_workspace=True) == "transient"
    record["status_code"] = 403
    assert classify_failure("gateway error", [record], scoreable_workspace=True) == "configuration"

    tls_trace = [
        dict(type="model_usage", error_stage="request", error_kind="transport", network_error_type="tls_certificate")
    ]
    assert classify_failure("gateway error", tls_trace, scoreable_workspace=True) == "configuration"
    invalid_trace = [
        dict(type="model_usage", status_code=200, error_stage="response_json", error_kind="invalid_response")
    ]
    assert classify_failure("gateway error", invalid_trace, scoreable_workspace=True) == "execution"
    stream_trace = [dict(type="model_usage", error_stage="response_stream", error_kind="invalid_json", status_code=200)]
    assert classify_failure("gateway error", stream_trace, scoreable_workspace=True) == "transient"
    assert classify_failure("gateway error", stream_trace) == "execution"


def test_model_request_deadline_classification_uses_the_configured_policy():
    record = dict(type="model_usage", error_stage="response_headers", error_kind="timeout")
    assert classify_failure("gateway error", [record], model_request_timeout=5) == "model_request_timeout"
    record["request_policy"] = {"model_request_timeout": 3}
    assert classify_failure("gateway error", [record]) == "model_request_timeout"
    assert classify_failure("gateway error", [record], scoreable_workspace=True) == "transient"


@pytest.mark.parametrize("has_model_request", [True])
def test_swebench_timeout_retry_requires_empty_gateway_audit(has_model_request):
    trace = [
        dict(
            type="process_lifecycle",
            lifecycle=dict(
                returncode=124,
                process_exited=True,
                scope_closed=True,
            ),
        ),
        dict(type="task_container", removed=True),
        dict(type="trusted_model_gateway", violations=[], records=[{"status_code": 200}] if has_model_request else []),
    ]
    error = '{"code":"TIMEOUT","message":"Command timed out."}'
    assert jiuwenswarm.workspace_retry(error, trace, usage_complete=False) is (not has_model_request)


@pytest.mark.parametrize("missing", [None, "cleanup", "audit", "no_dispatch", "version_timeout"])
def test_dsh_version_probe_timeout_requires_settled_startup(missing):
    error = str(subprocess.TimeoutExpired(["/opt/runtime/deepseek-harness-sdk-runtime-linux-x64", "--version"], 15))
    trace = [
        dict(type="task_container", removed=missing != "cleanup"),
        dict(
            type="trusted_model_gateway",
            violations=[],
            records=[{"status_code": 200}] if missing == "no_dispatch" else [],
        ),
    ]
    if missing == "audit":
        trace.pop()
    if missing == "version_timeout":
        error = "DSH executable version differs from the frozen release"
    assert dsh_version_probe_timed_out(error, trace) is (missing is None)
    target = AgentTarget.__new__(AgentTarget)
    target.config = {"backend": "dsh"}
    assert (target._failure_kind(error, trace, workspace={}, usage_complete=False) == "transient") is (missing is None)


@pytest.mark.parametrize("kind", ["native", "broker"])
@pytest.mark.parametrize("role", ["Worker", "Target"])
def test_jiuwen_timeout_retry_preserves_unsettled_final_gateway_bill(kind, role):
    gateway_error = f"Model request unsettled after {role} exit"
    records = [
        dict(
            status_code=200,
            finish_reason="tool_calls",
            usage=dict(prompt_tokens=2, completion_tokens=1, total_tokens=3),
        ),
        dict(error=gateway_error, error_kind="unsettled", error_stage=f"{role.lower()}_exit"),
    ]
    container = dict(type="task_container", removed=True, timed_out=kind == "broker", exit_code=137)
    trace = [container, dict(type="trusted_model_gateway", violations=[], records=records)]
    if kind == "native":
        failure = '{"code":"TIMEOUT"}'
        verify = jiuwenswarm.retryable_jiuwen_native_timeout
        trace.append(
            dict(type="process_lifecycle", lifecycle=dict(returncode=124, process_exited=True, scope_closed=True))
        )
    else:
        failure = "Sandbox task failed or timed out"
        verify = jiuwenswarm.retryable_jiuwen_broker_timeout
    error = f"{failure}; TrustedModelGateway: {gateway_error}"
    usage = collect_usage(records)
    assert jiuwenswarm.workspace_retry(error, trace, usage_complete=False)
    assert verify(error, trace, usage)
    assert not verify(error, trace, replace(usage, llm_calls=1))
    container["removed"] = False
    assert not jiuwenswarm.workspace_retry(error, trace, usage_complete=False)


@pytest.mark.parametrize("duplicate_evidence", [None, "task_container", "trusted_model_gateway"])
def test_jiuwen_broker_timeout_checks_trusted_usage_when_target_usage_is_complete(duplicate_evidence):
    record = dict(status_code=200, finish_reason="tool_calls")
    trace = [
        dict(type="task_container", removed=True, timed_out=True, exit_code=137),
        dict(type="trusted_model_gateway", violations=[], records=[record]),
    ]
    error = "Sandbox task failed or timed out"
    assert not jiuwenswarm.workspace_retry(error, trace, usage_complete=True)
    record["usage"] = dict(prompt_tokens=2, completion_tokens=1, total_tokens=3)
    if duplicate_evidence is not None:
        trace.append(dict(type=duplicate_evidence))
    assert jiuwenswarm.workspace_retry(error, trace, usage_complete=True) is (duplicate_evidence is None)


@pytest.mark.parametrize(
    "case",
    [
        "settled",
        "native_pending",
        "broker_pending",
        "accounted_length",
        "later_transport_error",
        "unaccounted_length",
        "upstream_502",
        "upstream_429",
        "upstream_403",
        "unfinished",
        "earlier_pending",
        "native_scope_open",
        "cleanup_unknown",
        "identity_conflict",
        "usage_mismatch",
        "no_timeout",
    ],
)
def test_jiuwen_task_timeout_scoring_requires_bound_receipts(case):
    usage = dict(prompt_tokens=8, completion_tokens=2, total_tokens=10)
    first = dict(status_code=200, finish_reason="tool_calls", usage=usage)
    final = dict(first, finish_reason="stop")
    records = [first, final]
    container = dict(
        type="task_container", run_id="run", execution_id="call", timed_out=True, exit_code=137, removed=True
    )
    audit = dict(type="trusted_model_gateway", violations=[], records=records, max_calls=48)
    trace = [container, audit]
    error = "Sandbox task failed or timed out"
    if case in ("native_pending", "native_scope_open"):
        container.update(timed_out=False, exit_code=0)
        lifecycle = dict(returncode=124, process_exited=True, scope_closed=case == "native_pending")
        trace.append(dict(type="process_lifecycle", lifecycle=lifecycle))
        error = '{"code":"TIMEOUT","message":"Command timed out."}'
    if case in ("native_pending", "native_scope_open", "broker_pending", "earlier_pending"):
        gateway_error = "Model request unsettled after Worker exit"
        final.update(
            usage=None, error=gateway_error, finish_reason=None, error_kind="unsettled", error_stage="worker_exit"
        )
        error += f"; TrustedModelGateway: {gateway_error}"
        if case == "earlier_pending":
            records.insert(0, dict(final))
    if case in ("accounted_length", "unaccounted_length", "later_transport_error", "no_timeout"):
        gateway_error = "Model generation did not complete: length"
        final.update(finish_reason="length", error=gateway_error, usage=None if case == "unaccounted_length" else usage)
        error += f"; TrustedModelGateway: {gateway_error}"
        if case == "later_transport_error":
            error += "; Model HTTP 500"
    if case.startswith("upstream_"):
        code = int(case.removeprefix("upstream_"))
        final.update(status_code=code, usage=None, error=f"Model HTTP {code}", finish_reason=None)
        error += f"; TrustedModelGateway: Model HTTP {code}"
    if case == "unfinished":
        final.update(usage=None, finish_reason=None)
    if case == "no_timeout":
        container.update(timed_out=False, exit_code=0)
    if case == "cleanup_unknown":
        container["removed"] = False
    if case == "identity_conflict":
        container["execution_id"] = "old-call"
    billed = collect_usage(records)
    if case == "usage_mismatch":
        billed.llm_calls += 1

    assert jiuwenswarm.scoreable_jiuwen_execution_timeout(error, trace, billed, run_id="run", execution_id="call") is (
        case in ("settled", "native_pending", "broker_pending", "accounted_length")
    )


@pytest.mark.parametrize(
    "case",
    [
        "settled_stop",
        "settled_tool_calls",
        "accounted_length",
        "legacy_accounted_length",
        "not_timed_out",
        "other_exit",
        "unclean",
        "unclean_patch",
        "unsettled",
        "missing_finish",
        "missing_usage",
        "violation",
        "gateway_error",
        "not_swebench",
    ],
)
def test_workspace_failure_requires_clean_container_and_settled_audit(
    tmp_path,
    monkeypatch,
    case,
):
    record = dict(
        status_code=200,
        error=None,
        usage=dict(prompt_tokens=8, completion_tokens=2, total_tokens=10),
    )
    records = [dict(record, finish_reason="tool_calls"), dict(record, finish_reason="stop")]
    if case == "settled_tool_calls":
        records[-1]["finish_reason"] = "tool_calls"
    if case in ("unsettled", "missing_finish"):
        records[-1]["finish_reason"] = None
    if case == "unsettled":
        records[-1].update(
            error="Model request unsettled after Target exit",
            error_kind="unsettled",
            error_stage="target_exit",
        )
    if case == "missing_usage":
        records[-1]["usage"] = None
    if case == "gateway_error":
        records[-1].update(status_code=402, error="Model HTTP 402")
    if case in ("accounted_length", "legacy_accounted_length"):
        records[-1].update(finish_reason="length", error="Model generation did not complete: length")
    error = "Sandbox task failed or timed out"
    timed_out, exit_code, logs, patch = case != "not_timed_out", 1 if case == "other_exit" else 137, "", b"\x00"
    if case == "unclean_patch":
        # A complete native receipt and gateway limit are insufficient without Broker cleanup.
        error = "Native generation limit"
        native = json.dumps(
            dict(
                output="",
                error=error,
                steps=[
                    dict(type="jiuwen_workspace_settled", reason="pending_gateway_stop"),
                ],
            )
        ).encode()
        timed_out, exit_code = False, 0
        logs = base64.b64encode(struct.pack(">BxxxI", 1, len(native)) + native).decode()
        patch = b"--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-before\n+after\n"
        records[-1].update(finish_reason="length", error="Model generation did not complete: length")
    audit = dict(records=records, max_calls=24, violations=["policy violation"] if case == "violation" else [])
    result = dict(
        timed_out=timed_out,
        exit_code=exit_code,
        logs=logs,
        files={task_workspace.PATCH_RESULT: base64.b64encode(patch).decode()},
        audit={"corsi-gateway-audit.json": base64.b64encode(json.dumps(audit).encode()).decode()},
    )
    if case in ("accounted_length", "legacy_accounted_length"):
        result["failure_kind"] = "execution_timeout"

    def execute(request, *, cancelled):
        payload = json.loads(broker_task.decode_files(request["files"])[broker_task.TASK_REQUEST_NAME])
        if case == "settled_stop":
            assert payload["workspace_transport"] == "agentos"
            assert payload["workspace_mode"] == "normal"
            assert payload["native_harness"] is True
        else:
            assert "native_harness" not in payload
            assert "workspace_transport" not in payload
            assert "workspace_mode" not in payload
        return dict(
            run_id=request["run_id"],
            resources={"task": "task-container"},
            image_id="test-image",
            cleanup_confirmed=case not in ("unclean", "unclean_patch"),
            result=result,
        )

    backend = "jiuwenswarm-source"
    monkeypatch.setenv("CORSI_EXECUTION_ID", "evaluation:test-call")
    monkeypatch.setattr(broker_task, "client_from_environment", lambda: SimpleNamespace(execute=execute))
    llm = dict(api_key="test-key", base_url="http://localhost", model_name="test-model", max_tokens=32)
    broker_adapter = SimpleNamespace(
        name=backend,
        llm_config=llm,
        timeout=10,
        upstream_stream=True,
        max_calls=24,
        container_image="test-image",
    )
    if case == "settled_stop":
        broker_adapter.workspace_transport = "agentos"
        broker_adapter.workspace_mode = "normal"
        broker_adapter.native_harness = True

    def run_task(resources, prompt, working, *, ctx):
        return asyncio.run(broker_task.run_task(broker_adapter, resources, prompt, ctx))

    target = AgentTarget.__new__(AgentTarget)
    target.config = dict(
        backend=backend, failure_policy="fail", provider="test", score_on_execution_timeout=case == "accounted_length"
    )
    target.run_id = "test-run"
    if case != "not_swebench":
        target.execution = {"workspace": {"kind": "git"}, "result": {"kind": "git_patch"}}
    adapter = SimpleNamespace(run_task=run_task)
    resources = materialize_benchmark(tmp_path / "candidate")
    store = SimpleNamespace(materialize=lambda _: nullcontext(resources))
    snapshot = SimpleNamespace(snapshot_id="candidate")
    task = SimpleNamespace(
        task_id="task",
        content_id="content",
        repetition=0,
        execution_input=(
            None
            if case == "not_swebench"
            else {"workspace": dict(base_commit="a" * 40, artifact=dict(key="b" * 64, sha256="c" * 64))}
        ),
    )
    archive = SimpleNamespace(write_json_artifact=lambda path, _: {"path": path})

    with pytest.raises(AdapterError, match=error) as raised:
        target._execute(adapter, store, snapshot, archive, task, "task", llm, ())

    retryable = case in ("settled_stop", "settled_tool_calls", "accounted_length")
    assert raised.value.retryable is retryable
    assert raised.value.fatal is not retryable
    facts = raised.value.facts
    assert facts["status"] == "failed"
    assert "model_patch" not in facts["output"]
    assert not any(step.get("type") == task_workspace.WORKSPACE_STOP_EVENT for step in facts["output"]["trace"])
    assert facts.get("task_failure_kind") == ("execution_timeout" if case == "accounted_length" else None)
    if retryable:
        expected_kind = "execution_timeout" if case == "accounted_length" else "transient"
        assert facts["output"]["failure_kind"] == expected_kind
        assert facts["token_usage"]["usage"] == dict(input_tokens=16, output_tokens=4)
    container = next(step for step in facts["output"]["trace"] if step["type"] == "task_container")
    assert container["timed_out"] is result["timed_out"]
    assert container["exit_code"] == result["exit_code"]


@pytest.mark.parametrize("missing", [None])
def test_swebench_incomplete_run_recovers_only_a_settled_noninteractive_round(missing):
    rows = {
        "interaction": dict(type="upstream_record", record=dict(event_type="interaction.auto_denied")),
        "round_error": dict(
            type="upstream_record",
            record=dict(
                event_type="execution.error",
                payload=dict(code="round_execution_error"),
            ),
        ),
        "process": dict(type="process_lifecycle", lifecycle=dict(process_exited=True, scope_closed=True)),
        "audit": dict(type="trusted_model_gateway", violations=[]),
    }
    trace = [row for name, row in rows.items() if name != missing]
    trace.append(
        dict(
            type="model_usage",
            agent_id="trusted-gateway",
            status_code=200,
            usage=None if missing == "usage" else {"total_tokens": 16},
        )
    )
    error = '{"code":"INCOMPLETE_RUN","message":"Runtime stream ended without a completion event."}'
    expected = "transient" if missing is None else "execution"
    target = AgentTarget.__new__(AgentTarget)
    target.config = dict(backend="jiuwenswarm")
    assert target._failure_kind(error, trace, workspace={}, usage_complete=True) == expected
    assert target._failure_kind(error, trace, workspace=None, usage_complete=True) == "execution"
    target.config = dict(backend="dsh")
    assert target._failure_kind(error, trace, workspace={}, usage_complete=True) == "execution"


@pytest.mark.parametrize("key", ["score_on_model_call_budget", "score_on_execution_timeout"])
def test_task_failure_score_option_is_target_only_and_preserves_the_default(key):
    options = dict(
        backend="jiuwenswarm",
        container_image="test-image",
        model_only_network=True,
        trusted_model_gateway=True,
    )
    expected = AgentTarget.normalize_config(options, base_dir=None)
    assert key not in expected
    assert AgentTarget.normalize_config(dict(options, **{key: False}), base_dir=None) == expected
    assert AgentTarget.normalize_config(dict(options, **{key: True}), base_dir=None) == dict(expected, **{key: True})
    with pytest.raises(ValueError, match=f"{key} must be boolean"):
        AgentTarget.normalize_config(dict(options, **{key: "true"}), base_dir=None)
    with pytest.raises(ValueError, match="requires a Broker Task"):
        AgentTarget.normalize_config({key: True}, base_dir=None)
    with pytest.raises(ValueError, match=key):
        normalize_native(dict(options, **{key: True}), base_dir=None)


@pytest.mark.parametrize(
    "case",
    [
        "exhausted",
        "structured_rejection",
        "legacy",
        "invalid_request",
        "role_budget",
        "upstream_error",
        "unsettled",
        "timeout",
        "unclean",
        "evidence",
    ],
)
def test_swebench_target_fails_only_the_task_for_settled_model_call_budget(tmp_path, monkeypatch, case):
    usage = dict(prompt_tokens=8, completion_tokens=2, total_tokens=10)
    records = [dict(status_code=200, error=None, finish_reason="tool_calls", usage=usage)]
    violations = ["Invalid request or trusted model budget exhausted"]
    audit = dict(records=records, max_calls=1, budget_exhausted=case != "invalid_request", violations=violations)
    if case == "structured_rejection":
        audit.update(violations=[], task_budget_rejections={"default": 1})
    if case == "role_budget":
        audit.update(violations=[], budget_exhausted=False, role_budget_rejections={"default": {"count": 1}})
    if case == "upstream_error":
        records[0].update(status_code=502, error="Model HTTP 502")
    if case == "unsettled":
        records[0].update(usage=None, finish_reason=None)
    native = json.dumps(dict(output="", error="Native model request failed", steps=[])).encode()
    timed_out = case == "timeout"
    result = dict(
        timed_out=timed_out,
        exit_code=137 if timed_out else 0,
        logs=base64.b64encode(struct.pack(">BxxxI", 1, len(native)) + native).decode(),
        audit={"corsi-gateway-audit.json": base64.b64encode(json.dumps(audit).encode()).decode()},
    )

    def execute(request, *, cancelled):
        return dict(
            run_id=request["run_id"],
            resources={"task": "task-container"},
            image_id="test-image",
            cleanup_confirmed=case != "unclean",
            result=result,
            **(
                {"archived_execution_artifacts": {"manifest": {"complete": False}, "references": []}}
                if case == "evidence"
                else {}
            ),
        )

    target = AgentTarget.__new__(AgentTarget)
    target.config = dict(
        backend="jiuwenswarm-source",
        failure_policy="stop",
        provider="test",
        score_on_model_call_budget=case != "legacy",
    )
    target.run_id = "test-run"
    target.execution = {"workspace": {"kind": "git"}, "result": {"kind": "git_patch"}}
    llm = dict(api_key="test-key", base_url="http://localhost", model_name="test-model", max_tokens=32)
    broker_adapter = SimpleNamespace(
        name="jiuwenswarm-source",
        llm_config=llm,
        timeout=10,
        upstream_stream=True,
        max_calls=1,
        container_image="test-image",
    )
    monkeypatch.setattr(broker_task, "client_from_environment", lambda: SimpleNamespace(execute=execute))

    def run_task(resources, prompt, working, *, ctx):
        return asyncio.run(broker_task.run_task(broker_adapter, resources, prompt, ctx))

    resources = materialize_benchmark(tmp_path / "candidate")
    task = SimpleNamespace(
        task_id="task",
        content_id="content",
        repetition=0,
        execution_input={"workspace": dict(base_commit="a" * 40, artifact=dict(key="b" * 64, sha256="c" * 64))},
    )
    with pytest.raises(AdapterError) as raised:
        target._execute(
            SimpleNamespace(run_task=run_task),
            SimpleNamespace(materialize=lambda _: nullcontext(resources)),
            SimpleNamespace(snapshot_id="candidate"),
            SimpleNamespace(write_json_artifact=lambda path, _: {"path": path}),
            task,
            "task",
            llm,
            (),
        )

    failure = raised.value
    scoreable = case in ("exhausted", "structured_rejection")
    assert not failure.retryable
    assert failure.fatal is not scoreable
    assert failure.facts.get("task_failure_kind") == ("model_call_budget" if scoreable else None)
    assert failure.facts["status"] == "failed"
    assert "model_patch" not in failure.facts["output"]
    if scoreable:
        assert failure.facts["output"]["failure_kind"] == "model_call_budget"
        assert failure.facts["token_usage"]["complete"] is True
        assert failure.facts["token_usage"]["usage"] == dict(input_tokens=8, output_tokens=2)


def test_swebench_grades_only_verified_rate_limit_recovery(monkeypatch):
    from dataclasses import asdict

    from corsi.adapters.benchmark.swebench import benchmark
    from corsi.substrate.metering.external_usage import collect_usage

    identity = dict(task_id="one", content_id="abc", repetition=0)
    task = SimpleNamespace(**identity, split="test")
    private = {"one": dict(content_id="abc", split="test", instance={})}
    context = SimpleNamespace(
        read_artifact=lambda ref: json.dumps(private).encode(),
        read_execution_artifact=lambda output, kind: b"patch",
        write_artifact=lambda name, data: name,
    )
    grader = benchmark.SWEBench(context, "ref")
    monkeypatch.setattr(benchmark, "evaluate_patch", lambda *a, **kw: dict(run_id="one", resolved=1))
    request = dict(model="m", request_audit=dict(messages_sha256="same", tool_count=7))
    rejected = dict(**request, status_code=429, error="Model HTTP 429", retryable_rate_limit=True, usage=None)
    success = dict(
        **request,
        status_code=200,
        finish_reason="stop",
        usage=dict(prompt_tokens=4, completion_tokens=2, total_tokens=6),
    )
    records = [rejected, success]
    usage = asdict(collect_usage(records))
    usage["latency_ms"] = 123.4
    payload = dict(
        **identity,
        usage=usage,
        external_usage_complete=False,
        trace=[dict(type="trusted_model_gateway", records=records, violations=[])],
    )
    output = dict(**identity, status="completed", payload=payload)
    with pytest.raises(AdapterError, match="billing incomplete"):
        grader.grade(task, output, timeout=1)
    payload["recovered_gateway_rate_limit"] = True
    assert grader.grade(task, output, timeout=1)["scores"] == {"resolved": 1, "tokens": 6}
    usage.update(prompt_tokens=5, total_tokens=7)
    with pytest.raises(AdapterError, match="billing incomplete"):
        grader.grade(task, output, timeout=1)
    usage.update(prompt_tokens=4, total_tokens=6)
    success["usage"] = None
    with pytest.raises(AdapterError, match="billing incomplete"):
        grader.grade(task, output, timeout=1)
