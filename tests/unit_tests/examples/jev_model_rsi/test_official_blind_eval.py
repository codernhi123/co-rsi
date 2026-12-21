# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Official HarnessJevBench and DataJevBench runner contracts."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import corsi
from examples.jev_model_rsi.official_eval import run_official_blind_eval as runner


def test_official_runners_resolve_moved_engine_and_active_corsi(tmp_path, monkeypatch):
    harness = tmp_path / "harness-checkout"
    data = tmp_path / "data-checkout"
    engine = Path(runner.__file__).with_name("official_eval_engine.py")
    corsi_root = Path(corsi.__file__).resolve().parent.parent
    launches = []

    def official_cli(args, *, cwd, check, env=None):
        assert check
        launches.append(tuple(args[2:4]))
        if args[2] == "evaluation":
            assert Path(cwd) == harness
            config = Path(args[args.index("--config") + 1])
            model = json.loads(config.read_text())["models"]["candidate"]
            assert model["engine"] == "official_eval_engine:HarnessEngine"
            assert model["module_paths"] == [str(engine.parent), str(corsi_root)]
            report = Path(args[args.index("--output") + 1])
            report.mkdir()
            (report / "scores-hard.json").write_text(json.dumps({
                "metrics": {"hard_task_score": 0.75, "hard_valid_questions": 4},
            }))
            (report / "scores-soft.json").write_text(json.dumps({
                "metrics": {"soft_tv_valid_only": 0.3, "soft_valid": 5, "soft_rank_eligible": 5},
            }))
        else:
            assert Path(cwd) == data
            assert env["PYTHONPATH"].split(os.pathsep) == [
                str(engine.parent), str(corsi_root), str(data),
            ]
            if args[3] == "run":
                options = Path(args[args.index("--engine-options") + 1])
                config = json.loads(options.read_text())
                assert config["source_files"] == [str(engine)]
                assert config["factory"] == "official_eval_engine:DataEngine"
                Path(args[args.index("--out") + 1]).mkdir()
            else:
                report = Path(args[args.index("--run") + 1])
                (report / "scores.json").write_text(json.dumps({
                    "overall": {
                        "accuracy": 0.8, "correct": 4, "total": 5, "valid": 5,
                        "ece": 0.2, "brier": 0.1,
                    },
                }))

    monkeypatch.setattr(runner.subprocess, "run", official_cli)
    result = runner._eval_one_model(
        tag="evolved",
        model_id="candidate",
        model_dir=str(tmp_path / "base"),
        peft_adapter_dir=str(tmp_path / "adapter"),
        hjb_root=harness,
        djb_root=data,
        piccolo_root=tmp_path / "piccolo",
        results_dir=tmp_path / "results",
        python_exe=sys.executable,
    )
    assert launches == [
        ("evaluation", "predict"), ("datajevbench", "run"), ("datajevbench", "score"),
    ]
    assert result["harness_jev_bench"]["hard_accuracy"] == 0.75
    assert result["data_jev_bench"]["overall_accuracy"] == 0.8
