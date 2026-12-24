# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline receipt-signing Native Benchmark & Target fixture for Hybrid Co-Play E2E tests."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

GRADER = "strict-receipt-tau-fixture:v1"
TASK_SPECS = (
    ("airline-train-easy", "train", "airline"),
    ("airline-train-hard", "train", "airline"),
    ("airline-val-1", "val", "airline"),
    ("retail-val-2", "val", "retail"),
    ("airline-test-1", "test", "airline"),
)


class StrictReceiptNativeBenchmark:
    """Native binary benchmark enforcing strict `content_id` receipt matching like TauBench/Harbor."""

    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 10
    grader_id = GRADER
    metrics = {
        "reward": dict(
            metric("Official binary reward", "Strict binary official pass", failure_score=0),
            zero_is_failure=True,
        ),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        _ = base_dir
        return fields(config, {"hard_only_val": True})

    @staticmethod
    def input_resources(config):
        _ = config
        return []

    @classmethod
    def prepare(cls, config, context):
        tasks = []
        index = {}
        for tid, split, domain in TASK_SPECS:
            if not config.get("hard_only_val", True) and split == "val":
                pass
            pub = {"domain": domain, "mode": "text"}
            cid = digest(encode([GRADER, pub, tid, split]))
            tasks.append(Task(tid, cid, split, pub).to_record())
            index[tid] = [cid, split, pub]
        ref = context.write_json("private/strict-index.json", index)
        execution = {"grader_id": GRADER, "domains": ["airline", "retail"], "mode": "text"}
        return prepared_benchmark(
            tasks=tasks,
            private_artifacts=[ref],
            public_artifacts=[],
            grader_id=GRADER,
            runtime_id=digest(encode([GRADER, ref.get("sha256")])),
            metrics=cls.metrics,
            primary_metric="reward",
            execution=execution,
            grading={"index": ref},
        )

    @classmethod
    def create(cls, prepared, context):
        grading = prepared["conditions"]["grading"]
        return cls(context, grading["index"])

    def __init__(self, context, ref):
        self.context = context
        self.ref = ref

    def grade(self, task, result, *, timeout):
        _ = timeout
        index = load_json_strict(self.context.read_artifact(self.ref))
        if index.get(task.task_id) != [task.content_id, task.split, task.public_input]:
            raise AdapterError("Native task content_id mismatch", fatal=True)
        if result.get("content_id") != task.content_id:
            raise AdapterError("Execution content_id mismatch", fatal=True)
        receipt = load_json_strict(self.context.read_execution_artifact(result, "strict_receipt"))
        expected_id = {
            "task_id": task.task_id,
            "content_id": task.content_id,
            "snapshot_id": result.get("snapshot_id"),
            "repetition": task.repetition,
        }
        if receipt.get("identity") != expected_id:
            raise AdapterError("Signed receipt content_id mismatch", fatal=True)
        return {"scores": {"reward": float(receipt.get("reward", 0.0))}, "artifacts": []}


class StrictReceiptTarget:
    """Offline Target signing `task.content_id` into receipts and exporting JSON state + dialogue events."""

    metering = "none"
    no_model = True
    retry_safe = True
    execution_timeout = 10

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        _ = base_dir
        return fields(config, {"run_official_eval": True})

    @classmethod
    def from_runtime(cls, config, runtime):
        cond = runtime.get("conditions") or {}
        if cond.get("grader_id") != GRADER:
            raise ValueError("Target requires matching native execution conditions")
        return cls(Path(runtime["directory"]), runtime["run_id"], config)

    def __init__(self, directory: Path, run_id: str, config: dict):
        self.directory = directory
        self.run_id = run_id
        self.config = config

    def execute(self, snapshot_id, task, *, timeout):
        _ = timeout
        pub = task.public_input
        expected_cid = digest(encode([GRADER, pub, task.task_id, task.split]))
        if task.content_id != expected_cid:
            raise AdapterError("Target detected mutated task.content_id", fatal=True)

        files = (
            SnapshotStore(
                self.directory,
                FileRules(lambda _: True, "hybrid-e2e"),
                create=False,
            )
            .load(snapshot_id)
            .files
        )
        improved = b"optimized" in files["solver.py"].content

        # Simulate:
        # - `airline-train-easy` already gets official=1.0 even on root (while over-strict check will fail!)
        # - Hard val tasks stay official=0.0 on 1st step (0 == 0 plateau on binary official!),
        #   but `improved` fixes user confirmation & target mutation (self-supervised stepping stone 0 -> 1!)
        is_easy_train = task.task_id == "airline-train-easy"
        official_reward = 1.0 if is_easy_train else 0.0

        before_state = {
            "reservations": {"R1": {"status": "booked"}, "R2": {"status": "booked"}},
            "users": {"U1": {"tier": "gold"}},
        }
        if improved or is_easy_train:
            after_state = {
                "reservations": {"R1": {"status": "cancelled"}, "R2": {"status": "booked"}},
                "users": {"U1": {"tier": "gold"}},
            }
            events = [
                {"role": "user", "content": "Please cancel R1."},
                {"role": "assistant", "content": "Fee is $20 for R1. Please confirm."},
                {"role": "user", "content": "Yes, confirmed, go ahead."},
                {"role": "assistant", "tool_calls": [{"name": "cancel_reservation", "arguments": {"id": "R1"}}]},
            ]
        else:
            # Root policy skips user confirmation before calling cancel_reservation!
            after_state = {
                "reservations": {"R1": {"status": "cancelled"}, "R2": {"status": "booked"}},
                "users": {"U1": {"tier": "gold"}},
            }
            events = [
                {"role": "user", "content": "Okay, can you cancel R1?"},
                {"role": "assistant", "tool_calls": [{"name": "cancel_reservation", "arguments": {"id": "R1"}}]},
            ]

        archive = Archive(self.directory / "target-outputs", self.run_id)
        uid = uuid.uuid4().hex
        artifacts = []
        result_artifacts = {}

        if self.config.get("run_official_eval", True):
            receipt = {
                "identity": {
                    "task_id": task.task_id,
                    "content_id": task.content_id,
                    "snapshot_id": snapshot_id,
                    "repetition": task.repetition,
                },
                "reward": official_reward,
            }
            r_ref = archive.write_artifact(f"fixture/{uid}-receipt.json", encode(receipt))
            r_ref = dict(r_ref, path=f"target-outputs/{r_ref.get('path')}")
            artifacts.append(r_ref)
            result_artifacts["strict_receipt"] = r_ref

        for key, obj in (
            ("tau_before_state", before_state),
            ("tau_after_state", after_state),
            ("tau_events", events),
        ):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            ref = archive.write_artifact(f"fixture/{uid}-{key}.json", raw)
            ref = dict(ref, path=f"target-outputs/{ref.get('path')}")
            artifacts.append(ref)
            result_artifacts[key] = ref

        return {
            "status": "completed",
            "output": {"domain": pub.get("domain")},
            "answer": "short valid reply",
            "trace": events,
            "artifacts": artifacts,
            "result_artifacts": result_artifacts,
            "elapsed": 0.01,
        }
