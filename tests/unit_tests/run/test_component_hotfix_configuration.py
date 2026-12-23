# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hotfix submission and round configuration on a prepared run."""

import json

import pytest

from corsi.application.hotfix import inspect, submit
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe


@pytest.fixture
def prepared(recipe_config, tmp_path, local_component_checks):
    directory = tmp_path / "run"
    recipe_config["loop"]["max_attempts"] = 2
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    with create_run(recipe, run_dir=directory):
        pass
    return directory


def test_cli_submission_validation_and_component_isolation(prepared, tmp_path, capsys):
    from corsi.cli import main
    from corsi.contracts.models import OperatorContext
    from corsi.orchestration.runtime import OrchestrationRuntime

    patch = tmp_path / "patch.yaml"
    patch.write_text(
        "orchestrator:\n  operators:\n    optimize:\n      config:\n        objective: New direction\n",
        encoding="utf-8",
    )
    assert main(["hotfix", "--output", str(prepared), "--patch", str(patch)]) == 0
    queued = json.loads(capsys.readouterr().out)
    assert queued["revision"] == 1
    with resume_run(prepared) as run:
        runtime = OrchestrationRuntime(run._kernel)
        runtime.begin_round("default", 0)
        control = run._kernel.round_configuration
        before = control.context("optimize", OperatorContext(call_id="attempt-0"))
        assert before.config["component_revision"] == 1
        assert "component_revision" not in control.context("diagnose", OperatorContext(call_id="attempt-0")).config
        assert run._kernel.operators["optimize"]["config"]["objective"] == "New direction"
        runtime.begin_round("default", 1)
        after = control.context("optimize", OperatorContext(call_id="attempt-1"))
        assert before.config["component_state_dir"] == after.config["component_state_dir"]
    status = inspect(prepared)
    assert len(status["revisions"]) == 1 and len(status["rounds"]) == 2
    with pytest.raises(ValueError, match="only"):
        submit(prepared, {"target": {"source": "replacement"}})
    with pytest.raises(ValueError, match="credential"):
        submit(prepared, {"worker": {"client": {"config": {"api_key": "do-not-save"}}}})
    with pytest.raises(ValueError, match="revision changed"):
        submit(prepared, {"loop": {"max_attempts": 3}}, expected_revision=0)
    assert len(inspect(prepared)["revisions"]) == 1
    assert "do-not-save" not in "".join(p.read_text() for p in (prepared / "hotfix").glob("*.json"))


def test_round_pin_recovery_and_resource_changes_preserve_components(prepared):
    from corsi.orchestration.runtime import OrchestrationRuntime

    with resume_run(prepared) as run:
        runtime = OrchestrationRuntime(run._kernel)
        original = run._kernel.operators["optimize"].copy()
        # An older archive may already have begun a round without a revision pin.
        runtime.start("attempt-0")
        submit(prepared, {"orchestrator": {"operators": {"optimize": {"config": {"objective": "After the boundary"}}}}})
        runtime.begin_round("default", 0)
        assert run._kernel.operators["optimize"] == original
    with resume_run(prepared) as run:
        runtime = OrchestrationRuntime(run._kernel)
        runtime.begin_round("default", 0)
        assert run._kernel.operators["optimize"] == original
        runtime.begin_round("default", 1)
        assert run._kernel.operators["optimize"]["config"]["objective"] == "After the boundary"
        submit(prepared, {"loop": {"max_attempts": 5, "budget": {"token_limit": 1000}}})
        runtime.begin_round("default", 2)
        assert runtime.max_attempts == 5
        assert run._kernel.meter.token_limit == 1000
        assert run._kernel.round_configuration.components == {"optimize": 1}


def test_worker_change_is_scoped_and_rollback_uses_new_revision(prepared, tmp_path):
    from corsi.contracts.models import OperatorContext
    from corsi.orchestration.runtime import OrchestrationRuntime

    submit(prepared, {"workers": {"optimize": {"client": {"config": {"log": str(tmp_path / "new-worker.jsonl")}}}}})
    with resume_run(prepared) as run:
        runtime = OrchestrationRuntime(run._kernel)
        runtime.begin_round("default", 0)
        control = run._kernel.round_configuration
        assert control.components == {"optimize": 1}
        first = control.context("optimize", OperatorContext(call_id="attempt-0")).config["component_state_dir"]
        assert control.worker("diagnose") == run._kernel.model
        submit(prepared, {"workers": {"optimize": {"client": {"config": {"log": str(tmp_path / "model.jsonl")}}}}})
        runtime.begin_round("default", 1)
        assert control.components == {"optimize": 2}
        assert first != control.context("optimize", OperatorContext(call_id="attempt-1")).config["component_state_dir"]
        current = control.context("optimize", OperatorContext(call_id="attempt-1")).config["component_state_dir"]
        submit(prepared, {"worker": {"client": {"config": {"log": str(tmp_path / "shared.jsonl")}}}})
        runtime.begin_round("default", 2)
        assert control.components == {"optimize": 2, "diagnose": 3}
        assert (
            control.context("optimize", OperatorContext(call_id="attempt-2")).config["component_state_dir"] == current
        )
        assert control.worker("diagnose")["client"]["config"]["log"].endswith("shared.jsonl")
