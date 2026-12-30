# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Sandbox recipe checks shared by planning, preflight and frozen transfer."""

import json
import sys

import pytest
import yaml

from corsi.adapters.target.sandbox_agent import SandboxAgentTarget
from corsi.application import resource_transfer
from corsi.application.experiment import load_experiment
from corsi.contracts.models import FileState
from corsi.kernel.dispatch.preflight import environment_checks


def _adapter():
    return dict(module=SandboxAgentTarget.__module__, name=SandboxAgentTarget.__name__, config={"agent_argv": ["sh"]})


@pytest.mark.parametrize("docker, status", [(None, "fail"), ("docker", "warn")])
def test_task_image_preflight_without_static_image(monkeypatch, docker, status):
    monkeypatch.setattr("shutil.which", lambda name: docker)
    results = environment_checks({"target": {"adapter": _adapter()}}, include_host=False)
    checks = {item["id"]: item for item in results}
    assert checks["agent.backend"]["status"] == "pass"
    assert checks["agent.backend"]["evidence"]["backends"] == ["sandbox_agent"]
    assert checks["container.runtime"]["required"]
    assert checks["container.runtime"]["status"] == status


def test_transfer_checks_normalized_sandbox_budget(monkeypatch, tmp_path):
    adapter = _adapter()
    frozen = SandboxAgentTarget.normalize_config(adapter["config"], base_dir=tmp_path)
    proof = dict(
        source_run_id="source", root_id="root", selected_version="v1", resources=["prompt"], files=[], removed=[]
    )
    proof["target_adapter"] = dict(adapter, config=frozen)
    monkeypatch.setattr(resource_transfer, "resolve_source_run", lambda path: path)
    root = tmp_path / "input"
    (root / "source").mkdir(parents=True)
    prompt = root / "source/system.md"
    prompt.write_bytes(b"prompt")
    files = {prompt.name: FileState(b"prompt", bool(prompt.stat().st_mode & 0o111))}
    monkeypatch.setattr(resource_transfer, "selected_resources", lambda source, resources: (proof, files, {}))
    (root / "transfer-provenance.json").write_text(json.dumps(proof), encoding="utf-8")

    def verify():
        (root / "recipe.yaml").write_text(yaml.safe_dump({"target": {"adapter": adapter}}), encoding="utf-8")
        return resource_transfer.transfer_inputs(
            tmp_path, {"loop": {"max_attempts": 0}}, transfer={"from": "source", "resources": ["prompt"]}
        )

    assert verify()[0] == proof
    adapter["config"]["timeout"] = 123
    with pytest.raises(ValueError, match="budget differs"):
        verify()


@pytest.mark.parametrize("override", [False, True])
def test_custom_sandbox_benchmark_import_and_budget(tmp_path, override):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "sandbox_recipe_plugin.py").write_text(
        "class Tasks:\n"
        "    task_kind = 'sandbox_artifacts'\n"
        "    @staticmethod\n"
        "    def resolve_config(config, *, base_dir):\n"
        "        return config\n",
        encoding="utf-8",
    )
    document = {
        "name": "custom-sandbox",
        "pythonpath": ["missing" if override else "plugins"],
        "target": {
            "kind": "agent",
            "backend": "jiuwenswarm",
            "runtime": {"allowed_domains": ["example.org"], "max_calls": 5},
        },
        "evaluation": {
            "benchmark": {
                "module": "sandbox_recipe_plugin",
                "name": "Tasks",
                "config": {"counts": {"train": 0, "val": 0, "test": 30}},
            },
            "grading_timeout": 600,
        },
    }
    loaded = load_experiment(
        tmp_path / "experiment.yaml",
        content=yaml.safe_dump(document).encode(),
        pythonpath_override=[str(plugins)] if override else None,
    )
    assert str(plugins) not in sys.path
    config = loaded["config"]
    assert config["target"]["runtime"]["timeout"] == 600
    assert config["evaluation"]["total_timeout"] == 30 * (600 + 120 + 600) + 60
    assert config["loop"]["stage_timeout"] == config["evaluation"]["total_timeout"]
