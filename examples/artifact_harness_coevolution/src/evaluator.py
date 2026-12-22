# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure-stdlib Target and Benchmark for the Artifact x Harness co-evolution example.

Runs ``src/pipeline.py`` from the candidate snapshot inside a clean Python subprocess,
measuring exact correctness alongside ``tracemalloc`` peak memory and wall-clock latency.
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import asdict

from corsi.adapters.benchmarks.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

_SERVICES = ("auth", "billing", "catalog", "gateway", "ingest", "search", "storage", "worker")
_LEVELS = ("INFO", "INFO", "INFO", "WARN", "ERROR")
_MESSAGES = ("ok", "cache_hit", "retry", "slow_query", "timeout", "upstream_502")

_SPLITS = (
    ("train", "train-small", 101, 2400),
    ("train", "train-burst", 102, 3200),
    ("val", "val-steady", 201, 3000),
    ("val", "val-skewed", 202, 3600),
    ("test", "test-mixed", 301, 3200),
    ("test", "test-heavy", 302, 4000),
)

_SUBPROCESS_RUNNER = r"""
import json, random, sys, time, tracemalloc

payload = json.loads(sys.stdin.read())
code = payload["code"]
seed = payload["seed"]
count = payload["count"]
services = payload["services"]
levels = payload["levels"]
messages = payload["messages"]

def iter_records():
    rng = random.Random(seed)
    for idx in range(count):
        svc = services[rng.randrange(len(services))]
        lvl = levels[rng.randrange(len(levels))]
        base = 10 + (idx % 7) * 5 + rng.randrange(1, 120)
        if lvl == "ERROR":
            base += rng.randrange(80, 260)
        msg = messages[rng.randrange(len(messages))]
        yield f"2026-01-01T00:{idx % 60:02d}:{idx % 60:02d}Z level={lvl} service={svc} latency_ms={base} msg={msg}"
        if idx % 97 == 0:
            yield ""

namespace = {}
exec(compile(code, "src/pipeline.py", "exec"), namespace)
fn = namespace.get("summarize_logs")
if not callable(fn):
    raise RuntimeError("src/pipeline.py must define callable summarize_logs(lines)")

tracemalloc.start()
started = time.perf_counter()
summary = fn(iter_records())
elapsed_ms = (time.perf_counter() - started) * 1000.0
_, peak_bytes = tracemalloc.get_traced_memory()
tracemalloc.stop()

sys.stdout.write(json.dumps({
    "summary": summary,
    "peak_kb": round(peak_bytes / 1024.0, 3),
    "elapsed_ms": round(elapsed_ms, 3),
}, sort_keys=True))
"""


def iter_records(seed: int, count: int) -> Iterator[str]:
    """Deterministically generate synthetic structured log lines."""
    rng = random.Random(seed)
    for idx in range(count):
        svc = _SERVICES[rng.randrange(len(_SERVICES))]
        lvl = _LEVELS[rng.randrange(len(_LEVELS))]
        base = 10 + (idx % 7) * 5 + rng.randrange(1, 120)
        if lvl == "ERROR":
            base += rng.randrange(80, 260)
        msg = _MESSAGES[rng.randrange(len(_MESSAGES))]
        yield f"2026-01-01T00:{idx % 60:02d}:{idx % 60:02d}Z level={lvl} service={svc} latency_ms={base} msg={msg}"
        if idx % 97 == 0:
            yield ""


