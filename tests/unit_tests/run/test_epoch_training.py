# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Complete epoch coverage, deterministic recovery, and YAML compilation."""

import pytest
import yaml

from corsi.application.experiment import load_experiment
from tests.unit_tests.run.experiment_configurations import write_config


@pytest.mark.parametrize("training", [dict(num_epochs=True, batch_size=8)])
def test_invalid_training_rejected_before_execution(tmp_path, training):
    config = write_config(tmp_path / "experiment.yaml", dataset="sampled")
    value = yaml.safe_load(config.read_text())
    value["orchestrator"]["operators"]["rollout"] = dict(
        module="corsi.orchestration.operator.rollout.epoch_batch",
        name="EpochBatchSampler",
        config=training,
    )
    config.write_text(yaml.safe_dump(value))
    with pytest.raises(ValueError):
        load_experiment(config)


def test_yaml_derives_attempts_and_refuses_truncation(tmp_path):
    config = tmp_path / "experiment.yaml"
    write_config(config, dataset="sampled", overrides=dict(training=dict(num_epochs=2, batch_size=10)))
    frozen = load_experiment(config)["config"]
    assert frozen["loop"]["max_attempts"] == 8
    assert frozen["orchestrator"]["operators"]["rollout"]["name"] == "EpochBatchSampler"
    config.write_text(yaml.safe_dump(frozen))
    assert load_experiment(config)["config"] == frozen
    frozen["loop"]["max_attempts"] = 3
    config.write_text(yaml.safe_dump(frozen))
    with pytest.raises(ValueError, match="complete training epochs"):
        load_experiment(config)


def test_obsolete_sample_size_is_not_silently_ignored(tmp_path):
    config = write_config(tmp_path / "bad.yaml", dataset="sampled")
    value = yaml.safe_load(config.read_text())
    value["orchestrator"]["operators"]["rollout"]["config"]["sample_size"] = 3
    config.write_text(yaml.safe_dump(value))
    with pytest.raises(ValueError, match="sample_size"):
        load_experiment(config)
