# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Surviving SWE-bench workspace, patch, failure classification, and grading contracts."""

import hashlib
import json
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
