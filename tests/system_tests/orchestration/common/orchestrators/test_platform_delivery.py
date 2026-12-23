# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""An Agent timeout retains a verified checkpoint through formal evaluation and replay."""

import json
import sys

import pytest

from corsi.adapters.worker.agentic.workspace import scan_live
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from tests.system_tests.orchestration.common.orchestrators.test_platform_execution import Target

pytestmark = pytest.mark.replay_e2e


class CheckpointService:
    def __init__(self, workspace, state, candidate, ctx, config, *, timeout, uid, max_bytes):
        self.workspace, self.state, self.max_bytes = workspace, state, max_bytes
        self.saved = False

    def instructions(self):
        return "The fixture verifier saves the first source; no report is required."

    def __call__(self, directory):
        if self.saved or not (self.state / "ready").exists():
            return
        e = self.attempt_journal.begin(scan_live(self.workspace, self.max_bytes), "full-suite", "fixture verification")
        self.attempt_journal.finish(
            e, dict(build_status="passed", correctness_status="passed", complete=True, operator_matches=True)
        )
        self.saved = True
        (self.state / "captured").touch()

    def validate_delivery(self, files):
        raise AssertionError("Receipt must not be required before importing delivery")


@pytest.mark.parametrize("unchanged", [False, True])
def test_timeout_source_is_evaluated_once_and_replay_does_not_resubmit(
    recipe_config, tmp_path, local_component_checks, unchanged
):
    script = tmp_path / "agent.py"
    script.write_text(r"""import sys,time
from pathlib import Path
w=Path(sys.argv[1]);s=w.parent/'state'
assert 'PLATFORM DELIVERY' in Path(sys.argv[2]).read_text()
(w/'solver.py').write_text('def solve(): return 2\n')
(s/'ready').touch()
while not (s/'captured').exists():time.sleep(.01)
(w/'solver.py').write_text('def solve(): return 999\n')
time.sleep(120)
""")
    if unchanged:
        script.write_text(script.read_text().replace(r"def solve(): return 2\n", r"def solve():\n    return 1\n"))
    config = recipe_config
    config["worker"] = None
    config["target"]["adapter"] = dict(module=Target.__module__, name="Target")
    config["execution"] = dict(
        parallelism=1, advancement="independent", replenish_after="delivery", workspace=dict(contributions=True)
    )
    config["orchestrator"]["operators"]["optimize"] = dict(
        module="corsi.orchestration.operator.optimize.agentic_mutator",
        name="AgenticMutator",
        config=dict(
            delivery_policy="platform",
            timeout=30,
            agent=dict(backend="command", command=sys.executable, args=[str(script), "{workspace}", "{prompt_file}"]),
            session_service=dict(module=__name__, name="CheckpointService", config={}),
        ),
    )
    config["orchestrator"]["operators"]["gate"]["config"] = dict(strict=True)
    config["loop"].update(
        max_attempts=1,
        stage_timeout=120,
        total_timeout=600,
        scheduling=dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2))),
    )
    directory = tmp_path / "run"
    recipe = normalize_recipe(config, base_dir=tmp_path)
    with create_run(recipe, run_dir=directory) as run:
        result = run.run()
        events = run._kernel.archive.query(kind="attempt_finished")
        assert result["reason"] == "attempt_limit" and len(events) == 1
        event = events[0]["event"]
        assert event["status"] == ("no_change" if unchanged else "promoted"), json.dumps(event, default=str)
        receipt = run._kernel.journal.get("attempt-0:receipt")
        assert receipt["delivery"]["source"] == "verified-checkpoint"
        assert receipt["evaluation_refs"]
        if unchanged:
            assert not event.get("candidate")
            assert receipt["evaluation_refs"][0]["evaluation_id"] == "baseline"
        else:
            child = event["candidate"]["snapshot_id"]
            assert b"return 2" in run._kernel.snapshots.load(child).files["solver.py"].content
        assert len(
            [e for e in run._kernel.archive.query(kind="snapshot_recorded") if e["event"].get("attempt_id")]
        ) == (0 if unchanged else 1)
    before = (directory / "archive.jsonl").read_bytes()
    with resume_run(directory) as run:
        run.run()
    assert (directory / "archive.jsonl").read_bytes() == before
