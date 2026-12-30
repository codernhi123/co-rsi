# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Per-item cache, isolation, and billed attempts."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.judge.client import JudgeTruncated, attempt_usage, empty_usage
from corsi.adapters.benchmark.workbuddy_office import composite, worker
from corsi.contracts.benchmark import AdapterError

KEY = "case"


@pytest.mark.parametrize(
    "opts",
    [{"model": ""}, {"model": "m", "parallelism": 9}, {"model": "m", "retries": False}, {"model": "m", "api_key": "x"}],
)
def test_judge_options(opts):
    with pytest.raises(ValueError):
        composite.options(opts)


@pytest.mark.parametrize("url", ["", "http://host", "https://key@host", "https://host?token=x"])
def test_unsafe_route(monkeypatch, url):
    monkeypatch.setenv("WORKBUDDY_JUDGE_BASE_URL", url)
    with pytest.raises(ValueError):
        composite.endpoint()


def test_cache_excludes_only_elapsed_time():
    score = {"test_pass_rate": 1, "wall_time_sec": 2}
    original = composite.cache_identity("do", score, "sheet")
    score["wall_time_sec"] = 3
    assert composite.cache_identity("do", score, "sheet") == original
    assert score["wall_time_sec"] == 3
    assert composite.cache_identity("do", score, "changed") != original
    assert composite.cache_identity("other", score, "sheet") != original
    score["test_pass_rate"] = 0
    assert composite.cache_identity("do", score, "sheet") != original


@pytest.mark.parametrize("rule_weight,expected", [(0.85, 0.925), (0.8, 0.9)])
def test_official_merge_if_installed(rule_weight, expected):
    pytest.importorskip("shared.verifier.scoring")
    weights = dict(method="weighted_sum", rule_weight=rule_weight, llm_weight=1 - rule_weight)
    assert composite.merge(1, 1, 2, weights)["overall"] == expected
    with pytest.raises(ValueError, match="counts"):
        composite.merge(1, 0, 0, weights)


def test_partial_official_failure_retries_only_unresolved_items(tmp_path, monkeypatch):
    plan = SimpleNamespace(task_id=KEY, judges=[SimpleNamespace(item_ids=["a", "b"])])
    monkeypatch.setenv("WORKBUDDY_JUDGE_CACHE", str(tmp_path))
    monkeypatch.setenv("WORKBUDDY_JUDGE_BASE_URL", "https://judge.invalid/v1")
    monkeypatch.setenv("WORKBUDDY_JUDGE_API_KEY", "test-only")
    settings = dict(config=composite.options({"model": "m"}), endpoint=composite.digest(composite.endpoint()))
    batches = []

    async def run_official(root, active_plan, pending, config, usage, base):
        batches.append(list(pending))
        verdicts = [
            SimpleNamespace(
                item_id=item,
                status=SimpleNamespace(value="pass" if item == "a" else "fail"),
                metadata={"error_type": "api_error"} if item == "b" and len(batches) == 1 else {},
            )
            for item in reversed(pending)
        ]
        status = "partial" if len(batches) == 1 else "completed"
        return SimpleNamespace(verdicts=verdicts, metadata={"judge_status": status})

    monkeypatch.setattr(composite, "run_official", run_official)

    def grade():
        return asyncio.run(composite.evaluate(tmp_path, plan, "sha", settings, empty_usage(), "inputs"))

    with pytest.raises(AdapterError, match="unavailable"):
        grade()
    settings["config"].update(timeout=80, retries=0, parallelism=4)
    assert grade() == grade() == [True, False]
    assert batches == [["a", "b"], ["b"]]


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
        asyncio.run(worker.judge(tmp_path, {}, time.monotonic() + 5, task=KEY, sha="x", settings=settings, usage=usage))
    assert usage["input_tokens"] + usage["output_tokens"] == 550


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


def test_truncated_receipt():
    class Truncated:
        def complete(self, messages, timeout):
            raise JudgeTruncated("length", attempt_usage(11, 8, 2))

    usage = empty_usage()
    with pytest.raises(JudgeTruncated):
        asyncio.run(composite.request_score(Truncated(), "prompt", 1, usage))
    assert usage == dict(empty_usage(), input_tokens=11, output_tokens=8, cache_tokens=2, requests=1)
