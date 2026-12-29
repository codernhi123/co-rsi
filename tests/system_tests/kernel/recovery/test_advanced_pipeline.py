# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from tests.support.advanced_pipeline import advanced_config
from tests.support.recipe import journal

pytestmark = [pytest.mark.usefixtures("local_component_checks"), pytest.mark.replay_e2e]


def test_advanced_recipe_real_processes_resume_without_duplicate_usage(recipe_config, tmp_path):
    config = advanced_config(recipe_config)
    recipe = normalize_recipe(config, base_dir=tmp_path)
    directory = tmp_path / "run"
    model_log = tmp_path / "model.jsonl"
    target_log = directory / "target-calls.jsonl"

    def interrupt_at(run, stage):
        def checkpoint(label):
            if label == stage:
                raise RuntimeError(stage)

        run._kernel.checkpoint = checkpoint
        with pytest.raises(RuntimeError, match=stage):
            run.run()

    with create_run(recipe, run_dir=directory) as run:
        interrupt_at(run, "diagnose:saved")
        run_id = run.run_id
        diagnosis = run._kernel.journal.get("attempt-0:diagnose")
        assert diagnosis is not None
        assert run._kernel.journal.get("call:attempt-0:optimize:identity") is None
    first_model = model_log.read_text().splitlines()
    first_targets = target_log.read_text().splitlines()
    assert len(first_model) == 1 and len(first_targets) == 2

    with resume_run(directory) as run:
        interrupt_at(run, "filter:saved")
        assert run._kernel.journal.get("attempt-0:diagnose") == diagnosis
        assert run._kernel.journal.get("attempt-0:filter") is not None
        assert run._kernel.archive.evaluation("attempt-0:candidate-val") is None
    before_gate_model = model_log.read_text().splitlines()
    before_gate_targets = target_log.read_text().splitlines()
    assert len(before_gate_model) == 2 and before_gate_model[:1] == first_model
    # Candidate Probe reuses the parent rollout measurement; only 1 probe runs.
    assert len(before_gate_targets) == 3 and before_gate_targets[:2] == first_targets
    assert json.loads(before_gate_targets[-1])["task"] == "train"

    with resume_run(directory) as run:
        result = run.run()
    assert result["attempts"][0]["terminal"]["event"]["status"] == "promoted"
    assert result["usage"]["known_tokens"] == 60
    target_calls = target_log.read_text().splitlines()
    assert len(target_calls) == 5  # baseline, rollout, candidate probe, two formal Gate evaluations
    assert target_calls[:3] == before_gate_targets
    assert model_log.read_text().splitlines() == before_gate_model
    assert journal(directory, run_id).get("attempt-0:diagnose") == diagnosis
    with resume_run(directory) as run:
        assert run.run() == result
    assert target_log.read_text().splitlines() == target_calls
    assert model_log.read_text().splitlines() == before_gate_model
