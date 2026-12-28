"""Deterministic recoverable failures; all scores come from executed snapshots."""

import hashlib
import json
import re
import time
from pathlib import Path

from corsi.kernel.evaluation.evaluator import AdapterError
from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe_components import Target as BaseTarget


class ScoreTarget(BaseTarget):
    def execute(self, snapshot_id, task, *, timeout):
        store = SnapshotStore(Path(self.runtime["directory"]), FileRules(lambda _: True, "test"), create=False)
        with store.materialize(store.load(snapshot_id)) as root:
            value = int(re.search(r"return (\d+)", (root / "solver.py").read_text())[1])
        return dict(status="completed", output=value, elapsed=0.01)


class RetryOptimize:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(delay=2, wait_dir=None, wait_timeout=60), ("state_dir",))
        result["state_dir"] = str((Path(base_dir) / result["state_dir"]).resolve())
        if result["wait_dir"] is not None:
            result["wait_dir"] = str((Path(base_dir) / result["wait_dir"]).resolve())
        return result

    def __init__(self, state_dir, delay=2, wait_dir=None, wait_timeout=60):
        self.root, self.delay = Path(state_dir), delay
        self.wait_dir = Path(wait_dir) if wait_dir is not None else None
        self.wait_timeout = wait_timeout
        self.root.mkdir(parents=True, exist_ok=True)

    def _has_event(self, kinds):
        if self.wait_dir is None or not self.wait_dir.is_dir():
            return False
        for path in sorted(self.wait_dir.glob("event-*.json")):
            event = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(event, dict) and event.get("kind") in kinds:
                return True
        return False

    def _wait_for_event(self, kinds):
        if self.wait_dir is None:
            return
        deadline = time.monotonic() + self.wait_timeout
        while time.monotonic() < deadline:
            if self._has_event(kinds):
                return
            time.sleep(0.1)

    def optimize(self, candidate, diagnosis, ctx):
        marker = self.root / (hashlib.sha256(ctx.call_id.encode()).hexdigest() + ".json")
        had_prior_fault = any(self.root.glob("*.json"))
        try:
            with marker.open("x") as stream:
                json.dump(dict(call_id=ctx.call_id, fault="transient_first_call"), stream)
        except FileExistsError:
            self._wait_for_event({"applied", "observing", "improved"})
            value = int(re.search(r"return (\d+)", candidate.read_bytes("solver.py").decode())[1])
            candidate.write_bytes("solver.py", f"def solve():\n    return {value + 1}\n".encode())
            return
        if self.wait_dir is not None:
            if had_prior_fault:
                self._wait_for_event({"queued", "applied", "observing", "improved"})
        elif self.delay:
            time.sleep(self.delay)
        raise AdapterError("Injected recoverable optimizer transport failure; retry_safe operation", retryable=True)
