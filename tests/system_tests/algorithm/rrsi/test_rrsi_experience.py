# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RRSI experience follows committed rounds and keeps frozen Gate references."""

import time

import pytest

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe
from tests.unit_tests.algorithm.rrsi.rrsi_recipe import recipe

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation")
def test_expired_run_records_facts_without_starting_experience_model(tmp_path):
    value = recipe(tmp_path, attempts=1)
    value["experience"] = dict(
        operator=dict(use="model_summary"),
        model=dict(
            client=dict(
                module="tests.support.recipe_components",
                name="OfflineModel",
                config=dict(log="summary-model.jsonl"),
            ),
            provider="test",
            model_name="offline",
        ),
    )
    with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=tmp_path / "run") as run:

        def expire(point):
            if point == "experience:before":
                run._kernel.deadline = time.time() - 1

        run._kernel.checkpoint = expire
        result = run.run()
        assert result["reason"] == "deadline"
        rows = run._kernel.archive.query(kind="experience_recorded")
        assert len(rows) == 2
        assert all(row["event"]["experience"]["summary_source"] == "facts_only_fallback" for row in rows)
        assert not (tmp_path / "summary-model.jsonl").exists()
