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
        result = fields(config, dict(delay=2), ("state_dir",))
        result["state_dir"] = str((Path(base_dir) / result["state_dir"]).resolve())
        return result

    def __init__(self, state_dir, delay=2):
        self.root, self.delay = Path(state_dir), delay
        self.root.mkdir(parents=True, exist_ok=True)

    def optimize(self, candidate, diagnosis, ctx):
        marker = self.root / (hashlib.sha256(ctx.call_id.encode()).hexdigest() + ".json")
        try:
            with marker.open("x") as stream:
                json.dump(dict(call_id=ctx.call_id, fault="transient_first_call"), stream)
        except FileExistsError:
            value = int(re.search(r"return (\d+)", candidate.read_bytes("solver.py").decode())[1])
            candidate.write_bytes("solver.py", f"def solve():\n    return {value + 1}\n".encode())
            return
        time.sleep(self.delay)
        raise AdapterError("Injected recoverable optimizer transport failure; retry_safe operation", retryable=True)
