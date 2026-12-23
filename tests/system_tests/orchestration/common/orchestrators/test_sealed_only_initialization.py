# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Only zero-search frozen evaluation may initialize without a Gate split."""

import pytest

from corsi.kernel.assembly import create_run, resume_run
from tests.support.recipe import resolve
from tests.unit_tests.kernel.prepared_splits import configure

pytestmark = [pytest.mark.usefixtures("local_component_checks"), pytest.mark.replay_e2e]


def test_zero_search_sealed_only_runs_and_resumes_without_gate_or_worker(recipe_config, tmp_path):
    recipe = resolve(configure(recipe_config, attempts=0, splits=["test"]), tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        with pytest.raises(ValueError, match="evaluate_frozen"):
            run.run()
        with pytest.raises(ValueError, match="no Validation tasks"):
            run.evaluate(run.root_id, "val", evaluation_id="invalid-gate")
        result = run.evaluate_frozen()
        assert result["reason"] == "evaluation_only"
        assert result["selected_version"] == run.root_id
        assert result["attempts"] == []
    with resume_run(directory) as run:
        assert run.evaluate_frozen() == result
    assert not (tmp_path / "model.jsonl").exists()
    from corsi.report.reporting import read_report

    evaluations = read_report(directory)["evaluations"]
    assert len(evaluations) == 1 and evaluations[0]["split"] == "test"
