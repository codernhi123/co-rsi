# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA instruction Recipe through actual edits, admission and selection."""

import json
from collections import Counter

import pytest
import yaml

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT

pytestmark = [pytest.mark.usefixtures("local_component_checks"), pytest.mark.replay_e2e]


def test_gepa_instruction_recipe_applies_edit_and_admits_candidate(recipe_config, tmp_path):
    config = recipe_config
    fragment = yaml.safe_load((PROJECT / "corsi/algorithm/gepa/recipe.yaml").read_text())
    path = "prompts/system.md"
    seed = tmp_path / "seed" / path
    seed.parent.mkdir(parents=True)
    seed.write_text("Keep interfaces")
    config["target"]["include"] = [path]
    config["scope"]["editable"] = [path]
    config["target"]["adapter"] = dict(module="tests.support.instruction_scoring", name="Target")
    config["worker"]["client"] = dict(module="tests.support.instruction_playbook_worker", name="OfflineModel")
    config["orchestrator"] = fragment["orchestrator"]
    config["loop"].update(fragment["loop"], max_attempts=1)
    recipe = normalize_recipe(config, base_dir=tmp_path)
    directory = tmp_path / "run"
    model_log = tmp_path / "model.jsonl"
    calls_log = directory / "target-calls.jsonl"

    with create_run(recipe, run_dir=directory) as run:
        root = run.root_id
        result = run.run()

    selected = result["selected_version"]
    store = SnapshotStore(directory, FileRules(lambda _: True, "method-test"))
    content = store.load(selected).files[path].content.decode()
    assert "Check edge cases" in content
    event = result["attempts"][0]["terminal"]["event"]
    assert event["status"] == "admitted"

    messages = [json.loads(line) for line in model_log.read_text().splitlines()]
    assert len(messages) == 2
    assert result["usage"]["known_tokens"] == 30 * len(messages)
    calls = [json.loads(line) for line in calls_log.read_text().splitlines()]
    expected_calls = {
        (root, "val"): 1,
        (root, "train"): 1,
        (selected, "val"): 1,
        (selected, "train"): 1,
    }
    assert Counter((call["snapshot"], call["split"]) for call in calls) == expected_calls
