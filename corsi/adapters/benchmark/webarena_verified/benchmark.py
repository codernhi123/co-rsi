# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare explicit non-hard tasks and grade sealed browser episodes offline."""

import asyncio
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, observed_tokens, prepared_benchmark
from corsi.substrate.configuration import fields, integer, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain, ProcessRun, minimal_environment

from . import official
from .browser import Episode, validate_trace

ARTIFACT = "webarena_episode"
PROVIDER = "corsi.adapters.benchmark.webarena_verified.environment:BrowserEnvironment"
GRADER = f"webarena-verified:{official.VERSION}:shopping-admin-v4"
PREFIX = "__SHOPPING_ADMIN__"


def check_url(value, name):
    parsed = urlsplit(text(value, name))
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.netloc.endswith(":"):
        raise ValueError(f"Invalid {name}")
    if parsed.username is not None or parsed.query or parsed.fragment:
        raise ValueError(f"Invalid {name}")
    if parsed.port == 0 or any(c.isspace() or c == "\\" for c in value):
        raise ValueError(f"Invalid {name}")
    host = parsed.hostname.encode("idna").decode("ascii")
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None and parsed.port != {"http": 80, "https": 443}[parsed.scheme]:
        host += f":{parsed.port}"
    return parsed._replace(netloc=host).geturl().rstrip("/")


async def invoke(python, request, timeout):
    if timeout <= 0:
        raise TimeoutError("WebArena-Verified deadline expired")
    started = time.monotonic()
    payload = encode(request)
    timeout -= time.monotonic() - started
    if timeout <= 0:
        raise TimeoutError("WebArena-Verified deadline expired during serialization")
    process = ProcessRun()
    stdout, _ = await process.execute(
        [python, "-I", "-B", str(Path(official.__file__).resolve())],
        payload,
        cwd=Path(official.__file__).parent,
        env=minimal_environment(),
        timeout=timeout,
        output_limit=8 * 1024 * 1024,
        fail_on_output_limit=True,
    )
    if process.process.returncode or not stdout.strip():
        raise RuntimeError("Check WebArena-Verified 1.2.3, non-hard Shopping Admin IDs and evidence")
    return load_json_strict(stdout.splitlines()[-1])


def _grade_report(python, request, remaining):
    deadline = os.environ.get("CORSI_EXECUTION_DEADLINE")
    if deadline:
        worker_remaining = float(deadline) - time.time()
        if worker_remaining <= 0:
            raise AdapterError("WebArena-Verified grading deadline expired", cancelled=True)
        remaining = min(remaining, worker_remaining)
    if remaining <= 0:
        raise AdapterError("WebArena-Verified grading timed out loading evidence", retryable=True)
    # ProcessRun allows five seconds for cleanup. Leave room for that and
    # returning the receipt before the worker's hard deadline.
    budget = remaining - min(6, remaining * 0.25)
    try:
        return asyncio.run(invoke(python, request, budget))
    except TimeoutError as exc:
        # Retry only the offline grader on sealed evidence. Unconfirmed
        # cleanup raises ExecutionUncertain instead and must propagate.
        raise AdapterError("WebArena-Verified grading timed out", retryable=True) from exc


def identity(task, snapshot_id, settings):
    return dict(
        task_id=task.task_id,
        content_id=task.content_id,
        snapshot_id=snapshot_id,
        repetition=task.repetition,
        split=task.split,
        runtime=digest(encode([GRADER, settings])),
    )


def task_digest(task):
    """Bind the initial page and public prompt before resetting an external site."""
    return digest(encode(dict(task.to_record(), repetition=0, seed=None)))


def make_task(row, site_url):
    urls = row["start_urls"]
    if row["sites"] != ["shopping_admin"] or len(urls) != 1:
        raise ValueError("Only single-page Shopping Admin starts are supported")
    if urls[0] != PREFIX and not urls[0].startswith(PREFIX + "/"):
        raise ValueError("Unsupported Shopping Admin start URL")
    start = site_url + urls[0].removeprefix(PREFIX)
    return Task(
        f"webarena-verified:{row['task_id']}",
        digest(encode(row)),
        "test",
        {"prompt": row["intent"].replace(PREFIX, site_url)},
        execution_input={"environment": {"start_url": start}},
    )


def preparation(config, rows, ref):
    if [row["task_id"] for row in rows] != config["task_ids"] or ref["sha256"] != digest(encode(rows)):
        raise ValueError("WebArena-Verified selection changed")
    settings = dict(
        site_url=config["site_url"],
        reset_url=config["reset_url"],
        auth_file=config["auth_file"],
        max_steps=config["max_steps"],
    )
    settings.update(reset_snapshot=config.get("reset_snapshot"), reset_after=config.get("reset_after", False))
    tasks = [make_task(row, config["site_url"]) for row in rows]
    settings["task_digests"] = {task.task_id: task_digest(task) for task in tasks}
    return prepared_benchmark(
        tasks=tasks,
        public_artifacts=[],
        private_artifacts=[ref],
        grader_id=GRADER,
        runtime_id=digest(encode([GRADER, config, ref["sha256"]])),
        metrics=WebArenaVerifiedBenchmark.metrics,
        primary_metric="success",
        execution=dict(
            workspace=dict(kind="interactive_env", provider=PROVIDER, config=settings),
            result=dict(kind="env_artifacts", artifact_name=ARTIFACT),
        ),
        grading=dict(tasks=ref, version=official.VERSION, evaluator=official.EVALUATOR_SHA, source=official.DATA_SHA),
    )


