# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""End-to-end offline system tests for Wallace RSI on Co-RSI (DeepAgent, LiteAgent, held-out Val, resume)."""

from __future__ import annotations

import copy
import sqlite3

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.system_tests.algorithm.wallace.components import recipe

pytestmark = [pytest.mark.replay_e2e]


def _model_requests_text(tmp_path) -> str:
    return (tmp_path / "model.jsonl").read_text(encoding="utf-8")


def test_wallace_deepagent_end_to_end_held_out_val_and_proposer_db(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, layout="deepagent", max_attempts=2)
    directory = tmp_path / "run_deep"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "wallace_search_done"
        selected = result["selected_version"]

    report = read_report(directory)
    assert selected == report["selected_version"]
    assert selected != report["root_id"]
    eval_ids = {row["evaluation_id"] for row in report["evaluations"]}
    assert any("held-out:" in eid for eid in eval_ids)
    assert any("seed:episode:" in eid for eid in eval_ids)

    # Verify proposer.db was created and populated by wallace_digester (sole writer)
    db_files = list(directory.glob("component-state/diagnose/*/wallace_db/proposer.db"))
    assert len(db_files) == 1
    conn = sqlite3.connect(str(db_files[0]))
    try:
        node_ids = {row[0] for row in conn.execute("SELECT nodeID FROM Nodes;").fetchall()}
        assert "seed" in node_ids
        assert len(node_ids) >= 2
        failed_digests = conn.execute("SELECT COUNT(*) FROM FailedEpisodeDigests;").fetchone()[0]
        assert failed_digests >= 1
    finally:
        conn.close()

    # Test split is never leaked to the proposer model
    raw_log = _model_requests_text(tmp_path)
    assert "test-1" not in raw_log


def test_wallace_liteagent_end_to_end_and_resume(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, layout="liteagent", max_attempts=2)
    directory = tmp_path / "run_lite"
    interrupted = {"done": False}
    pre_interrupt_optimize_prompts = 0

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            nonlocal pre_interrupt_optimize_prompts
            original(label)
            if not interrupted["done"] and str(label) == "optimize:committed":
                interrupted["done"] = True
                pre_interrupt_optimize_prompts = _count_model_calls(tmp_path)
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError):
            run.run()

    assert interrupted["done"] is True
    assert pre_interrupt_optimize_prompts >= 1

    # Capture a clean uninterrupted baseline model-call count comparison using archive uniqueness.
    with resume_run(directory) as run:
        result = run.run()
        assert result["reason"] == "wallace_search_done"

    report = read_report(directory)
    assert result["selected_version"] == report["selected_version"]
    assert report["selected_version"] != report["root_id"]
    eval_ids = [row["evaluation_id"] for row in report["evaluations"]]
    assert len(eval_ids) == len(set(eval_ids))
    assert any("held-out:" in eid for eid in eval_ids)

    # Committed optimize calls must not be duplicated across resume.
    attempt_ids = [row["attempt_id"] for row in report["attempts"]]
    assert len(attempt_ids) == len(set(attempt_ids))
    assert sorted(attempt_ids) == ["attempt-00000001", "attempt-00000002"]

    db_files = list(directory.glob("component-state/diagnose/*/wallace_db/proposer.db"))
    assert len(db_files) == 1
    conn = sqlite3.connect(str(db_files[0]))
    try:
        node_ids = [row[0] for row in conn.execute("SELECT nodeID FROM Nodes ORDER BY placed;").fetchall()]
        assert "seed" in node_ids
        assert len(node_ids) == len(set(node_ids))
    finally:
        conn.close()


def _count_model_calls(tmp_path) -> int:
    log = tmp_path / "model.jsonl"
    if not log.exists():
        return 0
    return sum(1 for line in log.read_text(encoding="utf-8").splitlines() if line.strip())


