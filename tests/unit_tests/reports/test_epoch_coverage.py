# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Complete epoch coverage, deterministic recovery, and YAML compilation."""

import yaml

from corsi.application.experiment import load_experiment
from corsi.report.reading import overview


def test_report_does_not_claim_coverage_after_early_stop(tmp_path):
    cfg = tmp_path / "searchqa.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-epoch",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {
                    "preset": "gepa",
                    "operators": {
                        "rollout": {
                            "module": "corsi.orchestration.operator.rollout.epoch_batch",
                            "name": "EpochBatchSampler",
                            "config": {"num_epochs": 1, "batch_size": 8},
                        }
                    },
                },
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "standard"}},
                "loop": {"max_attempts": 4},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    config = load_experiment(cfg)["config"]
    facts = dict(
        status="stopped",
        reason="budget_exhausted",
        task_counts=config["evaluation"]["benchmark"]["config"]["counts"],
        evaluations=[dict(evaluation_id="attempt-0:train", split="train", complete=True, planned=8, valid=8)],
        train_batches=[dict(attempt_id="attempt-0", evaluation_id="attempt-0:train")],
    )
    text = overview(config, facts, None, "stopped", [], None, None)
    assert "1/4" in text and "0/1" in text and "Train 遍历尚未完成" in text
