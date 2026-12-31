# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Surviving SWE-bench workspace, patch, failure classification, and grading contracts."""

import errno
import hashlib
import json
import os
import subprocess
import tarfile
from types import SimpleNamespace

import pytest
import yaml

from corsi.adapters.benchmark.swebench import workspace_source
from corsi.adapters.target.agent import AgentTarget, classify_failure
from corsi.harness.harness_options import normalize_native
from corsi.harness.jiuwenswarm import (
    SWEBENCH_RESOURCE_PROFILE,
    load_agent_resources,
    materialize_benchmark,
    validate_container_resources,
)
from corsi.harness.jiuwenswarm.task_policy import WORKSPACE_TOOLS
from corsi.kernel.evaluation.evaluator import AdapterError
from corsi.substrate.sandbox import git_workspace
from corsi.substrate.sandbox.git_workspace import export_patch
from tests.support.paths import git_executable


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


def test_swebench_candidate_keeps_the_selected_repair_skill(tmp_path):
    root = materialize_benchmark(tmp_path / "source", profile=SWEBENCH_RESOURCE_PROFILE)
    assert WORKSPACE_TOOLS == ("bash", "read_file", "edit_file", "grep", "glob", "write_file", "list_files")
    declaration = root / "agent.yaml"
    agent = yaml.safe_load(declaration.read_text())
    assert agent["mode"] == "agent.code.normal"
    validate_container_resources(root, allowed_tools=WORKSPACE_TOOLS)
    assert (root / "skills/repository_repair/SKILL.md").is_file()
    assert load_agent_resources(root, WORKSPACE_TOOLS) == (
        ["read_file"],
        ["repository_repair"],
    )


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


@pytest.mark.parametrize("key", ["score_on_model_call_budget"])
def test_task_failure_score_option_is_target_only_and_preserves_the_default(key):
    from corsi.harness.harness_options import normalize_native_target

    options = dict(
        backend="jiuwenswarm",
        container_image="test-image",
        model_only_network=True,
        trusted_model_gateway=True,
    )
    expected = normalize_native_target(options, None)
    assert key not in expected
    assert normalize_native_target(dict(options, **{key: False}), None) == expected
    assert normalize_native_target(dict(options, **{key: True}), None) == dict(expected, **{key: True})
    with pytest.raises(ValueError, match=f"{key} must be boolean"):
        normalize_native_target(dict(options, **{key: "true"}), None)
    with pytest.raises(ValueError, match="requires a Broker Task"):
        normalize_native_target({key: True}, None)
    with pytest.raises(ValueError, match=key):
        normalize_native(dict(options, **{key: True}), base_dir=None)
    with pytest.raises(ValueError, match="host-only"):
        AgentTarget.normalize_config(options, base_dir=None)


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


@pytest.mark.parametrize(
    ("source", "invalid"),
    [
        ("acp", dict(external_usage_complete=True)),
        ("session", dict(external_usage_complete=True)),
        ("acp", dict(usage_unknown=True)),
        ("session", dict(usage_unknown=True)),
        ("acp", dict(reported_usage=None)),
        ("session", dict(reported_usage=None)),
        ("acp", dict(reported_usage=dict(input_tokens=3, output_tokens=3))),
        ("session", dict(reported_usage=dict(input_tokens=3, output_tokens=3))),
        ("acp", dict(reported_usage=dict(input_tokens=4, output_tokens=2, total_tokens=5))),
        ("session", dict(reported_usage=dict(input_tokens=4, output_tokens=2, total_tokens=5))),
        ("acp", dict(reported_usage=dict(input_tokens=4, output_tokens=2, prompt_tokens=5))),
        ("session", dict(reported_usage=dict(input_tokens=4, output_tokens=2, prompt_tokens=5))),
    ],
)
def test_local_swebench_grades_reported_usage_without_gateway_claims(source, invalid, monkeypatch):
    from corsi.adapters.benchmark.swebench import benchmark

    identity = dict(task_id="one", content_id="abc", repetition=0)
    task = SimpleNamespace(**identity, split="test")
    private = {"one": dict(content_id="abc", split="test", instance={})}
    artifacts = []
    context = SimpleNamespace(
        read_artifact=lambda ref: json.dumps(private).encode(),
        read_execution_artifact=lambda output, kind: b"patch",
        write_artifact=lambda name, data: artifacts.append(json.loads(data)),
    )
    grader = benchmark.SWEBench(context, "ref")
    monkeypatch.setattr(benchmark, "evaluate_patch", lambda *a, **kw: dict(run_id="one", resolved=1))
    payload = dict(
        **identity, usage_source=source, external_usage_complete=False, usage_unknown=False,
        usage=dict(prompt_tokens=4, completion_tokens=2, total_tokens=6),
        reported_usage=dict(input_tokens=4, output_tokens=2),
    )
    output = dict(**identity, status="completed", payload=payload)
    assert grader.grade(task, output, timeout=1)["scores"] == {"resolved": 1, "tokens": 6}
    assert artifacts[0]["usage_source"] == source
    with pytest.raises(AdapterError, match="billing incomplete"):
        grader.grade(task, dict(output, payload=dict(payload, **invalid)), timeout=1)
    assert len(artifacts) == 1


