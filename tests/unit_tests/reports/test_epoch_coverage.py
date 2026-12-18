# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Complete epoch coverage, deterministic recovery, and YAML compilation."""

from corsi.reports.reading import overview
from corsi.run.experiment import load_experiment
from tests.support.paths import PROJECT

CONFIG = PROJECT / "examples/searchqa_harness/searchqa.yaml"


def test_report_does_not_claim_coverage_after_early_stop():
    config = load_experiment(CONFIG)["config"]
    facts = dict(
        status="stopped",
        reason="budget_exhausted",
        task_counts=config["evaluation"]["benchmark"]["config"]["counts"],
        evaluations=[dict(evaluation_id="attempt-0:train", split="train", complete=True, planned=8, valid=8)],
        train_batches=[dict(attempt_id="attempt-0", evaluation_id="attempt-0:train")],
    )
    text = overview(config, facts, None, "stopped", [], None, None)
    assert "1/4" in text and "0/1" in text and "Train 遍历尚未完成" in text
