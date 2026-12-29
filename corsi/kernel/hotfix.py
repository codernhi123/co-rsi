# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Round-pinned component revisions; committed calls keep their original identity."""

import copy
import hashlib
import json
from decimal import Decimal
from pathlib import Path

from filelock import FileLock

from corsi.kernel.dispatch.worker import encode
from corsi.substrate.storage._archive_storage import read_regular


def control_directory(directory):
    return Path(directory) / "hotfix"


def requests(directory):
    root = control_directory(directory)
    if not root.exists():
        return []
    result = []
    for index, path in enumerate(sorted(root.glob("request-*.json")), 1):
        value = json.loads(read_regular(root, path.name))
        if value.get("revision") != index:
            raise ValueError("Hotfix revision sequence is incomplete")
        result.append(value)
    return result


def state_binding(binding, directory, revision):
    """Isolate bundled persistent resources without classifying operator state."""
    if isinstance(binding, list):
        return [state_binding(item, Path(directory) / str(idx), revision) for idx, item in enumerate(binding)]
    result = copy.deepcopy(binding)
    if not revision:
        return result
    config = result.setdefault("config", {})
    session = config.get("session")
    if isinstance(session, dict) and session.get("enabled") is True:
        session["directory"] = str(Path(directory) / "session")
        session["scope_id"] = hashlib.sha256(str(directory).encode()).hexdigest()
    return result


