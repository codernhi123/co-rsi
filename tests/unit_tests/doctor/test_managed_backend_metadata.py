# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check selected runtime environments without launching the backend."""

from pathlib import Path

import pytest
import yaml

from corsi.application.experiment import plan_experiment
from tests.unit_tests.run.experiment_configurations import configuration, write_config


@pytest.mark.parametrize(
    "target_backend,worker_backend,separate",
    [
        ("jiuwenswarm", "jiuwenswarm", False),
        ("jiuwenswarm", "jiuwenswarm", True),
        ("liteagent", "jiuwenswarm", True),
    ],
)
def test_plan_and_doctor_read_the_selected_runtime_metadata(
    tmp_path, monkeypatch, target_backend, worker_backend, separate
):
    from corsi.application.doctor import environment_checks

    target_root = tmp_path / "target-env"
    worker_root = tmp_path / "worker-env" if separate else target_root
    for root in {target_root, worker_root}:
        (root / "sources/jiuwenswarm").mkdir(parents=True)
        interpreter = root / "venv/bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        interpreter.chmod(0o700)
    reads = []
    selected_backend = worker_backend

    def load(directory):
        directory = Path(directory)
        reads.append(directory)
        return dict(
            backend=selected_backend,
            source_dir=str(directory / "sources/jiuwenswarm"),
            python_executable=str(directory / "venv/bin/python"),
        )

    def forbidden(*args, **kwargs):
        pytest.fail("A planning or Doctor path started the backend probe")

    monkeypatch.setattr("corsi.harness.jiuwenswarm.environment.load_environment", load)
    monkeypatch.setattr("corsi.harness.jiuwenswarm.environment.check_environment", forbidden)
    target = dict(environment=str(target_root)) if target_backend == "jiuwenswarm" else {}
    path = write_config(
        tmp_path / "env.yaml",
        harness=target_backend,
        dataset="sampled",
        overrides=dict(target=target),
    )
    if separate:
        config = yaml.safe_load(path.read_text())
        worker_options = configuration(harness=worker_backend, dataset="sampled")["worker"]
        config["worker"] = dict(worker_options, backend=worker_backend, environment=str(worker_root))
        path.write_text(yaml.safe_dump(config))
    recipe = plan_experiment(path, tmp_path / "planned")["recipe"]
    expected_reads = ([target_root] if target_backend == "jiuwenswarm" and not separate else []) + (
        [worker_root] if separate else []
    )
    assert reads == expected_reads
    target = recipe["target"]["adapter"]["config"]
    worker = recipe["worker"]["client"]["config"]
    assert target["backend"] == target_backend
    assert target.get("environment") == (str(target_root) if target_backend == "jiuwenswarm" and not separate else None)
    assert worker["backend"] == worker_backend
    assert worker["environment"] == str(worker_root)
    assert worker["source_dir"] == str(worker_root / "sources/jiuwenswarm")
    assert worker["python_executable"] == str(worker_root / "venv/bin/python")

    checks = environment_checks(recipe, include_host=False)
    assert (
        "managed backend metadata"
        not in next(row for row in checks if row["id"] == "agent.backend")["evidence"]["missing"]
    )
    selected_backend = "liteagent"
    with pytest.raises(ValueError, match="Backend differs from managed environment"):
        plan_experiment(path, tmp_path / "planned")
    checks = environment_checks(recipe, include_host=False)
    assert (
        "managed backend metadata" in next(row for row in checks if row["id"] == "agent.backend")["evidence"]["missing"]
    )
