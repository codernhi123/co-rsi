from __future__ import annotations

import json
import sys
from importlib.util import find_spec
from pathlib import Path

import pytest

pytestmark = pytest.mark.live_env


def test_run_smoke_mock_end_to_end(tmp_path: Path, monkeypatch):
    for package in ("torch", "verl"):
        if find_spec(package) is None:
            pytest.skip(f"The offline verl smoke requires {package}")
    from tests.acceptance.causal_verl_smoke.run_verl_e2e_smoke import run_smoke

    monkeypatch.setenv("CORSI_VERL_WORKER_MODE", "mock")
    summary = run_smoke(
        work_dir=tmp_path / "smoke",
        base_model="Qwen/Qwen3.5-4B",
        verl_python=sys.executable,
        backend="mock_causal_lm",
        max_steps=2,
        group_size=2,
    )
    assert summary["rollout_count"] == 8
    assert summary["prefix_all_valid"] is True
    assert summary["decontamination_removed"] == 0
    assert summary["completed_steps"] == 2
    assert summary["output_model_ref"]["format"] == "peft_lora"
    assert summary["metrics"]["used_verl_dataproto"] == 1.0
    assert [row["task_id"] for row in summary["after_val"]] == ["v1", "v2"]
    for row in summary["after_val"]:
        assert row["answer"] == "<answer>mock:qwen3.5-4b-verl-smoke-step1</answer>"
    report_path = tmp_path / "smoke" / "verl_e2e_smoke_summary.json"
    assert json.loads(report_path.read_text(encoding="utf-8")) == summary
