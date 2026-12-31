# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Keep the offline preparation contract for the current runner."""

import importlib.util
import json
from types import SimpleNamespace

import pytest

from tests.support.paths import PROJECT

SCRIPT = PROJECT / "plugins/rsi-lab/tools/rsi_lab_dataset.py"


@pytest.fixture
def dataset():
    spec = importlib.util.spec_from_file_location("rsi_lab_dataset_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_validation_prepares_the_candidate_offline(dataset, tmp_path):
    repo = tmp_path / "workspace"
    job = tmp_path / "standalone-job"
    job.mkdir()
    calls = []
    expected = ["docker", "run", "--network", "none", "prepare", "--offline"]

    def build(staged, name, relative, image, credentials, steps):
        assert credentials.name == "validation.env"
        assert steps == ("prepare",)
        calls.append(("prepare", relative))
        return [{"argv": ["docker", "run", "prepare"], "container": "test-prepare"}]

    def run(staged, name, argv, log):
        assert staged == repo
        assert argv == expected
        assert log.name == "prepare-0.log"
        recipe = repo / "local_runs" / name / "experiment/input/recipe.yaml"
        recipe.parent.mkdir(parents=True)
        recipe.write_text("schema_version: 1", encoding="utf-8")
        calls.append(("ran", name))
        return 0

    core = SimpleNamespace(
        DEFAULT_IMAGE="fixture:local",
        build_pipeline=build,
        local_runs_dir=lambda root: root / "local_runs",
        read_managed_json=lambda _: {},
        write_managed_json=lambda *_: None,
    )
    core.run_preparation_step = run
    assert dataset._validate_candidate(core, repo, job, "new_data/baseline.yaml", True, 0) is None
    assert [entry[0] for entry in calls] == ["prepare", "ran"]


def _mapping(**fields):
    return {
        "train": 1,
        "validation": 1,
        "test": 1,
        "seed": 42,
        "score": "exact",
        "rows": [],
        **fields,
    }


def test_mapped_rejects_unequal_arrays_before_publishing_data(dataset, tmp_path):
    module = dataset._structured_module()
    source = tmp_path / "source.json"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    plan_file = workspace / "import-plan.json"
    plan_file.write_text(
        json.dumps(
            _mapping(
                expand={"request": ["row", "requests"], "gold": ["row", "results"]},
                prompt={"task": ["item", "request"]},
                answer=["item", "gold"],
            )
        ),
        encoding="utf-8",
    )
    rows = [
        {"requests": ["first"], "results": ["one"]},
        {"requests": ["second", "third"], "results": ["two"]},
    ]
    with pytest.raises(ValueError, match="各展开数组长度不一致"):
        module.mapped(tmp_path, str(source), source, rows)
    assert list(workspace.iterdir()) == [plan_file]


def test_public_mapping_cannot_select_parent_of_private_answer(dataset, tmp_path):
    module = dataset._structured_module()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "import-plan.json").write_text(
        json.dumps(
            _mapping(
                prompt={"task": ["row", "nested"]},
                answer=["row", "nested", "answer"],
            )
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="公开提示包含私有答案"):
        module.mapped(tmp_path, "", None, [])