def test_wallace_liteagent_resume_mid_measurement_and_held_out(recipe_config, tmp_path, monkeypatch):
    # Interrupt 1: mid-measurement (first evaluation commit after seed optimize:committed).
    cfg_meas = recipe(copy.deepcopy(recipe_config), tmp_path / "meas_tmp", layout="liteagent", max_attempts=2)
    dir_meas = tmp_path / "run_mid_meas"
    seen_opt = {"done": False}
    interrupted_meas = {"done": False}

    with create_run(normalize_recipe(cfg_meas, base_dir=tmp_path / "meas_tmp"), run_dir=dir_meas) as run:
        original = run._kernel.checkpoint

        def interrupt_meas(label):
            original(label)
            if str(label) == "optimize:committed":
                seen_opt["done"] = True
            if seen_opt["done"] and not interrupted_meas["done"] and str(label) == "search:decision-committed":
                interrupted_meas["done"] = True
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt_meas)
        with pytest.raises(InterruptedError):
            run.run()

    assert interrupted_meas["done"] is True
    with resume_run(dir_meas) as run:
        res_meas = run.run()
        assert res_meas["reason"] == "wallace_search_done"

    report_meas = read_report(dir_meas)
    eval_ids_meas = [row["evaluation_id"] for row in report_meas["evaluations"]]
    assert len(eval_ids_meas) == len(set(eval_ids_meas))
    assert any("held-out:" in eid for eid in eval_ids_meas)
    assert res_meas["selected_version"] == report_meas["selected_version"]

    # Interrupt 2: mid-held-out phase (after at least one held-out evaluation checkpointed).
    cfg_ho = recipe(copy.deepcopy(recipe_config), tmp_path / "ho_tmp", layout="liteagent", max_attempts=2)
    dir_ho = tmp_path / "run_mid_held_out"
    interrupted_ho = {"done": False}

    with create_run(normalize_recipe(cfg_ho, base_dir=tmp_path / "ho_tmp"), run_dir=dir_ho) as run:
        original = run._kernel.checkpoint

        def interrupt_ho(label):
            original(label)
            if not interrupted_ho["done"] and str(label) == "search:decision-committed":
                archive = dir_ho / "archive.jsonl"
                if archive.exists() and "held-out:" in archive.read_text(encoding="utf-8"):
                    interrupted_ho["done"] = True
                    raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt_ho)
        with pytest.raises(InterruptedError):
            run.run()

    assert interrupted_ho["done"] is True
    with resume_run(dir_ho) as run:
        res_ho = run.run()
        assert res_ho["reason"] == "wallace_search_done"

    report_ho = read_report(dir_ho)
    eval_ids_ho = [row["evaluation_id"] for row in report_ho["evaluations"]]
    assert len(eval_ids_ho) == len(set(eval_ids_ho))
    assert any("held-out:" in eid for eid in eval_ids_ho)
    assert res_ho["selected_version"] == report_ho["selected_version"]


def test_wallace_handles_no_candidate_change_without_crashing(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, layout="liteagent", max_attempts=2)
    config["worker"]["client"]["name"] = "NoChangeFirstWallaceModel"
    directory = tmp_path / "run_no_change"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "wallace_search_done"

    report = read_report(directory)
    statuses = {
        row["attempt_id"]: (row["terminal"]["event"]["status"], row["terminal"]["event"].get("reason"))
        for row in report["attempts"]
    }
    assert statuses["attempt-00000001"] == ("failed", "no_candidate_change")
    assert "attempt-00000002" in statuses
    assert result["selected_version"] == report["selected_version"]


def test_wallace_liteagent_digests_execute_traces_when_public_feedback_is_none(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, layout="liteagent", max_attempts=2)
    config["evaluation"]["benchmark"]["name"] = "NullPublicFeedbackBenchmark"
    config["target"]["adapter"]["name"] = "LiteTraceTarget"
    directory = tmp_path / "run_null_feedback"

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "wallace_search_done"

    db_files = list(directory.glob("component-state/diagnose/*/wallace_db/proposer.db"))
    assert len(db_files) == 1
    conn = sqlite3.connect(str(db_files[0]))
    try:
        rows = conn.execute("SELECT taskID, digest FROM FailedEpisodeDigests;").fetchall()
        assert rows
        combined = "\n".join(digest for _, digest in rows)
        assert "⟦Task · S001" in combined
        assert "⟦Agent's thinking · S002⟧" in combined
        assert "read_skill" in combined
        assert "⟦Agent's reply · S004⟧\nverbose wrong answer for train-" in combined
        assert "val-1" not in combined
        assert "test-1" not in combined
    finally:
        conn.close()

    hyp_files = list(directory.glob("component-state/optimize/*/draws/attempt-00000001/hypothesis_prompt.json"))
    assert len(hyp_files) == 1
    hyp_text = hyp_files[0].read_text(encoding="utf-8")
    assert "verbose wrong answer for train-" in hyp_text
    assert "Thinking about train-" in hyp_text

    raw_log = _model_requests_text(tmp_path)
    assert "val-1" not in raw_log
    assert "test-1" not in raw_log