def test_acp_git_workspace_publishes_private_checkout_diff(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.swebench.benchmark import EXECUTION
    from corsi.contracts.acp import TurnResult
    from corsi.contracts.benchmark import Task
    from corsi.harness import transport
    from corsi.kernel.evaluation.evaluator import _execution_result
    from corsi.substrate.preparation import ScoringContext

    repo = tmp_path / "original"
    repo.mkdir()
    git = git_executable()
    subprocess.run([git, "init", "-q"], cwd=repo, check=True)
    (repo / "code").write_text("before\n")
    subprocess.run([git, "add", "code"], cwd=repo, check=True)
    subprocess.run([git, "-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "base"],
                   cwd=repo, check=True)
    commit = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    store = tmp_path / "store"
    artifact = workspace_source.publish_workspace(repo, commit, store)
    monkeypatch.setenv(git_workspace.WORKSPACE_STORE, str(store))
    binding = {"workspace": {"artifact": artifact, "base_commit": commit}}
    task = Task("t", "c", "train", {"prompt": "fix"}, execution_input=binding)
    runtime = dict(directory=tmp_path, run_id="run", conditions=EXECUTION)
    target = AgentTarget.from_runtime({"backend": "dsh"}, runtime)
    checkouts = []

    class Session:
        async def open_session(self, spec, *, cwd, **kwargs):
            checkouts.append(cwd)
            return self

        async def prompt(self, prompt, *, timeout_sec):
            code = checkouts[-1] / "code"
            assert code.read_text() == "before\n"
            code.write_text("after\n")
            return TurnResult("done", stop_reason, reported_usage={"input_tokens": 7, "output_tokens": 3})

        async def close(self):
            pass

    monkeypatch.setattr(transport, "create_transport", lambda *args, **kwargs: Session())
    context = ScoringContext(
        {"public_artifacts": [], "private_artifacts": []}, {}, directory=tmp_path, run_id="run", root_id="root"
    )
    # Verify checkout cleanup across successive executions.
    for stop_reason in ("end_turn", "max_turns"):  # test-lint: allow-loop
        facts = target.execute("root", task, timeout=20)
        scoring = _execution_result(facts, task, "root", target, spec=EXECUTION)
        assert "answer" not in scoring
        assert scoring["payload"]["external_usage_complete"] is False
        assert scoring["payload"]["usage_source"] == "acp"
        assert scoring["payload"]["trace"] == [{"type": "workspace_stop", "reason": stop_reason}]
        assert scoring["payload"]["usage"] == {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}
        assert facts["usage"] == {"tokens": 10}
        assert b"-before\n+after" in context.read_execution_artifact(scoring, "git_patch")
        assert not checkouts[-1].exists()
    assert (repo / "code").read_text() == "before\n"
    (store / (artifact["key"] + ".tar.gz")).write_bytes(b"changed")
    with pytest.raises(AdapterError, match="content differs"):
        target.execute("root", task, timeout=20)
    assert len(checkouts) == 2


@pytest.mark.parametrize("invalid_path", ["../private", "absolute", "dir/private", "link", "alias", ".git/config"])
def test_repository_file_callbacks_stay_in_checkout(tmp_path, invalid_path):
    from corsi.substrate.acp.repository import repository_file

    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    outside = tmp_path / "private"
    outside.write_text("unchanged")
    (root / "link").symlink_to(outside)
    (root / "alias").hardlink_to(outside)
    (root / "dir").symlink_to(tmp_path)
    path = str(outside) if invalid_path == "absolute" else invalid_path
    with pytest.raises((ValueError, OSError)):
        repository_file(root, "fs/write_text_file", dict(path=path, content="bad"))
    with pytest.raises((ValueError, OSError)):
        repository_file(root, "fs/read_text_file", dict(path=path))
    assert outside.read_text() == "unchanged"
    assert not (root / ".git/config").exists()
    repository_file(root, "fs/write_text_file", dict(path="code", content="a\nb\nc\n"))
    assert repository_file(root, "fs/read_text_file", dict(path="code", offset=2, limit=1)) == {"content": "b\n"}


def test_repository_file_closes_descriptor_when_stream_setup_fails(tmp_path, monkeypatch):
    from corsi.substrate.acp.repository import repository_file

    path = "src/pkg/code"
    (tmp_path / path).parent.mkdir(parents=True)
    repository_file(tmp_path, "fs/write_text_file", dict(path=path, content="original"))
    opened = []

    def fail_stream(fd, *args, **kwargs):
        opened.append(fd)
        raise OSError("stream setup failed")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", fail_stream)
        with pytest.raises(OSError, match="stream setup failed"):
            repository_file(tmp_path, "fs/write_text_file", dict(path=path, content="replacement"))
    with pytest.raises(OSError) as error:
        os.fstat(opened[0])
    assert error.value.errno == errno.EBADF
    assert repository_file(tmp_path, "fs/read_text_file", dict(path=path)) == {"content": "original"}


def test_jiuwenswarm_repository_requires_bound_complete_usage(tmp_path):
    from corsi.harness.jiuwenswarm.repository import session_usage

    session = tmp_path / "agent/sessions/internal"
    session.mkdir(parents=True)
    metadata = dict(channel_metadata=dict(acp_original_session_id="id", cwd="/checkout"))
    (session / "metadata.json").write_text(json.dumps(metadata))
    usage = dict(input_tokens=31, output_tokens=11, total_tokens=42)
    rows = [
        dict(event_type="chat.llm_call_start"),
        dict(event_type="chat.llm_call_end"),
        dict(event_type="chat.usage_summary", usage=usage),
        dict(event_type="chat.request_completed", status="success"),
    ]

    def receipt(records, *, turn_limited=False):
        data = "\n".join(json.dumps({"request_id": "one", **item}) for item in records)
        (session / "history.jsonl").write_text(data)
        return session_usage(tmp_path, "id", "/checkout", turn_limited=turn_limited)

    assert receipt(rows) == dict(usage, model_calls=1)
    assert session_usage(tmp_path, "other", "/checkout") is None
    assert session_usage(tmp_path, "id", "/other") is None
    assert receipt(rows[:-1]) is None
    assert receipt(rows[1:]) is None
    assert receipt([*rows, rows[2]]) is None
    assert receipt([*rows, dict(rows[0], request_id="two")]) is None
    cancelled = [*rows[:-1], dict(rows[-1], status="cancelled")]
    assert receipt(cancelled) is None
    assert receipt(cancelled, turn_limited=True) == dict(usage, model_calls=1)
    assert receipt(cancelled[1:], turn_limited=True) is None
    incomplete = dict(rows[2], usage=dict(usage, missing_usage_calls=1))
    assert receipt([*rows[:2], incomplete, cancelled[-1]], turn_limited=True) is None
    assert receipt([*cancelled, rows[-1]], turn_limited=True) is None
    assert receipt([*rows[:-1], dict(rows[-1], status="failed")], turn_limited=True) is None
    usage["total_tokens"] = 0
    assert receipt(rows) is None


def test_repository_file_and_session_usage_handle_symlinked_parent_dir(tmp_path):
    from corsi.harness.jiuwenswarm.repository import session_usage
    from corsi.substrate.acp.repository import repository_file

    real_tmp = tmp_path / "real_tmp"
    real_repo = real_tmp / "repo"
    real_repo.mkdir(parents=True)
    link_tmp = tmp_path / "link_tmp"
    link_tmp.symlink_to(real_tmp)
    alias_tmp = tmp_path / "alias_tmp"
    alias_tmp.symlink_to(real_tmp)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (real_repo / "escape").symlink_to(outside)

    # Reading/writing via symlinked root, resolved path, and symlinked alias parent all work.
    link_root = link_tmp / "repo"
    repository_file(link_root, "fs/write_text_file", dict(path=str(real_repo / "a.txt"), content="hello\n"))
    assert repository_file(link_root, "fs/read_text_file", dict(path=str(link_root / "a.txt"))) == {
        "content": "hello\n"
    }
    assert repository_file(link_root, "fs/read_text_file", dict(path=str(alias_tmp / "repo" / "a.txt"))) == {
        "content": "hello\n"
    }
    # Symlinks inside the checkout itself must still be rejected.
    with pytest.raises((ValueError, OSError)):
        repository_file(link_root, "fs/read_text_file", dict(path=str(real_repo / "escape")))
    with pytest.raises((ValueError, OSError)):
        repository_file(link_root, "fs/write_text_file", dict(path=str(link_root / "escape"), content="bad"))
    assert outside.read_text() == "secret"

    # session_usage matches checkout across symlinked parent dir.
    home = tmp_path / "home"
    session = home / "agent/sessions/internal"
    session.mkdir(parents=True)
    metadata = dict(channel_metadata=dict(acp_original_session_id="sid-1", cwd=str(real_repo)))
    (session / "metadata.json").write_text(json.dumps(metadata))
    usage = dict(input_tokens=10, output_tokens=5, total_tokens=15)
    rows = [
        dict(request_id="r1", event_type="chat.llm_call_start"),
        dict(request_id="r1", event_type="chat.llm_call_end"),
        dict(request_id="r1", event_type="chat.usage_summary", usage=usage),
        dict(request_id="r1", event_type="chat.request_completed", status="success"),
    ]
    (session / "history.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    assert session_usage(home, "sid-1", link_root) == dict(usage, model_calls=1)


@pytest.mark.parametrize("stage", ["stage_workspace", "export_patch", "prompt_timeout", "prompt_oserror"])
def test_acp_timeout_error_not_misclassified_as_transport_fatal(tmp_path, monkeypatch, stage):
    from corsi.adapters.benchmark.swebench.benchmark import EXECUTION
    from corsi.contracts.acp import TurnResult
    from corsi.contracts.benchmark import Task
    from corsi.harness import transport

    repo = tmp_path / "original"
    repo.mkdir()
    git = git_executable()
    subprocess.run([git, "init", "-q"], cwd=repo, check=True)
    (repo / "code").write_text("before\n")
    subprocess.run([git, "add", "code"], cwd=repo, check=True)
    subprocess.run(
        [git, "-c", "user.name=T", "-c", "user.email=t@example.org", "commit", "-qm", "base"],
        cwd=repo,
        check=True,
    )
    commit = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    store = tmp_path / "store"
    artifact = workspace_source.publish_workspace(repo, commit, store)
    monkeypatch.setenv(git_workspace.WORKSPACE_STORE, str(store))
    binding = {"workspace": {"artifact": artifact, "base_commit": commit}}
    task = Task("t", "c", "train", {"prompt": "fix"}, execution_input=binding)
    runtime = dict(directory=tmp_path, run_id="run", conditions=EXECUTION)
    target = AgentTarget.from_runtime({"backend": "dsh"}, runtime)

    if stage == "stage_workspace":
        monkeypatch.setattr(
            git_workspace,
            "stage_workspace",
            lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("stage deadline")),
        )
    elif stage == "export_patch":
        real_export = git_workspace.export_patch
        export_calls = 0

        def _timeout_after_stage(*args, **kwargs):
            nonlocal export_calls
            export_calls += 1
            if export_calls == 1:
                return real_export(*args, **kwargs)
            raise TimeoutError("export deadline")

        monkeypatch.setattr(git_workspace, "export_patch", _timeout_after_stage)

    class Session:
        async def open_session(self, spec, *, cwd, **kwargs):
            return self

        async def prompt(self, prompt, *, timeout_sec):
            if stage == "prompt_timeout":
                raise TimeoutError("prompt deadline")
            if stage == "prompt_oserror":
                raise OSError("broken pipe")
            return TurnResult("done", "end_turn", reported_usage={"input_tokens": 1, "output_tokens": 1})

        async def close(self):
            pass

    monkeypatch.setattr(transport, "create_transport", lambda *args, **kwargs: Session())
    if stage == "prompt_oserror":
        with pytest.raises(AdapterError, match="ACP target transport error") as exc_info:
            target.execute("root", task, timeout=20)
        assert exc_info.value.fatal is True
    elif stage == "export_patch":
        with pytest.raises(AdapterError, match="Git patch export timed out") as exc_info:
            target.execute("root", task, timeout=20)
        assert exc_info.value.fatal is False
        assert exc_info.value.facts["output"]["failure_kind"] == "TimeoutError"
        assert exc_info.value.facts["token_usage"]["usage_unknown"] is False
        assert exc_info.value.facts["token_usage"]["usage"] == {"input_tokens": 1, "output_tokens": 1}
    else:
        with pytest.raises(TimeoutError):
            target.execute("root", task, timeout=20)
