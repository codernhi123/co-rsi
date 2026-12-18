# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""End-to-end offline system tests for Wallace RSI on Co-RSI (DeepAgent, LiteAgent, held-out Val, resume)."""

from __future__ import annotations

import sqlite3

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.views.reporting import read_report
from tests.system_tests.library.algorithms.wallace.components import recipe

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

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if not interrupted["done"] and str(label) == "optimize:committed":
                interrupted["done"] = True
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError):
            run.run()

    assert interrupted["done"] is True

    with resume_run(directory) as run:
        result = run.run()
        assert result["reason"] == "wallace_search_done"

    report = read_report(directory)
    assert result["selected_version"] == report["selected_version"]
    assert report["selected_version"] != report["root_id"]
    eval_ids = {row["evaluation_id"] for row in report["evaluations"]}
    assert any("held-out:" in eid for eid in eval_ids)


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