def test_wallace_second_gen_non_seed_diagnose_and_proposer_db(recipe_config, tmp_path):
    """Real-runtime NEW-001 verification: 2nd-gen non-seed branch diagnoses cleanly and populates proposer.db."""
    import json

    config = recipe(copy.deepcopy(recipe_config), tmp_path, layout="liteagent", max_attempts=2)
    # Heavy penalty on nodes with 1 live child forces WallaceWRSSelector to pick attempt-00000001 over seed.
    config["orchestrator"]["config"]["sampling"] = {
        "child_table": [0.0, 2.0],
        "focus_split": 2.0,
        "max_focus_tasks": 2,
    }
    directory = tmp_path / "run_second_gen"

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "wallace_search_done"

    report = read_report(directory)
    attempts_by_id = {row["attempt_id"]: row for row in report["attempts"]}
    assert "attempt-00000002" in attempts_by_id
    # Prove attempt-00000002 truly branched from non-seed attempt-00000001 through real WallaceWRSSelector.
    parent_of_a2 = None
    failed_diagnose = []
    for line in (directory / "archive.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        ev = json.loads(line).get("event") or {}
        if ev.get("metadata", {}).get("key") == "attempt-00000002:parent":
            for art in ev.get("artifacts") or ():
                art_path = directory / str(art.get("path") or "")
                if art_path.is_file():
                    parent_of_a2 = json.loads(art_path.read_text(encoding="utf-8")).get("snapshot_id")
        if ev.get("kind") == "stage_result" and ev.get("stage") == "diagnose" and ev.get("status") != "completed":
            failed_diagnose.append(ev)
    assert parent_of_a2 is not None and parent_of_a2 != report["root_id"]
    assert failed_diagnose == [], f"Unexpected failed diagnose events: {failed_diagnose}"

    # Confirm proposer.db holds non-seed parent Nodes, Changes, Counts, and FailedEpisodeDigests rows.
    db_files = list(directory.glob("component-state/diagnose/*/wallace_db/proposer.db"))
    assert len(db_files) == 1
    conn = sqlite3.connect(str(db_files[0]))
    try:
        node_ids = {row[0] for row in conn.execute("SELECT nodeID FROM Nodes;").fetchall()}
        assert {"seed", "attempt-00000001"} <= node_ids
        change_nodes = {row[0] for row in conn.execute("SELECT nodeID FROM Changes;").fetchall()}
        assert "attempt-00000001" in change_nodes
        count_nodes = {row[0] for row in conn.execute("SELECT nodeID FROM Counts;").fetchall()}
        assert "attempt-00000001" in count_nodes
        failed_digests = {
            (row[0], row[1]) for row in conn.execute("SELECT nodeID, taskID FROM FailedEpisodeDigests;").fetchall()
        }
        assert ("attempt-00000001", "train-2") in failed_digests
    finally:
        conn.close()


def test_wallace_held_out_failure_recovers_on_real_resume(recipe_config, tmp_path, monkeypatch):
    """Real-runtime held-out outage exhausts retry -> raises -> --resume re-runs failed Val and completes."""
    import json
    from dataclasses import replace

    from corsi.orchestration.search import Search

    config = recipe(copy.deepcopy(recipe_config), tmp_path, layout="liteagent", max_attempts=0)
    directory = tmp_path / "run_ho_recover"
    orig_wait = Search.wait_completed
    injected_keys: list[str] = []

    def _fail_held_out(self):
        results = orig_wait(self)
        patched = []
        for item in results:
            if str(item.key).startswith("held-out:"):
                injected_keys.append(str(item.key))
                patched.append(replace(item, value=None, error=RuntimeError("transient val outage")))
            else:
                patched.append(item)
        return tuple(patched)

    with monkeypatch.context() as mp:
        mp.setattr(Search, "wait_completed", _fail_held_out)
        with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
            with pytest.raises(RuntimeError, match="held-out check lost"):
                run.run()

    # In-stream retry fired once before raising.
    assert "held-out:seed:1" in injected_keys
    assert "held-out:seed:1:r1" in injected_keys

    # Resume with zero monkeypatches: recovery stream re-runs held-out eval and finishes cleanly.
    with resume_run(directory) as run:
        result = run.run()
        assert result["reason"] == "wallace_search_done"

    report = read_report(directory)
    assert result["selected_version"] == report["selected_version"]
    sel_files = list(directory.glob("runtime/*.json"))
    statuses = []
    for path in sel_files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("held_out_tasks") == ["val-1"] and "ranking" in payload:
            statuses.append(payload.get("status"))
    assert "completed" in statuses


def test_wallace_budget_exhausted_drains_handles_and_finalizes_cleanly(recipe_config, tmp_path, monkeypatch):
    """Real-runtime BudgetExhausted while handles are pending drains cleanly instead of failing require_idle()."""
    from corsi.orchestration.search import Search
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    config = recipe(copy.deepcopy(recipe_config), tmp_path, layout="liteagent", max_attempts=2)
    config["orchestrator"]["config"]["window_size"] = 4
    directory = tmp_path / "run_budget_drain"
    triggered = {"done": False}
    orig_wait = Search.wait_completed

    def _exhaust_with_pending(self):
        if not triggered["done"] and len(self._pending) >= 2:
            triggered["done"] = True
            raise BudgetExhausted("token_limit")
        return orig_wait(self)

    with monkeypatch.context() as mp:
        mp.setattr(Search, "wait_completed", _exhaust_with_pending)
        with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
            result = run.run()

    assert triggered["done"] is True
    assert result["reason"] == "wallace_search_done"
    assert result["selected_version"] is not None
    report = read_report(directory)
    assert report["selected_version"] == result["selected_version"]