class RoundConfiguration:
    def __init__(self, kernel):
        self.kernel = kernel
        self.base_config = copy.deepcopy(kernel.config)
        self.base_operators = copy.deepcopy(kernel.operators)
        self.base_model = copy.deepcopy(kernel.model)
        self.workers = {}
        self.components = {}
        self.steps = {}
        self.current = None
        self.attempt_limit_override = None

    def prepare_run(self):
        # Direct Kernel callers may finish wiring capabilities after construction.
        # Capture them before first execution, but never capture an applied overlay.
        if self.current is None:
            self.base_config = copy.deepcopy(self.kernel.config)
            self.base_operators = copy.deepcopy(self.kernel.operators)
            self.base_model = copy.deepcopy(self.kernel.model)
        self.reset()

    def reset(self):
        self.kernel.config = copy.deepcopy(self.base_config)
        self.kernel.operators = copy.deepcopy(self.base_operators)
        self.kernel.model = copy.deepcopy(self.base_model)
        self.workers, self.components, self.steps = {}, {}, {}
        self.current = None
        self.attempt_limit_override = None
        self._meter()

    def _meter(self):
        kernel = self.kernel
        if kernel.meter is not None:
            budget = kernel.config["budget"]
            kernel.meter.token_limit = budget["token_limit"]
            value = budget["cost_limit"]
            kernel.meter.cost_limit = Decimal(str(value)) if value is not None else None

    def begin(self, method, index, *, limit="run", divisor=1, check_limit=False):
        """Pin before any call/stop check; replay never reads a newer request."""
        kernel = self.kernel
        key = f"hotfix:round:{method}:{index}"
        saved = kernel.journal.get(key)
        if saved is None:
            root = control_directory(kernel.archive.directory)
            root.mkdir(exist_ok=True)
            with FileLock(root / "control.lock"):
                selected = requests(kernel.archive.directory)
                # Older archives may already contain a partially executed round
                # without a pin. It must finish under its original configuration.
                prefix = f"attempt-{index}"

                def belongs(record):
                    event = record["event"]
                    attempt = event["attempt_id"]
                    if method == "rrsi":
                        count = self.base_config.get("search", {}).get("candidates_per_round", divisor)
                        return event.get("metadata", {}).get("round") == index + 1 or (
                            attempt.startswith("attempt-")
                            and attempt[8:].isdigit()
                            and int(attempt[8:]) // count == index
                        )
                    return attempt == prefix or attempt.startswith(prefix + "-")

                if any(belongs(event) for event in kernel.archive.query(kind="attempt_started")):
                    selected = []
                if check_limit:
                    maximum = self.base_config["max_attempts"] // divisor if limit == "run" else limit
                    for request in selected:
                        loop = request["changes"].get("loop", {})
                        if "max_attempts" in loop:
                            maximum = loop["max_attempts"] // divisor
                    if maximum is not None and index >= maximum:
                        return False
                saved = kernel.journal.put(key, dict(requests=selected))
        self._restore(saved["requests"], index)
        self.current = (method, index)
        return True

    def _restore(self, revisions, index):
        kernel = self.kernel
        self.reset()
        for request in revisions:
            revision = request["revision"]
            payload = request["changes"]
            if "shared_worker" in payload:
                kernel.model = copy.deepcopy(payload["shared_worker"])
            for role, binding in payload.get("operators", {}).items():
                kernel.operators[role] = copy.deepcopy(binding)
                self.components[role] = revision
            for role, worker in payload.get("workers", {}).items():
                self.workers[role] = copy.deepcopy(worker)
                self.components[role] = revision
            kernel.config.update(copy.deepcopy(payload.get("loop", {})))
            if "max_attempts" in payload.get("loop", {}):
                self.attempt_limit_override = payload["loop"]["max_attempts"]
            if "budget" in payload:
                kernel.config["budget"].update(payload["budget"])
            for role in set(payload.get("operators", {})) | set(payload.get("workers", {})):
                # The first round which selected this request defines its local cursor.
                anchor = kernel.journal.get(f"hotfix:component:{role}:{revision}")
                if anchor is None:
                    anchor = kernel.journal.put(f"hotfix:component:{role}:{revision}", dict(index=index))
                self.steps[role] = index - anchor["index"]
        for role, binding in kernel.operators.items():
            revision = self.components.get(role, 0)
            directory = kernel.archive.directory / "component-state" / role / str(revision)
            kernel.operators[role] = state_binding(binding, directory, revision)
        kernel.config["operators"] = copy.deepcopy(kernel.operators)
        if "pairwise" in kernel.config:
            from corsi.kernel.runtime import operator_class

            kernel.config["pairwise"]["gate_method"] = (
                "decide_paired"
                if callable(getattr(operator_class(kernel.operators["gate"]), "decide_paired", None))
                else "decide"
            )
        from corsi.kernel.scheduling import resolve_scheduling_config
        from corsi.substrate.configuration import scheduling_options

        scheduling = scheduling_options(kernel.config.get("scheduling", {}))
        resolved = resolve_scheduling_config(scheduling)
        coordinator = kernel.coordinator
        coordinator.apply_resolved_config(resolved)
        kernel.quota_scope = coordinator.quota_scope
        self._meter()
        initialized = kernel.journal.get("run")
        if initialized is not None:
            if any("total_timeout" in r["changes"].get("loop", {}) for r in revisions):
                timeout = kernel.config["total_timeout"]
                kernel.deadline = initialized["started_at"] + timeout if timeout is not None else None
            else:
                kernel.deadline = initialized["deadline"]

    def restore_latest(self):
        """Manual evaluation shares the last applied resource limits, never pending ones."""
        for record in reversed(self.kernel.archive.history()):
            key = record["event"].get("metadata", {}).get("key", "")
            if key.startswith("hotfix:round:"):
                saved = self.kernel.journal.get(key)
                index = int(key.rsplit(":", 1)[1])
                self._restore(saved["requests"], index)
                self.current = (key, index)
                return

    def worker(self, role):
        return self.workers.get(role, self.kernel.model)

    def context_fields(self, role, *, slot=None, ensure_dir=True, include_baseline=False):
        """Compute round/hotfix config fields for a component role or slot."""
        fields = {}
        original_limit = self.base_config.get("max_attempts")
        extended = (
            type(original_limit) is int
            and self.attempt_limit_override is not None
            and self.attempt_limit_override > original_limit
        )
        if role == "rollout" and extended:
            fields["run_max_attempts"] = self.attempt_limit_override
        key = slot if (slot is not None and slot in self.components) else role
        revision = int(self.components.get(key, 0))
        if not revision and not include_baseline:
            return fields
        dir_key = slot or role
        directory = self.kernel.archive.directory / "component-state" / dir_key / str(revision)
        if ensure_dir:
            directory.mkdir(parents=True, exist_ok=True)
        fields["component_revision"] = revision
        fields["component_state_dir"] = str(directory)
        if revision:
            fields["component_step"] = self.steps.get(key, self.steps.get(role, 0))
        return fields

    def context(self, role, context):
        """Only revised components receive new fields, preserving old call identities."""
        from dataclasses import replace

        fields = self.context_fields(role)
        if not fields:
            return context
        return replace(context, config=dict(context.config, **fields))

    def call_identity(self, role):
        revision = self.components.get(role, 0)
        if not revision:
            return {}
        return dict(component_revision=revision, worker=encode(self.worker(role)))
