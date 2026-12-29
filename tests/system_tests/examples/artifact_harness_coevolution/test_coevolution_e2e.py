# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline replay E2E test for the lightweight Artifact x Harness co-evolution example."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT

SCENARIO = PROJECT / "examples" / "artifact_harness_coevolution"

pytestmark = [
    pytest.mark.unit,
    pytest.mark.usefixtures("local_component_checks"),
    pytest.mark.replay_e2e,
]

_STAGE1_PIPELINE = '''# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage-1 optimized summarizer: streaming input with single-pass dict grouping."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable


def summarize_logs(lines: Iterable[str]) -> dict:
    totals: dict[str, int] = defaultdict(int)
    errors: dict[str, int] = defaultdict(int)
    latencies: dict[str, list[int]] = defaultdict(list)
    total_lines = 0
    error_lines = 0
    for line in lines:
        level_match = re.search(r"level=([A-Z]+)", line)
        service_match = re.search(r"service=([a-z0-9_-]+)", line)
        latency_match = re.search(r"latency_ms=(\\d+)", line)
        if not (level_match and service_match and latency_match):
            continue
        level = level_match.group(1)
        service = service_match.group(1)
        latency = int(latency_match.group(1))
        total_lines += 1
        totals[service] += 1
        if level == "ERROR":
            error_lines += 1
            errors[service] += 1
        latencies[service].append(latency)

    services: dict[str, dict[str, int]] = {}
    for name in sorted(totals):
        ordered = sorted(latencies[name])
        p95 = ordered[min(len(ordered) - 1, (95 * len(ordered) - 1) // 100)]
        services[name] = {"total": totals[name], "errors": errors[name], "p95_latency_ms": p95}
    slowest = sorted(services, key=lambda name: (-services[name]["p95_latency_ms"], name))[:3]
    return {
        "total_lines": total_lines,
        "error_lines": error_lines,
        "services": services,
        "slowest_services": slowest,
    }
'''

_STAGE2_PIPELINE = '''# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage-2 optimized summarizer guided by evolved playbook: compiled regex + latency histogram."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable

_LINE_RE = re.compile(r"level=([A-Z]+)\\s+service=([a-z0-9_-]+)\\s+latency_ms=(\\d+)")


def _p95_from_hist(hist: dict[int, int], total: int) -> int:
    target = min(total - 1, (95 * total - 1) // 100)
    seen = 0
    for latency in sorted(hist):
        seen += hist[latency]
        if seen > target:
            return latency
    return 0


def summarize_logs(lines: Iterable[str]) -> dict:
    totals: dict[str, int] = defaultdict(int)
    errors: dict[str, int] = defaultdict(int)
    hists: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    total_lines = 0
    error_lines = 0
    for line in lines:
        match = _LINE_RE.search(line)
        if not match:
            continue
        level, service, latency = match.group(1), match.group(2), int(match.group(3))
        total_lines += 1
        totals[service] += 1
        if level == "ERROR":
            error_lines += 1
            errors[service] += 1
        hists[service][latency] += 1

    services: dict[str, dict[str, int]] = {}
    for name in sorted(totals):
        services[name] = {
            "total": totals[name],
            "errors": errors[name],
            "p95_latency_ms": _p95_from_hist(hists[name], totals[name]),
        }
    slowest = sorted(services, key=lambda name: (-services[name]["p95_latency_ms"], name))[:3]
    return {
        "total_lines": total_lines,
        "error_lines": error_lines,
        "services": services,
        "slowest_services": slowest,
    }
'''

_PLAYBOOK_V1 = """# Artifact Optimization Playbook

## Workflow

1. Profile memory (`peak_kb`) and latency (`elapsed_ms`) before editing `src/pipeline.py`.
2. Stream inputs in a single pass rather than materializing intermediate lists.

## Histogram Strategy

- Pre-compile a single combined regex outside `summarize_logs` instead of calling `re.search` three times per line.
- Aggregate bounded integer latencies in per-service frequency histograms instead of storing every value.

## Checklist

- Keep `summarize_logs(lines)` exact and standard-library only.
"""

_PLAYBOOK_V2 = """# Artifact Optimization Playbook

## Workflow

1. Verify `correctness == 1.0` after every optimization pass.
2. Prefer O(U) latency histograms over O(N) raw latency arrays.

## Verified Lessons

- Pre-compiled single-regex parsing + per-service latency histograms cut both `peak_kb` and `elapsed_ms`.

## Checklist

- Keep `summarize_logs(lines)` strictly compatible with the reference oracle.
"""


