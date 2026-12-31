# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SWE-bench data and JiuwenSwarm resources shipped in the installed wheel."""

import os
import subprocess

import pytest

pytestmark = pytest.mark.live_env


def test_installed_wheel_exposes_swebench_resources(tmp_path):
    python = os.environ.get("CORSI_INSTALLED_PYTHON")
    if not python:
        pytest.skip("Set CORSI_INSTALLED_PYTHON to an interpreter with the built wheel installed")
    environment = dict(os.environ, PYTHONPATH="")
    environment.pop("PYTHONHOME", None)
    program = """
from importlib.resources import files
from pathlib import Path

import corsi
from corsi.adapters.benchmark.binding import resolve_type
from corsi.adapters.benchmark.registration import registration
from corsi.adapters.benchmark.swebench import workspace_source
from corsi.adapters.shared.task_workspace import main as workspace_task_main
from corsi.algorithm.ahe.operators.optimize.workspace_policy import workspace_limits
from corsi.adapters.benchmark.swebench.benchmark import EXECUTION
from corsi.adapters.target.agent import LocalTarget
from corsi.harness import registry
from corsi.harness.jiuwenswarm import release_identity
from corsi.substrate.sandbox.git_workspace import export_patch
from corsi.substrate.yaml_config import load_builtin_defaults

assert 'site-packages' in Path(corsi.__file__).parts
assert callable(export_patch)
assert callable(workspace_task_main)
assert callable(registry.resolve(registry.harness('jiuwenswarm').environment_load))
for backend in ('dsh', 'jiuwenswarm', 'jiuwenswarm-source'):
    spec = registry.harness(backend)
    assert 'repository_patch' in spec.task_kinds
    assert callable(registry.resolve(spec.task))
    assert callable(registry.resolve(spec.resources))
    LocalTarget.validate_execution_spec(dict(backend=backend), EXECUTION)
assert release_identity()["runtime_version"] == "4"
assert len(release_identity()["task_policy_sha256"]) == 64
benchmark = resolve_type(dict(use='swebench', config=dict(manifest='manifest.json')))
assert benchmark.__name__ == 'SWEBench'
provider = registration('swebench').dataset_provider()
plan = provider.plan_dataset(dict(source='swebench_lite_v1'), {})
assert plan['data']['benchmark'] == 'swebench'
assert set(plan['data']['files']) == {'test.parquet'}
agent = files('corsi.harness.jiuwenswarm')
for resource in ('source/layouts.yaml', 'source/exclusions.yaml',
                 'swebench/skills/repository_repair/SKILL.md'):
    assert agent.joinpath(resource).is_file(), resource
assert callable(workspace_source.cached_checkout)
for name in ('broker', 'ahe_workspace', 'jiuwenswarm_task', 'swebench_workspace'):
    assert load_builtin_defaults(name), name
assert workspace_limits({'list_page_size': 3})['list_page_size'] == 3
"""
    result = subprocess.run(
        [python, "-c", program],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
