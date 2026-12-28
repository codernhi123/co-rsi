# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression cases for the Office scoring and delivery boundaries."""

import asyncio
import hashlib
import tarfile
import time
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.judge.client import empty_usage, token_usage
from corsi.adapters.benchmark.workbuddy import benchmark, composite, handoff, rule, worker
from corsi.contracts.benchmark import AdapterError, Task
from corsi.contracts.evaluation_artifacts import ArtifactEntry, ArtifactManifest
from corsi.substrate.sandbox.payload import pack_relative_tar
from examples.workbuddy.replay import replay

KEY = "health-quote-L2-003"
IMAGE = "sha256:" + "9" * 64


@pytest.mark.parametrize("cached", [None, 2000])
def test_request_usage(cached):
    meter = dict(prompt_tokens=10000, completion_tokens=500)
    if cached is not None:
        meter["prompt_tokens_details"] = {"cached_tokens": cached}

    async def post(*args, **kwargs):
        response = dict(usage=meter, choices=[dict(finish_reason="stop", message=dict(content="ok"))])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: response)

    usage = empty_usage()
    route = SimpleNamespace(model="m", api_key="test-only")
    asyncio.run(composite.request_score(SimpleNamespace(post=post), route, "prompt", 3, usage))
    result = token_usage(usage, provider="openai_compatible", model="m")
    assert result["complete"] and result["usage"]["input_tokens"] == 10000
    assert result["usage"]["cache_read_tokens"] == (cached or 0)


@pytest.mark.parametrize("error", [ValueError, ImportError, tarfile.TarError, IndexError])
def test_artifact_failure_has_receipt(error):
    def failed(*args):
        raise error("no artifact")

    task = Task(KEY, "id", "val", {})
    grading = dict(tasks=[task.to_record()], judge={"config": {"model": "m"}})
    adapter = benchmark.CompositeOffice(grading, SimpleNamespace(read_execution_artifact=failed))
    result = dict(task.to_record(), status="completed", result_artifacts={"deliverable": {}})
    with pytest.raises(AdapterError) as exc:
        adapter.grade(task, result, timeout=5)
    assert exc.value.fatal and exc.value.facts["token_usage"]["call_count"] == 0


def test_docker_environment_and_interruption(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setenv("DOCKER_HOST", "tcp://invalid:2375")
    monkeypatch.setenv("WORKBUDDY_JUDGE_API_KEY", "not-for-docker")

    async def execute(self, args, payload, **kwargs):
        seen.append(args)
        assert "WORKBUDDY_JUDGE_API_KEY" not in kwargs["env"]
        assert not kwargs["env"].get("DOCKER_HOST", "").startswith("tcp")
        assert kwargs["output_limit"] <= 65536
        if args[1] == "run":
            raise KeyboardInterrupt()
        self.process = SimpleNamespace(returncode=0)

    monkeypatch.setattr(rule.ProcessRun, "execute", execute)
    assert not benchmark.WorkBuddyOffice.retry_safe
    with pytest.raises(TimeoutError):
        rule.run_rule(b"", KEY, None, image=IMAGE, timeout=0)
    assert not seen
    with pytest.raises(KeyboardInterrupt):
        rule.docker_run(["docker", "run"], tmp_path, "test", time.monotonic() + 3)
    assert seen[-1] == ["docker", "rm", "-f", "test"]


def test_worker_failure_preserves_usage(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = {"config": {}, "python": "python"}
    monkeypatch.setattr(worker, "runtime", lambda config: settings)

    async def execute(self, *args, **kwargs):
        journal = worker.UsageJournal(empty_usage())
        journal.update(requests=1, input_tokens=500, output_tokens=50)
        self.process = SimpleNamespace(returncode=1)

    monkeypatch.setattr(worker.ProcessRun, "execute", execute)
    usage = empty_usage()
    with pytest.raises(AdapterError):
        worker.judge(tmp_path, {}, time.monotonic() + 5, task=KEY, output=b"x", settings=settings, usage=usage)
    assert usage["input_tokens"] + usage["output_tokens"] == 550


def test_sandbox_bundle_handoff():
    task = Task(KEY, "id", "train", {})
    path = rule.SAMPLE[KEY]
    sha = hashlib.sha256(b"test").hexdigest()
    manifest = ArtifactManifest(task_id=KEY, snapshot_id="s", collected=(ArtifactEntry(path, sha, 4),))
    data = dict(sandbox_bundle=pack_relative_tar({path: b"test"}), sandbox_manifest=manifest.to_json().encode())
    context = SimpleNamespace(read_execution_artifact=lambda result, name: data[name])
    result = dict(snapshot_id="s", result_artifacts=data)
    assert handoff.submission(context, task, result) == b"test"
    data["sandbox_bundle"] = pack_relative_tar({path: b"changed"})
    with pytest.raises(ValueError, match="digest"):
        handoff.submission(context, task, result)
    result["snapshot_id"] = "other"
    with pytest.raises(ValueError, match="identity"):
        handoff.submission(context, task, result)


@pytest.mark.parametrize("last", [None, 12, "a" * 64])
def test_replay_preflight_before_preparation(tmp_path, monkeypatch, last):
    def fail(*args):
        pytest.fail("preflight did not finish")

    monkeypatch.setattr(benchmark.WorkBuddyOffice, "prepare", fail)
    sha = hashlib.sha256(b"x").hexdigest()
    (tmp_path / sha).write_bytes(b"x")
    config = dict(use="workbuddy_rule", config=dict(tasks=[KEY], archive="archive", image=IMAGE))
    first = dict(task_id=KEY, candidate_id="a", sha256=sha, reward=1)
    with pytest.raises(ValueError):
        replay(config, [first, dict(first, candidate_id="b", sha256=last)], base_dir=tmp_path, directory=tmp_path)


@pytest.mark.parametrize("returned", [("b", "a"), ("a", "a"), ("a", "other")])
def test_parallel_verdict_identity(returned, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKBUDDY_JUDGE_CACHE", str(tmp_path))
    monkeypatch.setenv("WORKBUDDY_JUDGE_BASE_URL", "https://judge.invalid/v1")
    monkeypatch.setenv("WORKBUDDY_JUDGE_API_KEY", "test-only")
    plan = SimpleNamespace(task_id=KEY, judges=[SimpleNamespace(item_ids=["a", "b"])])
    settings = dict(config=composite.options({"model": "m"}), endpoint=composite.digest(composite.endpoint()))

    async def run(*args):
        verdicts = [
            SimpleNamespace(item_id=k, status=SimpleNamespace(value="pass" if k == "a" else "fail"), metadata={})
            for k in returned
        ]
        return SimpleNamespace(verdicts=verdicts, metadata={"judge_status": "completed"})

    monkeypatch.setattr(composite, "run_official", run)
    calls = composite.evaluate(tmp_path, plan, "sha", settings, empty_usage(), "evidence")
    if returned == ("b", "a"):
        assert asyncio.run(calls) == [True, False]
    else:
        with pytest.raises(AdapterError, match="Mismatched"):
            asyncio.run(calls)
        assert not list(tmp_path.rglob("*.json"))
