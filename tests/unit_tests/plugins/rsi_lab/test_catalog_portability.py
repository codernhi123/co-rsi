# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host catalog queries must not require POSIX execution modules."""

import os
import subprocess
import sys

from tests.support.paths import PROJECT


def test_harness_templates_and_method_availability_without_fcntl():
    script = r"""
import builtins
original = builtins.__import__
def portable_import(name, *args, **kwargs):
    if name == 'fcntl':
        raise ModuleNotFoundError('fcntl unavailable on catalog host')
    return original(name, *args, **kwargs)
builtins.__import__ = portable_import
import yaml
from corsi.application.experiment import load_experiment
from corsi.application.recipe.scope import query_experiment_scope
from corsi.orchestration.assembly import operator_slots
for use in ('default', 'population', 'ace', 'ahe'):
    operator_slots(use)
with open('corsi/lab/lab_method_defaults.yaml', encoding='utf-8') as stream:
    policies = yaml.safe_load(stream)
config = load_experiment('examples/searchqa/recipe.yaml')['config']
result = query_experiment_scope(config, policies, base_dir='.')
assert all(result['methods'][method]['available'] for method in ('gepa','opro','ace','ahe')), result
"""
    env = dict(os.environ, PYTHONPATH=str(PROJECT))
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
