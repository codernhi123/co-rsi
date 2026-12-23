# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""New registered names execute through unchanged public CLI/Runner wiring."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import corsi
from corsi.report.reporting import read_report
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT
from tests.unit_tests.run.experiment_profiles import write_experiment_profile

pytestmark = pytest.mark.replay_e2e


def test_registered_harness_and_benchmark_execute_without_dispatch_changes(tmp_path):
    # A private source copy represents adding entries to the actual catalogs,
    # including the supervised children. No monkeypatch-only parent registration.
    package = tmp_path / "corsi"
    shutil.copytree(Path(corsi.__file__).parent, package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    benchmarks = tmp_path / "corsi/adapters/benchmark"
    shutil.copy2(PROJECT / "pyproject.toml", tmp_path / "pyproject.toml")
    catalog = package / "harness/registry.py"
    with catalog.open("a") as stream:
        stream.write('\nHARNESSES["fixture_harness"] = HARNESSES["liteagent"]\n')
    catalog = tmp_path / "corsi/adapters/benchmark/registry.py"
    with catalog.open("a") as stream:
        stream.write(
            '\nBENCHMARKS["fixture_math"] = Registration('
            '"corsi.adapters.benchmark.aime.benchmark", "AIME", "text",'
            ' dataset="corsi.adapters.benchmark.fixture_math:DATASET")\n'
        )
    (benchmarks / "fixture_math.py").write_text(
        "from corsi.adapters.benchmark.aime.data import definition, write_dataset\n"
        "def sources(cache, **options):\n    assert"
        ' options["offline"]\n    return cache/"fixture"\n'
        "import sys\nfrom corsi.adapters.benchmark.split_dataset import SplitDataset\n"
        "DATASET = SplitDataset(sys.modules[__name__])\n"
    )
    raw = tmp_path / "fixture"
    raw.mkdir()
    files = {}
    for year in (2025, 2026):
        payload = "".join(
            json.dumps(dict(id=i, problem=f"{year} example {i}", answer=str(i))) + "\n" for i in range(6)
        ).encode()
        name = f"aime{year}.jsonl"
        (raw / name).write_bytes(payload)
        files[name] = dict(url="fixture", sha256=hashlib.sha256(payload).hexdigest())
    assets = benchmarks / "aime/assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "source.json").write_text(
        json.dumps(dict(benchmark="AIME", cache_key="fixture", license="fixture", files=files))
    )
    path = write_experiment_profile(tmp_path / "experiment.yaml", "aime")
    config = yaml.safe_load(path.read_text())
    config["target"]["backend"] = "fixture_harness"
    config["evaluation"]["benchmark"]["use"] = "fixture_math"
    config["evaluation"]["benchmark"]["config"]["counts"] = dict(train=2, val=2, test=2)
    config["loop"]["max_attempts"] = 0
    config["orchestrator"] = dict(use="evaluation", config={}, operators={})
    config.pop("worker", None)
    config.pop("scope", None)
    path.write_text(yaml.safe_dump(config))
    output = tmp_path / "result"
    with provider() as (llm, requests):
        env = dict(
            os.environ,
            PYTHONPATH=str(tmp_path),
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME=llm["model_name"],
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "corsi",
                "evaluate",
                "--config",
                str(path),
                "--output",
                str(output),
                "--dataset-cache",
                str(tmp_path),
                "--offline",
                "--format",
                "json",
            ],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["final_complete"] and len(requests) == 2
    report = read_report(output / "run")
    assert not report["attempts"] and [r["split"] for r in report["evaluations"]] == ["test"]
    assert not (output / "input/tasks").exists()
    assert not (output / "input/source/skills/format").exists()
