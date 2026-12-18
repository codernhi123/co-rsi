# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for sandbox_image execution_spec, ArtifactManifest handoff, and Evaluator integration."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from corsi.adapters.targets.local import LocalTarget
from corsi.contracts.benchmark import (
    Task,
    execution_spec,
    metric,
    observed_tokens,
    prepared_benchmark,
    validate_execution_input,
)
from corsi.substrate.evaluation.bundles import ArtifactManifest
from corsi.substrate.evaluation.evaluator import Evaluator
from corsi.substrate.metering.llm_meter import UsageMeter
from corsi.substrate.storage.archive import Archive

pytestmark = pytest.mark.unit


def test_sandbox_image_execution_spec_and_input_validation() -> None:
    spec = execution_spec(
        {
            "workspace": {"kind": "sandbox_image"},
            "result": {"kind": "sandbox_artifacts"},
        }
    )
    assert spec == {
        "workspace": {"kind": "sandbox_image"},
        "result": {"kind": "sandbox_artifacts"},
    }

    with pytest.raises(ValueError, match="sandbox_artifacts"):
        execution_spec({"workspace": {"kind": "sandbox_image"}, "result": {"kind": "text"}})
    with pytest.raises(ValueError, match="sandbox_artifacts"):
        execution_spec({"workspace": {"kind": "git"}, "result": {"kind": "sandbox_artifacts"}})

    valid = {
        "workspace": {
            "image": "debian:bookworm-slim",
            "working_dir": "/workspace",
            "resources": {"cpu_cores": 2, "memory_mb": 512, "isolation_level": "runc"},
            "public_bundle": {
                "path": "preparation/public/harbor/task-1-public.tar",
                "sha256": "a" * 64,
            },
        }
    }
    parsed = validate_execution_input(spec, valid)
    assert parsed == valid["workspace"]

    # Private preparation paths are rejected on public_bundle.
    bad_private = {
        "workspace": {
            **valid["workspace"],
            "public_bundle": {
                "path": "preparation/private/harbor/secret.tar",
                "sha256": "a" * 64,
            },
        }
    }
    with pytest.raises(ValueError, match="public_bundle"):
        validate_execution_input(spec, bad_private)

    # Path traversal working_dir is rejected.
    with pytest.raises(ValueError, match="working_dir"):
        validate_execution_input(
            spec,
            {"workspace": {**valid["workspace"], "working_dir": "/workspace/../etc"}},
        )

    # LocalTarget rejects sandbox_image workspace.
    with pytest.raises(ValueError, match="LocalTarget does not support workspace kind"):
        LocalTarget.validate_execution_spec({"backend": "liteagent"}, spec)


def test_artifact_manifest_snapshot_roundtrip() -> None:
    manifest = ArtifactManifest(
        run_id="run-1",
        execution_id="exec-1",
        snapshot_id="snap-1",
        task_id="task-1",
        handoff_mode="snapshot",
        snapshot_ref="corsi-snap:snap-abcd",
        working_dir="/app",
    )
    loaded = ArtifactManifest.from_json(manifest.to_json())
    assert loaded.handoff_mode == "snapshot"
    assert loaded.snapshot_ref == "corsi-snap:snap-abcd"
    assert loaded.working_dir == "/app"


def test_evaluator_records_observed_execution_tokens_for_sandbox_artifacts(tmp_path: Path) -> None:
    spec = {
        "workspace": {"kind": "sandbox_image"},
        "result": {"kind": "sandbox_artifacts"},
    }
    task_rec = {
        "task_id": "t-1",
        "content_id": "c-1",
        "split": "val",
        "public_input": {"prompt": "solve"},
        "repetition": 0,
        "execution_input": {
            "workspace": {
                "image": "debian:bookworm-slim",
                "working_dir": "/workspace",
                "resources": {"cpu_cores": 1, "memory_mb": 512, "isolation_level": "runc"},
            }
        },
    }
    metrics = {
        "reward": metric("Reward", "Reward", failure_score=0, unit="reward", format="number"),
        "tokens": observed_tokens(),
    }
    prepared = prepared_benchmark(
        tasks=[task_rec],
        public_artifacts=[],
        private_artifacts=[],
        grader_id="sandbox-test:1",
        runtime_id="rt-1",
        metrics=metrics,
        primary_metric="reward",
        execution=spec,
        grading={},
    )
    prepared["conditions"]["grading_metering"] = {"mode": "none", "no_model": True}

    run_dir = tmp_path / "run"
    target_archive = Archive(run_dir / "target-outputs", "run-1")
    raw_ref = target_archive.write_artifact("manifest.json", b'{"task_id": "t-1"}')
    manifest_ref = dict(raw_ref, path=f"target-outputs/{raw_ref['path']}")

    grade_archive = Archive(run_dir / "grading-evidence", "run-1")
    g_raw = grade_archive.write_artifact("grade.json", b'{"score": 1.0}')
    grade_ref = dict(g_raw, path=f"grading-evidence/{g_raw['path']}")

    class _Target:
        metering = "external"
        execution_timeout = 30.0
        retry_safe = True

        def execute(self, snapshot_id: str, task: Task, *, timeout: float) -> dict[str, Any]:
            del timeout
            return {
                "status": "completed",
                "output": {"snapshot_id": snapshot_id, "task_id": task.task_id},
                "elapsed": 0.5,
                "artifacts": [manifest_ref],
                "result_artifacts": {"sandbox_manifest": manifest_ref},
                "token_usage": {
                    "provider": "openai-compatible",
                    "model": "DeepSeek-V4.1-Flash-1214",
                    "complete": True,
                    "granularity": "aggregate",
                    "call_count": 2,
                    "usage": {"input_tokens": 300, "output_tokens": 120},
                },
            }

    class _Benchmark:
        metering = "none"
        grading_timeout = 30.0

        def grade(self, task: Task, result: dict[str, Any], *, timeout: float) -> dict[str, Any]:
            del task, timeout
            assert "sandbox_manifest" in result["result_artifacts"]
            return {"scores": {"reward": 1.0}, "artifacts": [grade_ref]}

    events: list[dict[str, Any]] = []
    main_archive = Archive(run_dir, "run-1")

    def _save(fact: dict[str, Any]) -> None:
        events.append(fact)

    _save.archive = main_archive  # type: ignore[attr-defined]
    usage_meter = UsageMeter("run-1", _save)

    evaluator = Evaluator(
        [Task(**task_rec)],
        _Target(),
        _Benchmark(),
        _save,
        prepared=prepared,
        usage_meter=usage_meter,
    )
    report = evaluator.evaluate(
        run_id="run-1",
        snapshot_id="snap-1",
        split="val",
        evaluation_id="eval-1",
    )
    assert report["metrics"]["reward"] == 1.0
    assert report["metrics"]["tokens"] == 420
    summary = usage_meter.summary()
    assert summary["known_tokens"] == 420
    assert summary["known_calls"] == 2
