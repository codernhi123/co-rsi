# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Platform-level barriers, terminal replenishment and recovery with real processes."""

import json
from pathlib import Path

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe_components import Target as BaseTarget

pytestmark = pytest.mark.replay_e2e


class Target(BaseTarget):
    execution_timeout = 30

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        source = SnapshotStore(directory, FileRules(lambda _: True, "platform-test")).load(snapshot_id)
        namespace = {}
        exec(source.files["solver.py"].content.decode(), namespace)
        return dict(status="completed", output=namespace["solve"](), elapsed=0.01)


class Mutation:
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def optimize(self, candidate, diagnosis, ctx):
        step = ctx.config["step"]
        candidate.write_bytes("solver.py", f"def solve(): return {step + 2}\n".encode())


@pytest.mark.parametrize("advancement", ["barrier", "independent"])
def test_platform_parallelism_preserves_terminal_boundaries_and_replays(
    recipe_config,
    tmp_path,
    local_component_checks,
    advancement,
):
    config = recipe_config
    config["worker"] = None
    config["target"]["adapter"] = dict(module=__name__, name="Target")
    config["execution"] = dict(parallelism=2, advancement=advancement, replenish_after="terminal")
    config["orchestrator"]["operators"]["optimize"] = dict(module=__name__, name="Mutation")
    config["orchestrator"]["operators"]["gate"]["config"] = dict(strict=True)
    config["loop"].update(
        max_attempts=4,
        stage_timeout=120,
        total_timeout=1200,
        scheduling=dict(quotas=dict(search=dict(frontier=4), compute=dict(slots=4))),
    )
    recipe = normalize_recipe(config, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:

        def checkpoint(label):
            if label == "execution:decision-committed" and run._kernel.archive.get("attempt-0:terminal"):
                raise InterruptedError("committed first terminal")

        run._kernel.checkpoint = checkpoint
        with pytest.raises(InterruptedError):
            run.run()
    with resume_run(directory) as run:
        result = run.run()
        rows = run._kernel.archive.query(kind="attempt_finished")
        assert len(rows) == 4
        assert all(row["event"]["status"] == "promoted" for row in rows)
        assert result["reason"] == "attempt_limit"
        for index in range(4):
            assert run._kernel.journal.get(f"attempt-{index}:receipt") is not None
        archive = directory / "archive.jsonl"
        before = archive.read_bytes()
    with resume_run(directory) as run:
        run.run()
    assert archive.read_bytes() == before
    # Inspect the frozen dispatch inputs: later admissions cannot precede a
    # terminal slot release; barrier additionally waits for the whole first batch.
    from corsi.kernel.dispatch.worker import decode

    with resume_run(directory) as run:
        later = decode(run._kernel.journal.get("call:attempt-2:select:identity")["input"])
        assert len(later["history"]) >= (2 if advancement == "barrier" else 1)
        assert len(later["versions"]) >= (3 if advancement == "barrier" else 2)
    public = json.loads((directory / "evolution-summary.json").read_text())
    assert all(n["phase"] == "finished" for n in public["attempts"])
