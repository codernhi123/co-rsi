# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated child-side WorkBuddy Office rubric scoring for a verified Rule run."""

import asyncio
import hashlib
import os
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from corsi.adapters.benchmark.judge.cache import JudgeCache, rubric_key
from corsi.adapters.benchmark.judge.checks import digest, strict_json
from corsi.adapters.benchmark.judge.client import (
    JudgeTruncated,
    OpenAICompatJudge,
    add_usage,
    unknown_attempt,
)
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import fields, integer, text

from .dataset import SOURCE

DECODING = dict(temperature=0, json_mode=True)


def endpoint():
    value = os.environ.get("WORKBUDDY_JUDGE_BASE_URL", "").rstrip("/")
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname:
        raise ValueError("Expected an HTTPS judge endpoint")
    if url.username is not None or url.query or url.fragment:
        raise ValueError("WORKBUDDY_JUDGE_BASE_URL must be an HTTPS endpoint without credentials")
    return value


def options(value):
    config = fields(
        value,
        {"timeout": 250, "retries": 2, "parallelism": 3, "max_calls": 100, "max_tokens": 16384},
        required=("model",),
    )
    text(config["model"], "judge.model")
    for field in ("max_calls", "max_tokens"):
        integer(config[field], field, 1)
    for key, low, high in (("timeout", 1, 1800), ("retries", 0, 3), ("parallelism", 1, 8)):
        if integer(config[key], key, low) > high:
            raise ValueError(f"judge.{key} exceeds {high}")
    return config


def merge(rule, passed, total, weights):
    from shared.verifier.scoring import finalize_score

    if any(isinstance(n, bool) or not isinstance(n, int) for n in (passed, total)):
        raise ValueError("Invalid rubric counts")
    if not 0 <= passed <= total or total == 0:
        raise ValueError("Invalid rubric counts")
    component = round(passed / total, 4)
    numeric = dict(test_pass_rate=rule, llm_judge_component_score=component)
    score = SimpleNamespace(reward=rule, numeric=numeric, metadata={}, diagnostics={}, judge_results=[], test_status="")
    finalize_score(score, None, None, weights)
    if not score.metadata["score_merge"]["applied"]:
        raise ValueError("Office composite score unavailable")
    return dict(rubric=component, rubric_passed=passed, rubric_total=total, overall=score.reward)


def evidence(logs):
    records = strict_json((logs / "artifact_manifest.json").read_text(encoding="utf-8"))["artifacts"]
    if not isinstance(records, list) or not records:
        raise ValueError("Missing Office evidence")
    inputs = []
    for record in records:
        relative = Path(record["text_path"])
        target = logs / relative
        if relative.parent != Path("artifact_text") or record.get("extract_status") != "ok":
            raise ValueError("Invalid Office evidence path or extraction")
        if target.is_symlink() or target.parent.is_symlink() or not target.is_file():
            raise ValueError("Expected regular Office evidence")
        if not 0 < target.stat().st_size <= 4 * 1024 * 1024:
            raise ValueError("Invalid Office evidence size")
        content = target.read_bytes()
        if not content.decode("utf-8").strip():
            raise ValueError("Empty Office evidence")
        inputs.append([record, hashlib.sha256(content).hexdigest()])
    return digest(inputs)


def prepare(root, task):
    from shared.verifier import items, judge_yaml, manifest

    logs = root / "logs/verifier"
    fingerprint = evidence(logs)
    plan = items.build_plan(
        dataset_id=SOURCE,
        task_id=task,
        source_case=task,
        manifest=manifest.load_manifest(root),
        judge_config=judge_yaml.load_judge_config(root),
        timeout_sec=120,
        llm_judge_enabled=True,
    )
    instruction = (root / "instruction.md").read_text(encoding="utf-8")
    if not instruction.strip() or not plan.judges[-1].item_ids or plan.judges[-1].family != "llm":
        raise ValueError("Incomplete Office rubric plan")
    score = strict_json((logs / "score.json").read_text(encoding="utf-8"))
    return plan, cache_identity(instruction, score, fingerprint)


def cache_identity(instruction, score, fingerprint):
    """Bind official prompt inputs except Docker duration. Never modify the judge input."""
    stable = {k: v for k, v in score.items() if k != "wall_time_sec"}
    return digest([instruction, stable, fingerprint])