def reference_summary(seed: int, count: int) -> dict:
    """Exact reference oracle for ``summarize_logs``."""
    totals: dict[str, int] = defaultdict(int)
    errors: dict[str, int] = defaultdict(int)
    latencies: dict[str, list[int]] = defaultdict(list)
    total_lines = 0
    error_lines = 0
    for raw in iter_records(seed, count):
        line = raw.strip()
        if not line:
            continue
        parts = {}
        for token in line.split()[1:]:
            key, sep, value = token.partition("=")
            if sep:
                parts[key] = value
        level = parts.get("level")
        service = parts.get("service")
        latency = parts.get("latency_ms")
        if not (level and service and latency and latency.isdigit()):
            continue
        total_lines += 1
        totals[service] += 1
        if level == "ERROR":
            error_lines += 1
            errors[service] += 1
        latencies[service].append(int(latency))

    services: dict[str, dict[str, int]] = {}
    for name in sorted(totals):
        ordered = sorted(latencies[name])
        p95 = ordered[min(len(ordered) - 1, (95 * len(ordered) - 1) // 100)]
        services[name] = {
            "total": totals[name],
            "errors": errors[name],
            "p95_latency_ms": p95,
        }
    slowest = sorted(services, key=lambda name: (-services[name]["p95_latency_ms"], name))[:3]
    return {
        "total_lines": total_lines,
        "error_lines": error_lines,
        "services": services,
        "slowest_services": slowest,
    }


def _load_snapshot_files(directory: str, snapshot_id: str) -> dict[str, bytes]:
    store = SnapshotStore(directory, FileRules(lambda _: True, "coevolution-example"), create=False)
    return {path: stored.content for path, stored in store.load(snapshot_id).files.items()}


class PipelineTarget:
    """Execute ``src/pipeline.py`` from a stored workspace snapshot in an isolated subprocess."""

    metering = "none"
    no_model = True
    execution_timeout = 30
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        result = fields(config, {"entry": "src/pipeline.py"})
        text(result["entry"], "entry")
        return result

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(runtime["directory"], **config)

    def __init__(self, directory: str, entry: str = "src/pipeline.py"):
        self.directory = directory
        self.entry = entry

    def execute(self, snapshot_id, task, *, timeout):
        started = time.perf_counter()
        try:
            files = _load_snapshot_files(self.directory, snapshot_id)
            raw_code = files.get(self.entry)
            if raw_code is None:
                raise FileNotFoundError(f"snapshot lacks {self.entry}")
            code = raw_code.decode("utf-8")
        except Exception as exc:  # noqa: BLE001 - reported as a failed execution
            return dict(
                status="failed",
                output=None,
                elapsed=time.perf_counter() - started,
                reason=f"{type(exc).__name__}: {exc}",
            )

        spec = task.public_input
        payload = json.dumps(
            {
                "code": code,
                "seed": int(spec["seed"]),
                "count": int(spec["count"]),
                "services": list(_SERVICES),
                "levels": list(_LEVELS),
                "messages": list(_MESSAGES),
            }
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", _SUBPROCESS_RUNNER],
                input=payload,
                capture_output=True,
                text=True,
                timeout=max(1.0, float(timeout)),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return dict(
                status="failed",
                output=None,
                elapsed=time.perf_counter() - started,
                reason=f"timeout after {timeout}s",
            )
        elapsed = time.perf_counter() - started
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "subprocess failed").strip()
            return dict(status="failed", output=None, elapsed=elapsed, reason=err[:800])
        try:
            measured = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            return dict(status="failed", output=None, elapsed=elapsed, reason=f"invalid output JSON: {exc}")
        return dict(status="completed", output=measured, elapsed=elapsed)


class PipelineBenchmark:
    """Deterministic correctness + memory + latency benchmark for ``summarize_logs``."""

    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 10
    grader_id = "artifact-harness-coevolution:log-pipeline:v1"
    metrics = {
        "score": metric(
            "Score",
            "Bounded efficiency score (0 when incorrect; higher means lower peak memory and faster runtime).",
            failure_score=0.0,
            direction="maximize",
        ),
        "correctness": dict(
            metric("Correctness", "Exact schema and value match against the reference oracle.", failure_score=0.0),
            zero_is_failure=True,
        ),
        "peak_kb": metric(
            "Peak Memory",
            "tracemalloc peak memory during summarize_logs.",
            failure_score=0.0,
            unit="KiB",
            direction="minimize",
        ),
        "elapsed_ms": metric(
            "Elapsed Time",
            "Wall-clock runtime of summarize_logs.",
            failure_score=0.0,
            unit="ms",
            direction="minimize",
        ),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        del base_dir
        result = fields(config, {"ref_kb": 1500.0, "ref_ms": 25.0, "scale": 1})
        number(result["ref_kb"], "ref_kb")
        number(result["ref_ms"], "ref_ms")
        integer(result["scale"], "scale", 1)
        if float(result["ref_kb"]) <= 0 or float(result["ref_ms"]) <= 0:
            raise ValueError("ref_kb and ref_ms must be positive")
        return result

    @classmethod
    def input_resources(cls, config):
        del config
        return []

    @classmethod
    def prepare(cls, config, context):
        scale = int(config["scale"])
        tasks = []
        references = {}
        for split, task_id, seed, base_count in _SPLITS:
            count = base_count * scale
            public = dict(seed=seed, count=count, workload=task_id)
            content_id = digest(encode(public))
            task = Task(task_id, content_id, split, public)
            tasks.append(asdict(task))
            references[task_id] = dict(
                content_id=content_id,
                split=split,
                expected=reference_summary(seed, count),
            )
        private = context.write_json("private/log-pipeline-references.json", references)
        runtime_id = digest(
            encode(
                dict(
                    tasks=tasks,
                    references_sha256=private["sha256"],
                    ref_kb=config["ref_kb"],
                    ref_ms=config["ref_ms"],
                )
            )
        )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[private],
            grader_id=cls.grader_id,
            runtime_id=runtime_id,
            metrics=cls.metrics,
            primary_metric="score",
            execution={},
            grading=dict(
                references=private,
                ref_kb=float(config["ref_kb"]),
                ref_ms=float(config["ref_ms"]),
            ),
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        if conditions["grader_id"] != cls.grader_id:
            raise ValueError("Benchmark grading conditions changed")
        grading = conditions["grading"]
        references = grading["references"]
        if references not in prepared["private_artifacts"]:
            raise ValueError("References must be a declared private artifact")
        return cls(context, references, float(grading["ref_kb"]), float(grading["ref_ms"]))

    def __init__(self, context, references, ref_kb: float, ref_ms: float):
        self.context = context
        self.references = references
        self.ref_kb = ref_kb
        self.ref_ms = ref_ms

    def grade(self, task, result, *, timeout):
        del timeout
        try:
            references = load_json_strict(self.context.read_artifact(self.references))
        except (OSError, ValueError) as exc:
            raise AdapterError(f"Private grading artifact invalid: {exc}", fatal=True) from exc
        reference = references.get(task.task_id)
        if reference is None or reference["content_id"] != task.content_id or reference["split"] != task.split:
            raise AdapterError("Grading task identity mismatch", fatal=True)

        payload = result.get("payload")
        if result.get("status") != "completed" or not isinstance(payload, dict):
            return dict(
                scores=dict(score=0.0, correctness=0.0, peak_kb=0.0, elapsed_ms=0.0),
                artifacts=[],
            )

        peak_kb = max(0.0, float(payload.get("peak_kb", 0.0)))
        elapsed_ms = max(0.0, float(payload.get("elapsed_ms", 0.0)))
        is_exact = payload.get("summary") == reference["expected"]
        correctness = 1.0 if is_exact else 0.0
        if correctness < 1.0:
            score = 0.0
        else:
            cost = 0.6 * (peak_kb / self.ref_kb) + 0.4 * (elapsed_ms / self.ref_ms)
            score = round(1.0 / (1.0 + cost), 6)
        return dict(
            scores=dict(
                score=score,
                correctness=correctness,
                peak_kb=round(peak_kb, 3),
                elapsed_ms=round(elapsed_ms, 3),
            ),
            artifacts=[],
        )
