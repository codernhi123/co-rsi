"""System tests for Evo-Harness full loop, online/offline modes, ablations, and resume."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.system_tests.algorithm.evo_harness.components import recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def requests(tmp_path):
    path = tmp_path / "model.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_evo_harness_offline_compiles_two_level_skills_and_selects_best(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, mode="offline", batch_size=2, max_attempts=2, write_skill_tree=True)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        store = SnapshotStore(directory, FileRules(lambda _: True, "evo-harness-check"))
        files = store.load(selected).files
        assert "skills/topic--verification--check-final-state/SKILL.md" in files
        assert "skills/general--verify-before-submit/SKILL.md" in files
        assert "skills/SKILL_TREE.md" in files

    report = read_report(directory)
    assert report["reason"] == "stream_finished"
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == 0.0
    assert eval_scores["evo_harness:validation:0"] == 1.0
    # Strict feedback isolation: sealed test task never appears in worker prompts
    task_prompts = [m[1]["content"] for m in requests(tmp_path) if "Task instruction" in m[1]["content"]]
    assert "test" not in json.dumps(task_prompts)


def test_evo_harness_online_mode_tracks_stream_score_without_val(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, mode="online", batch_size=2, max_attempts=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["evo_harness_mode"] == "online"
        assert result["online_tasks"] == 4
        assert result["online_score"] == pytest.approx(0.5)

    calls = [json.loads(line) for line in (directory / "target-calls.jsonl").read_text(encoding="utf-8").splitlines()]
    assert all(row["split"] == "train" for row in calls)


def test_evo_harness_ablations_no_propose_and_topic_only(recipe_config, tmp_path):
    # No Propose (general curator only from failure summaries)
    cfg_no_propose = recipe(
        recipe_config, tmp_path / "np", mode="offline", batch_size=2, max_attempts=1, do_propose=False
    )
    dir_np = tmp_path / "run_np"
    with create_run(normalize_recipe(cfg_no_propose, base_dir=tmp_path / "np"), run_dir=dir_np) as run:
        selected = run.run()["selected_version"]
        store = SnapshotStore(dir_np, FileRules(lambda _: True, "evo-harness-check"))
        files = store.load(selected).files
        assert "skills/general--verify-before-submit/SKILL.md" in files
        assert not any(p.startswith("skills/topic--") for p in files)

    # Topic Only (disable general skills)
    cfg_topic = recipe(
        recipe_config, tmp_path / "to", mode="offline", batch_size=2, max_attempts=1, enable_general_skills=False
    )
    dir_to = tmp_path / "run_to"
    with create_run(normalize_recipe(cfg_topic, base_dir=tmp_path / "to"), run_dir=dir_to) as run:
        selected = run.run()["selected_version"]
        store = SnapshotStore(dir_to, FileRules(lambda _: True, "evo-harness-check"))
        files = store.load(selected).files
        assert "skills/topic--verification--check-final-state/SKILL.md" in files
        assert not any(p.startswith("skills/general--") for p in files)


def test_evo_harness_no_change_advances_cleanly(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, mode="offline", batch_size=2, max_attempts=1, enable_general_skills=False)
    config["worker"]["client"]["name"] = "NoChangeModel"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] == run._kernel.journal.get("run")["root_id"]
    report = read_report(directory)
    assert report["attempts"][0]["terminal"]["event"]["status"] == "no_change"


def test_evo_harness_resume_reuses_completed_calls_and_evaluations(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, mode="offline", batch_size=2, max_attempts=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == "evo_harness:activated":
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError):
            run.run()

    calls_before = len(requests(tmp_path))
    assert calls_before == 4  # 2 fail reflections + 1 topic curator + 1 general curator

    with resume_run(directory) as run:
        result = run.run()
        assert result["reason"] == "stream_finished"

    # Batch 1 passes (score=1.0) -> 0 reflections, 0 curators -> no repeated batch-0 worker calls!
    assert len(requests(tmp_path)) == calls_before
    target_calls = [
        json.loads(line) for line in (directory / "target-calls.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    # 1 baseline val + 2 batch-0 train + 1 val-0 + 2 batch-1 train (batch-1 is no_change so no extra val)
    assert sum(row["split"] == "train" for row in target_calls) == 4
    assert sum(row["split"] == "val" for row in target_calls) == 2