class _Usage:
    @staticmethod
    def model_dump(**kwargs):
        del kwargs
        return dict(input_tokens=60, output_tokens=40)


class OfflineCoevolutionWorker:
    """Deterministic offline worker exercising both stage_artifact and stage_harness."""

    metering = "external"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        return fields(config, {})

    async def invoke(self, *, messages):
        data = json.loads(messages[-1]["content"])
        if "objective" not in data:
            items = data.get("rollout", {}).get("items", [])
            task_ids = [item["task_id"] for item in items[:1]] or ["train-small"]
            response = dict(
                summary="Eliminate redundant copies and per-line regex overhead.",
                findings=[
                    dict(
                        observation="Baseline materializes full log copies and rescans per service.",
                        hypothesis="Stream lines and aggregate latencies compactly.",
                        task_ids=task_ids,
                        paths=["src/pipeline.py"],
                        components=["artifact"],
                        insufficient_evidence="",
                    )
                ],
            )
            return SimpleNamespace(content=json.dumps(response), usage_metadata=_Usage(), response_model="offline")

        files = {entry["path"]: entry for entry in data.get("files", [])}
        playbook_entry = files.get("agent_harness/playbook.md", {})
        pipeline_entry = files.get("src/pipeline.py", {})
        playbook = playbook_entry.get("content", "")
        if playbook_entry.get("access") == "editable":
            assert pipeline_entry.get("access") == "readonly"
            new_doc = _PLAYBOOK_V2 if "## Histogram Strategy" in playbook else _PLAYBOOK_V1
            response = dict(operations=[dict(op="write", path="agent_harness/playbook.md", content=new_doc)])
        else:
            assert pipeline_entry.get("access") == "editable"
            assert playbook_entry.get("access") == "readonly"
            # Round 2 artifact stage observes the handed-off playbook update from Round 1 harness stage.
            new_code = _STAGE2_PIPELINE if "## Histogram Strategy" in playbook else _STAGE1_PIPELINE
            response = dict(operations=[dict(op="write", path="src/pipeline.py", content=new_code)])
        return SimpleNamespace(content=json.dumps(response), usage_metadata=_Usage(), response_model="offline")


def _val_metrics(node: dict) -> dict:
    return next(ev for ev in node["evaluations"] if ev["conditions"]["split"] == "val")["metrics"]


def test_coevolution_two_rounds_end_to_end(tmp_path):
    raw = yaml.safe_load((SCENARIO / "coevolution.yaml").read_text(encoding="utf-8"))
    # Allow wider wall-clock jitter on unchanged pipeline under parallel xdist load.
    raw["orchestrator"]["config"]["stages"][1]["operators"]["gate"]["config"]["relative_tolerance"] = 0.35
    raw["worker"] = dict(
        client=dict(
            module="tests.system_tests.examples.artifact_harness_coevolution.test_coevolution_e2e",
            name="OfflineCoevolutionWorker",
        ),
        provider="test",
        model_name="offline",
    )
    recipe = normalize_recipe(raw, base_dir=SCENARIO)

    with create_run(recipe, run_dir=tmp_path / "run") as run:
        result = run.run()
        candidates = run.candidates()

    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "coevolution-e2e"), create=False)
    final_snapshot = store.load(result["selected_version"])

    promoted = [node for node in candidates if node["status"] == "promoted"]
    # Four promoted steps: R1 artifact -> R1 harness -> R2 artifact -> R2 harness.
    assert len(promoted) == 4

    root_val = _val_metrics(candidates[0])
    round1_val = _val_metrics(promoted[0])
    final_val = _val_metrics(next(node for node in candidates if node["snapshot_id"] == result["selected_version"]))

    assert final_val["correctness"] == 1.0
    assert final_val["score"] > round1_val["score"] > root_val["score"]
    assert round1_val["peak_kb"] < root_val["peak_kb"]
    assert final_val["peak_kb"] < root_val["peak_kb"]
    assert final_val["elapsed_ms"] < round1_val["elapsed_ms"]

    # Confirm Round-2 artifact stage received the evolved playbook and produced the histogram pipeline,
    # and Round-2 harness stage persisted the distilled lessons in the latest promoted snapshot.
    assert b"_p95_from_hist" in final_snapshot.files["src/pipeline.py"].content
    latest_snapshot = store.load(promoted[-1]["snapshot_id"])
    assert b"_p95_from_hist" in latest_snapshot.files["src/pipeline.py"].content
    assert b"## Verified Lessons" in latest_snapshot.files["agent_harness/playbook.md"].content

    with resume_run(tmp_path / "run") as resumed:
        assert resumed.run() == result
