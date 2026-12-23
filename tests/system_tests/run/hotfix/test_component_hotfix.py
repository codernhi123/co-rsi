# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Component-scoped round changes through real Recipe assembly and CLI."""

import json

import pytest

from corsi.application.hotfix import submit
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation", "local_component_checks")
def test_mid_round_switch_resume_reuses_calls_and_extends_limit(recipe_config, tmp_path):
    prepared = tmp_path / "run"
    recipe_config["loop"]["max_attempts"] = 2
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=prepared):
        pass

    crash = False
    with resume_run(prepared) as run:
        kernel = run._kernel

        def interrupt(label):
            nonlocal crash
            if label == "select:completed" and not crash:
                crash = True
                submit(
                    prepared,
                    {
                        "loop": {"max_attempts": 3},
                        "orchestrator": {"operators": {"optimize": {"config": {"objective": "Hotfixed objective"}}}},
                    },
                )
                raise RuntimeError("round interrupted")

        # The call boundary is after durable stage completion and before call terminal.
        def checkpoint(label):
            if label == "call:completed":
                interrupt("select:completed")

        kernel.checkpoint = checkpoint
        with pytest.raises(RuntimeError, match="round interrupted"):
            run.run()
        assert kernel.journal.get("attempt-0:select") is not None
    with resume_run(prepared) as run:
        result = run.run()
        archive = run._kernel.archive
        assert archive.get("attempt-2:terminal") is not None
        original = run._kernel.journal.get("call:attempt-0:optimize:identity")
        updated = run._kernel.journal.get("call:attempt-1:optimize:identity")
        assert original["implementation"]["config"]["objective"] == "Update the test solver."
        assert updated["implementation"]["config"]["objective"] == "Hotfixed objective"
        assert "component_revision" not in original
        assert updated["component_revision"] == 1
        assert run._kernel.journal.get("attempt-0:select:start:1") is None
        assert result["usage"]["known_tokens"] == 90
        assert run._kernel.snapshots.load(run.root_id)
    with resume_run(prepared) as run:
        assert run.run() == result
    with pytest.raises(ValueError, match="Completed"):
        submit(prepared, {"loop": {"max_attempts": 4}})


@pytest.mark.usefixtures("direct_evaluation")
def test_actual_component_memory_continues_unless_that_component_changes(recipe_config, tmp_path):
    recipe_config["worker"] = None
    recipe_config["loop"]["max_attempts"] = 1
    recipe_config["orchestrator"]["operators"]["rollout"] = dict(
        module="corsi.orchestration.operator.rollout.epoch_batch",
        name="EpochBatchSampler",
        config=dict(batch_size=1, num_epochs=1, seed=42),
    )
    for stage in ("diagnose", "optimize"):
        recipe_config["orchestrator"]["operators"][stage] = dict(
            module="tests.support.hotfix_components",
            name="Remembering" + stage.title(),
            config=dict(log=str(tmp_path / f"{stage}.jsonl")),
        )
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        changed = False

        def checkpoint(label):
            nonlocal changed
            if label == "optimize:committed" and not changed:
                changed = True
                submit(
                    directory,
                    {
                        "orchestrator": {
                            "operators": {
                                "optimize": {
                                    "module": "tests.support.hotfix_components",
                                    "name": "ReplacementOptimize",
                                    "config": {"log": str(tmp_path / "optimize.jsonl"), "label": "replacement"},
                                }
                            }
                        },
                        "loop": {
                            "max_attempts": 3,
                            "stage_timeout": 90,
                            "total_timeout": 1800,
                            "scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}},
                            "budget": {"token_limit": 1000},
                        },
                    },
                )

        run._kernel.checkpoint = checkpoint
        result = run.run()
        assert run._kernel.archive.get("attempt-2:terminal") is not None
        assert run._kernel.deadline == run._kernel.journal.get("run")["started_at"] + 1800
        assert run._kernel.meter.token_limit == 1000
        assert run._kernel.config["stage_timeout"] == 90
        assert run._kernel.coordinator.search_limit == 2
        assert run._kernel.coordinator.compute_limit == 2
        from corsi.report.reporting import read_report

        report = read_report(directory)
        assert [row["revisions"] for row in report["hotfix_rounds"]] == [[1], [1]]
        assert report["hotfix_revisions"][0]["revision"] == 1
        run.audit(result["selected_version"])
        assert run.run() == result
    diagnosis = [json.loads(line) for line in (tmp_path / "diagnose.jsonl").read_text().splitlines()]
    optimization = [json.loads(line) for line in (tmp_path / "optimize.jsonl").read_text().splitlines()]
    assert [row["count"] for row in diagnosis] == [1, 2, 3]
    assert [row["count"] for row in optimization] == [1, 1, 2]
    assert [row["implementation"] for row in optimization] == [
        "RememberingOptimize",
        "ReplacementOptimize",
        "ReplacementOptimize",
    ]
    assert optimization[0]["directory"] != optimization[1]["directory"]
    assert optimization[1]["directory"] == optimization[2]["directory"]
