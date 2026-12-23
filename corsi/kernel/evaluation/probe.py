# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Worker mailbox and scheduler-owned service for synchronous Train probes."""

import hashlib
import json
import time
from pathlib import Path

from corsi.contracts.validation import InvalidEvaluationResult, validate_probe_request
from corsi.kernel.dispatch.worker import publish, read
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.substrate.metering.llm_meter import BudgetExhausted


class WorkerProbe:
    def __init__(self, directory, deadline):
        self.directory = Path(directory) / "probe"
        self.directory.mkdir(exist_ok=True)
        self.deadline = deadline

    def run(self, snapshot_id, task_ids):
        invalid = "Probe expects a snapshot and a nonempty task tuple"
        if not isinstance(snapshot_id, str) or not isinstance(task_ids, tuple) or not task_ids:
            raise ValueError(invalid)
        if any(not isinstance(task_id, str) for task_id in task_ids):
            raise ValueError(invalid)
        request = dict(snapshot_id=snapshot_id, task_ids=sorted(task_ids))
        token = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        path = self.directory / f"{token}.request.json"
        response = self.directory / f"{token}.response.json"
        if not path.exists():
            publish(path, request)
        while not response.exists():
            if time.time() >= self.deadline:
                raise TimeoutError("Train probe stage deadline expired")
            time.sleep(0.02)
        value = read(response)
        if value["status"] != "completed":
            raise InvalidEvaluationResult(value["reason"])
        return value["report"]


class ProbeService:
    def __init__(self, kernel, attempt, parent_id, candidate_id, deadline):
        self.kernel, self.attempt = kernel, attempt
        self.parent_id, self.candidate_id, self.deadline = parent_id, candidate_id, deadline

    def __call__(self, directory):
        for path in sorted((directory / "probe").glob("*.request.json")):
            response = path.with_name(path.name.replace(".request.json", ".response.json"))
            if response.exists():
                continue
            request = read(path)
            try:
                self._validate(request)
            except (ValueError, TypeError, KeyError) as exc:
                publish(response, dict(status="failed", reason=f"Invalid probe request: {exc}"))
                continue
            request["task_ids"] = sorted(request["task_ids"])
            token = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
            key = f"{self.attempt}:probe:{token}"
            saved = self.kernel.journal.get(key)
            if saved is None:
                stop = self.kernel.stop_reason()
                if stop:
                    raise BudgetExhausted(stop)
                if time.time() >= self.deadline:
                    raise InvalidEvaluationResult("Train probe stage deadline expired")
                report = self.kernel.evaluate(
                    key,
                    request["snapshot_id"],
                    "train",
                    self.attempt,
                    tuple(request["task_ids"]),
                    deadline=self.deadline,
                )
                saved = self.kernel.journal.put(key, dict(status="completed", report=operator_feedback(report)))
                self.kernel.checkpoint("probe:saved")
            publish(response, saved)

    def _validate(self, request):
        invalid = "Invalid probe request fields"
        if not isinstance(request, dict) or set(request) != {"snapshot_id", "task_ids"}:
            raise ValueError(invalid)
        if not isinstance(request["task_ids"], list) or not request["task_ids"]:
            raise ValueError(invalid)
        validate_probe_request(
            request["snapshot_id"],
            tuple(request["task_ids"]),
            allowed_snapshot_ids=(self.parent_id, self.candidate_id),
            train_task_ids=tuple(task.task_id for task in self.kernel.tasks if task.split == "train"),
        )
