# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reject unsupported and modified user QA inputs before execution."""

import json

import pytest
import yaml

from tests.unit_tests.run.experiment_cli import cli
from tests.unit_tests.run.user_qa_fixtures import configure_provider, make_config


@pytest.mark.parametrize("source", ("flashrsi_fixed_v1",))
def test_retired_experiment_reports_migration_before_creating_output(tmp_path, source):
    config = make_config(tmp_path, "musique", "musique_answer_em_f1", {})
    value = yaml.safe_load(config.read_text())
    value["evaluation"]["benchmark"]["config"]["source"] = source
    value["evaluation"]["benchmark"]["config"].pop("splits")
    config.write_text(yaml.safe_dump(value))
    output = tmp_path / "output"
    result = cli("prepare", "--config", config, "--output", output, "--offline", code=2)
    assert any("Historical QA data source retired" in check["reason"] for check in result["checks"])
    assert not output.exists()


@pytest.mark.usefixtures("local_component_checks")
def test_duplicate_members_and_replaced_inputs_are_rejected(tmp_path, monkeypatch):
    from hashlib import sha256

    from corsi.application import experiment, experiment_run

    row = dict(qid="first", question="An MRQA question?", context="Some context", answers=["42"])
    config = make_config(tmp_path, "nq", "text_em_f1", dict(test=[row, row]))
    output = tmp_path / "output"
    with pytest.raises(ValueError, match="Duplicate QA"):
        experiment.plan_experiment(config, output / "input")

    source = tmp_path / "test.jsonl"
    source.write_text(json.dumps(row) + "\n")
    configure_provider(
        monkeypatch, dict(api_key="fixture", base_url="https://example.invalid/v1", model_name="offline"), tmp_path
    )
    plan = experiment.validate_experiment(config, output / "input", offline=True)
    assert plan["data_plan"]["inputs"]["test"]["sha256"] == sha256(source.read_bytes()).hexdigest()
    experiment_run._initialize(output, config, plan=plan, evaluate_only=True)
    source.write_text(json.dumps(dict(row, answers=["changed"])) + "\n")
    with pytest.raises(ValueError, match="changed since the experiment was initialized"):
        experiment_run.execute(output, resume=True, prepare_only=True, offline=True)
    assert not (output / "input").exists()