def check_report(row, report):
    if report["task_id"] != row["task_id"] or report["revision"] != row["revision"]:
        raise ValueError("Official task mismatch")
    checks = report["checks"]
    if report["version"] != official.VERSION or report["evaluator"] != official.EVALUATOR_SHA:
        raise ValueError("Unexpected WebArena-Verified evaluator")
    if len(checks) != len(row["eval"]) or not checks:
        raise ValueError("Incomplete WebArena-Verified report")
    if any(status not in ("success", "failure", "partial_match") for status in checks):
        raise ValueError("WebArena-Verified evaluator error")
    expected = {"success": 1, "failure": 0}.get(report["status"])
    if expected is None or type(report["score"]) not in (int, float) or report["score"] != expected:
        raise ValueError("Missing or inconsistent official verdict")
    return expected


class WebArenaVerifiedBenchmark:
    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 60
    grader_id = GRADER
    metrics = {
        "success": dict(metric("Success", "Official task success", failure_score=0), zero_is_failure=True),
        "tokens": observed_tokens(),
    }

    @classmethod
    def implementation_dependencies(cls, config):
        from .environment import BrowserEnvironment

        return (official.prepare, official.evaluate, BrowserEnvironment, Episode)

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(
            config,
            {"max_steps": 40, "reset_snapshot": None, "reset_after": False},
            required=("site_url", "reset_url", "auth_file", "webarena_python", "task_ids"),
        )
        ids = options["task_ids"]
        if not isinstance(ids, list) or not ids or any(type(key) is not int or key < 0 for key in ids):
            raise ValueError("Expected explicit non-negative WebArena-Verified task IDs")
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate task IDs")
        integer(options["max_steps"], "max_steps", 1)
        if options["reset_snapshot"] is not None:
            text(options["reset_snapshot"], "reset_snapshot")
        if not isinstance(options["reset_after"], bool):
            raise ValueError("reset_after must be a boolean")
        for name in ("site_url", "reset_url"):
            options[name] = check_url(options.get(name), name)
        if urlsplit(options["site_url"]).path != "/admin":
            raise ValueError("Shopping Admin site_url must end in /admin")
        if urlsplit(options["site_url"]).netloc == urlsplit(options["reset_url"]).netloc:
            raise ValueError("Specify an independent reset service")
        for name in ("webarena_python", "auth_file"):
            options[name] = os.path.abspath(Path(base_dir) / text(options.get(name), name))
        return options

    @classmethod
    def input_resources(cls, config):
        return [
            dict(field=key, path=text(config.get(key), key), kind="file") for key in ("webarena_python", "auth_file")
        ]

    @classmethod
    def prepare(cls, config, context):
        timeout = 60 if context.deadline is None else min(60, context.deadline - time.time())
        rows = asyncio.run(invoke(config["webarena_python"], dict(task_ids=config["task_ids"]), timeout))
        ref = context.write_bytes("private/webarena-verified/tasks.json", encode(rows))
        return preparation(config, rows, ref)

    @classmethod
    def create(cls, prepared, context):
        ref = prepared["conditions"]["grading"]["tasks"]
        rows = load_json_strict(context.read_artifact(ref))
        expected = preparation(context.config, rows, ref)
        if "grading_metering" in prepared["conditions"]:
            expected["conditions"]["grading_metering"] = dict(mode="none", no_model=True)
        if any(prepared.get(key) != value for key, value in expected.items()):
            raise ValueError("WebArena-Verified tasks or conditions changed")
        return cls(context, rows, expected)

    def __init__(self, context, rows, expected):
        self.context = context
        self.settings = expected["conditions"]["execution"]["workspace"]["config"]
        self.tasks = {task["task_id"]: (task, row) for task, row in zip(expected["tasks"], rows, strict=True)}

    def _request(self, task, result):
        record, row = self.tasks[task.task_id]
        if dict(task.to_record(), repetition=0, seed=None) != record or result["status"] != "completed":
            raise ValueError("Invalid WebArena-Verified execution")
        binding = identity(task, result["snapshot_id"], self.settings)
        if any(
            name not in result or result.get(name) != binding.get(name)
            for name in ("task_id", "content_id", "repetition")
        ):
            raise ValueError("Execution identity mismatch")
        episode = load_json_strict(self.context.read_execution_artifact(result, ARTIFACT))
        if episode["identity"] != binding or episode["termination"] not in ("submitted", "limit", "ended"):
            raise ValueError("Episode mismatch")
        response = episode["response"]
        if episode["termination"] == "submitted" and not isinstance(response, dict):
            raise ValueError("Episode response mismatch")
        if episode["termination"] != "submitted" and response is not None:
            raise ValueError("Episode response mismatch")
        validate_trace(episode["har"], urlsplit(self.settings["site_url"]))
        return dict(task=row, response=response, har=episode["har"], site_url=self.settings["site_url"])

    def grade(self, task, result, *, timeout):
        if timeout <= 0:
            raise AdapterError("WebArena-Verified grading deadline expired", cancelled=True)
        started = time.monotonic()
        try:
            request = self._request(task, result)
            remaining = timeout - (time.monotonic() - started)
            report = _grade_report(self.context.config["webarena_python"], request, remaining)
            score = check_report(request["task"], report)
            evidence = dict(episode=result["result_artifacts"][ARTIFACT], report=report)
            ref = self.context.write_artifact("webarena-verified.json", encode(evidence))
        except ExecutionUncertain:
            raise
        except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
            raise AdapterError("Invalid WebArena-Verified evidence or official evaluator failed", fatal=True) from exc
        return dict(scores=dict(success=score), artifacts=[ref])
