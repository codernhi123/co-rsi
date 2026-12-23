# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen selection, CLI action and source method proof boundaries."""

import hashlib
import json

import pytest
import yaml

from corsi.application import experiment_run
from corsi.application.experiment import ExperimentError, load_experiment
from tests.unit_tests.run.experiment_configurations import write_config


def managed(root, resolved):
    (root / "reports").mkdir(parents=True)
    (root / "reports/experiment.yaml").write_text(yaml.safe_dump(resolved["config"]), encoding="utf8")
    (root / "reports/experiment.json").write_text(
        json.dumps(dict(schema_version=1, layout="corsi.experiment.v1", experiment=resolved)),
        encoding="utf8",
    )


def frozen(config):
    payload = json.dumps(config, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return dict(schema_version=3, config=config, sha256=hashlib.sha256(payload).hexdigest(), sources=[])


@pytest.mark.parametrize("location", ["yaml"])
def test_frozen_v3_rejects_tampering_before_resume(tmp_path, location):
    authored = write_config(tmp_path / "experiment.yaml", mode="baseline")
    config = yaml.safe_load(authored.read_text())
    resolved = frozen(config)
    if location == "metadata":
        resolved["config"] = dict(config, name="changed")
    managed(tmp_path, resolved)
    if location == "metadata":
        (tmp_path / "reports/experiment.yaml").write_text(yaml.safe_dump(config))
    else:
        (tmp_path / "reports/experiment.yaml").write_text(yaml.safe_dump(dict(config, name="changed")))
    reports = {path: path.read_bytes() for path in (tmp_path / "reports").iterdir()}
    with pytest.raises(ValueError, match="Frozen"):
        experiment_run.execute(tmp_path, resume=True, prepare_only=True, offline=True)
    assert {path: path.read_bytes() for path in reports} == reports
    assert not (tmp_path / "logs").exists()
    assert not (tmp_path / "input").exists()


def test_transfer_action_and_yaml_conflict_rejected_before_output_creation(tmp_path):
    authored = write_config(tmp_path / "experiment.yaml", mode="baseline")
    config = yaml.safe_load(authored.read_text())
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "not-created"
    with pytest.raises(ValueError, match="--from-run requires corsi evaluate or corsi prepare"):
        experiment_run.execute(
            output,
            config=authored,
            offline=True,
            evaluate_only=False,
            transfer={"from": str(source), "resources": ["prompt"]},
        )
    assert not output.exists()

    bad = tmp_path / "bad_transfer.yaml"
    bad.write_text(yaml.safe_dump(dict(config, transfer={"from": str(source), "resources": ["prompt"]})))
    with pytest.raises(ExperimentError, match="Unknown|expected fields"):
        load_experiment(bad)
