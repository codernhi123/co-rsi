# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Saved runs use resolved references, independent of the original registry."""

import copy

import pytest
import yaml

from corsi.kernel.assembly import RunConflict, create_run, resume_run
from corsi.kernel.recipe import load_recipe, normalize_recipe
from corsi.orchestration.operator.rollout.full_or_random_sampler import FullOrRandomSampler
from corsi.orchestration.registry import builtin_registry
from tests.support.recipe import journal
from tests.unit_tests.cli.commands import contents

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_custom_yaml_pipeline_resume_and_changed_mapping(recipe_config, tmp_path):
    registry = builtin_registry()
    registry.register(
        "rollout",
        "custom",
        module="corsi.orchestration.operator.rollout.full_or_random_sampler",
        implementation="FullOrRandomSampler",
    )
    recipe_config["orchestrator"]["operators"]["rollout"] = {"use": "custom"}
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe_config))
    recipe = load_recipe(path, registry=registry)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        result = run.run()
        run_id = run.run_id
        assert result["attempts"][0]["terminal"]["event"]["status"] == "promoted"
        assert result["usage"]["known_tokens"] == 30
    saved = journal(directory, run_id).get("recipe:identity")
    assert saved["config"]["orchestrator"]["operators"]["rollout"] == {
        "module": "corsi.orchestration.operator.rollout.full_or_random_sampler",
        "name": "FullOrRandomSampler",
        "config": {"sample_size": None},
        "metering": "none",
    }
    path.unlink()
    del registry
    with resume_run(directory) as restored:
        assert restored.run() == result
        assert restored.audit(result["selected_version"])["metrics"]["score"] == 1
    assert len((tmp_path / "model.jsonl").read_text().splitlines()) == 1
    assert len((tmp_path / "prepare.log").read_text().splitlines()) == 1
    changed_registry = builtin_registry()
    changed_registry.register(
        "rollout",
        "custom",
        module=__name__,
        implementation="AlternateSampler",
    )
    changed = normalize_recipe(copy.deepcopy(recipe_config), base_dir=tmp_path, registry=changed_registry)
    before = contents(directory)
    with pytest.raises(RunConflict, match="operators.rollout"):
        with resume_run(directory, recipe=changed):
            pytest.fail("A changed implementation must not resume the run")
    assert contents(directory) == before
    equivalent = normalize_recipe(recipe.config, base_dir=tmp_path)
    with resume_run(directory, recipe=equivalent) as restored:
        assert restored.run() == result
    assert len((tmp_path / "model.jsonl").read_text().splitlines()) == 1


class AlternateSampler(FullOrRandomSampler):
    """Same interface under a different implementation identity."""