async def request_score(client, prompt, timeout, usage):
    # Account for each in-flight call before I/O. Only the event loop updates the journal.
    usage.update(add_usage(usage, unknown_attempt()))
    billed = None
    try:
        reply, billed = await asyncio.to_thread(client.complete, [dict(role="user", content=prompt)], timeout)
    except JudgeTruncated as exc:
        billed = exc.usage
        raise
    finally:
        if billed is not None:
            previous = dict(
                usage,
                requests=usage["requests"] - 1,
                n_unknown=usage["n_unknown"] - 1,
                cache_unknown=usage["cache_unknown"] - 1,
            )
            usage.update(add_usage(previous, billed))
    return reply


async def run_official(root, plan, pending, config, usage, base):
    from shared.verifier import llm

    env = llm.VerifierLLMRoute(base, "host-only", config["model"]).to_env()
    env.update(LLM_JUDGE_TIMEOUT_SEC=str(config["timeout"]), WB_LLM_JUDGE_MAX_PROMPT_CHARS="180000")
    paths = dict(task_dir=str(root), verifier_dir=str(root / "logs/verifier"))
    context = SimpleNamespace(env=env, host_paths=paths)
    spec = replace(plan.judges[-1], item_ids=list(pending))
    client = OpenAICompatJudge(
        config["model"],
        base_url=base,
        api_key_env="WORKBUDDY_JUDGE_API_KEY",
        transport_retries=0,
        max_tokens=config["max_tokens"],
        **DECODING,
    )

    async def request(route, prompt, timeout):
        if usage["requests"] >= config["max_calls"]:
            raise RuntimeError("Office judge call budget exhausted")
        return await request_score(client, prompt, timeout, usage)

    runner = llm.RubricLLMJudgeRunner(
        request_fn=request,
        retries=config["retries"],
        max_concurrent=config["parallelism"],
        retry_sleep_sec=3,
    )
    result = await runner.run(context, plan, None, spec)
    return result


async def evaluate(root, plan, sha, settings, usage, identity):
    base = endpoint()
    if digest(base) != settings["endpoint"] or not os.environ.get("WORKBUDDY_JUDGE_API_KEY", "").strip():
        raise AdapterError("Office judge route changed or missing credentials", fatal=True)
    cache = JudgeCache(os.environ.get("WORKBUDDY_JUDGE_CACHE"))
    pending, results = {}, {}
    ids = plan.judges[-1].item_ids
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate Office rubric IDs")
    for index, item in enumerate(ids):
        conditions = dict(
            endpoint=settings["endpoint"],
            model=settings["config"]["model"],
            decoding=settings.get("decoding", DECODING),
            archive=settings.get("archive"),
            inputs=identity,
            item=item,
        )
        key = rubric_key(sha, plan.task_id, "office-v2", index, conditions)
        cached = cache.get(key)
        if cached is None:
            pending[item] = key
        elif not isinstance(cached, dict) or cached.get("key") != key or not isinstance(cached.get("pass"), bool):
            raise ValueError("Invalid Office cache record")
        else:
            results[item] = cached["pass"]
    if len(pending) > settings["config"]["max_calls"]:
        raise ValueError("Insufficient Office judge call budget")
    if pending:
        result = await run_official(root, plan, pending, settings["config"], usage, base)
        verdicts = result.verdicts
        returned = {v.item_id for v in verdicts}
        if len(returned) != len(verdicts) or not returned <= pending.keys():
            raise AdapterError("Mismatched Office rubric results", fatal=True)
        for verdict in verdicts:
            if verdict.metadata.get("error_type") or verdict.status.value not in ("pass", "fail"):
                continue
            key = pending[verdict.item_id]
            passed = verdict.status.value == "pass"
            cache.put(key, {"key": key, "pass": passed})
            results[verdict.item_id] = passed
        if result.metadata.get("judge_status") != "completed":
            raise AdapterError("Office rubric unavailable", fatal=True)
    if len(results) != len(ids):
        raise AdapterError("Office rubric unavailable after retries", fatal=True)
    return [results[item] for item in ids]


def judge(root, record, deadline, *, task, sha, settings, usage):
    plan, identity = prepare(root, task)

    async def run():
        calls = evaluate(root, plan, sha, settings, usage, identity)
        return await asyncio.wait_for(calls, deadline - time.monotonic())

    passed = asyncio.run(run())
    return merge(record["reward"], sum(passed), len(passed), plan.metadata["score_merge"])
