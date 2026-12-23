# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline, pinned data through Experiment, recipe and scorer binding. No model calls."""

import json
import os
from pathlib import Path

import pytest
import yaml

from corsi.adapters.benchmark.binding import resolve_reference, resolve_type
from corsi.adapters.benchmark.task_lists import main
from corsi.application.experiment import prepare_experiment
from corsi.substrate.preparation import PreparationContext, ScoringContext
from tests.support.paths import PROJECT


@pytest.mark.live_env
@pytest.mark.parametrize("name", ["alfworld", "spreadsheetbench", "polyglot"])
def test_custom_task_list_with_cached_inputs(name, tmp_path, monkeypatch, local_component_checks):
    folder = PROJECT / "examples" / name
    cache = None
    options = []
    if name == "alfworld":
        if not (folder / ".venvs/games.zip").is_file() or not (folder / ".venvs/venv/bin/python").is_file():
            pytest.skip("Prepare the pinned ALFWorld archive and simulator")
        options = ["--preset", "native"]
    else:
        key = "CORSI_SHEET_CACHE" if name == "spreadsheetbench" else "CORSI_POLYGLOT_CACHE"
        if not os.environ.get(key):
            pytest.skip(f"Set {key} for the offline task list test")
        cache = Path(os.environ[key])
        options = ["--cache", str(cache)]
        if name == "polyglot":
            options.extend(["--categories", "python"])
    for key in ("MODEL_NAME", "WORKER_MODEL_NAME", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "offline")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    template = folder / ("jiuwenswarm-skill.yaml" if name == "polyglot" else "tsi.yaml")
    output = tmp_path / "custom"
    main(["--config", str(template), "--output", str(output), "--counts", "2", "1", "1", *options])
    members = json.loads((output / "members.json").read_bytes())
    dest = tmp_path / "experiment"
    path = prepare_experiment(output / "experiment.yaml", dest, dataset_cache=cache, offline=True)
    recipe = yaml.safe_load(path.read_bytes())
    assert len(recipe["scope"]["editable"]) == 1
    assert recipe["loop"]["max_attempts"] == 2
    ref = resolve_reference(recipe["evaluation"]["benchmark"])
    adapter = resolve_type(ref)
    config = adapter.resolve_config(ref["config"], base_dir=dest)
    prepared = adapter.prepare(config, PreparationContext(dest, "run", "setup", None))
    for split, ids in members.items():
        assert [t["task_id"] for t in prepared["tasks"] if t["split"] == split] == ids
    ctx = ScoringContext(prepared, config, directory=dest, run_id="run", root_id="root")
    assert isinstance(adapter.create(prepared, ctx), adapter)
