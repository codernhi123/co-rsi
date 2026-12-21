"""AutomationBench explicit splits and privacy at the Co-RSI boundary."""

import sys

import pytest

from adapters.benchmarks.automationbench import benchmark
from corsi.adapters.benchmarks.binding import resolve_type
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.preparation import PreparationContext, ScoringContext

TASK = "sales.create_note_on_contact"


def test_members_reject_train_test_overlap(tmp_path):
    with pytest.raises(ValueError, match="Duplicate"):
        benchmark.AutomationBench.resolve_config(
            dict(automationbench_python=sys.executable, members=dict(train=[TASK], test=[TASK])),
            base_dir=tmp_path,
        )


def test_registration_prepares_public_world_and_private_grading(tmp_path, monkeypatch):
    definition = resolve_type(dict(use="automationbench"))
    assert definition is benchmark.AutomationBench
    config = definition.resolve_config(
        dict(automationbench_python=sys.executable, members=dict(val=[TASK])), base_dir=tmp_path
    )
    prompt = [dict(role="system", content="Use the simulator"), dict(role="user", content="Do the task")]
    assertion = dict(type="private_check", value="grade-only-marker")

    async def sidecar(_python, operation, payload, *, timeout, cwd):
        assert operation == "prepare"
        assert payload["names"] == [TASK]
        return {
            TASK: dict(
                execution=dict(name=TASK, prompt=prompt, world=dict(initial=True)),
                grading=dict(prompt=prompt, info=dict(task_name=TASK, assertions=[assertion])),
            )
        }

    monkeypatch.setattr(benchmark, "run_sidecar", sidecar)
    prepared = definition.prepare(config, PreparationContext(tmp_path, "run", "prepare", None))
    (task,) = prepared["tasks"]
    (public,) = prepared["public_artifacts"]
    (private,) = prepared["private_artifacts"]
    assert task["split"] == "val"
    assert task["public_input"] == dict(prompt="Do the task")
    assert task["execution_input"]["environment"]["task"] == public
    assert b"grade-only-marker" not in (tmp_path / public["path"]).read_bytes()
    assert load_json_strict((tmp_path / private["path"]).read_bytes())["info"]["assertions"] == [assertion]
    assert prepared["conditions"]["primary_metric"] == "task_completed_correctly"
    context = ScoringContext(prepared, config, directory=tmp_path, run_id="run", root_id="root")
    assert isinstance(definition.create(prepared, context), definition)
