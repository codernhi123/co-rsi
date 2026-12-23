# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real verified training payload and trusted isolated judgement, no model calls."""

import os
from pathlib import Path

import pytest

from corsi.adapters.benchmark.spreadsheetbench import data
from corsi.adapters.benchmark.spreadsheetbench.benchmark import SpreadsheetBench
from corsi.application.experiment import plan_experiment
from corsi.contracts.benchmark import Task
from corsi.substrate.preparation import PreparationContext, ScoringContext
from tests.support.paths import PROJECT


@pytest.mark.replay_e2e
def test_binding_and_skill_scope(tmp_path):
    plan = plan_experiment(PROJECT / "examples/spreadsheetbench/tsi.yaml", tmp_path, operation="prepare")
    r = plan["recipe"]
    assert r["scope"]["editable"] == ["skills/spreadsheetbench/SKILL.md"]
    assert r["loop"]["max_attempts"] == 2
    assert r["evaluation"]["benchmark"]["use"] == "spreadsheetbench"
    assert r["orchestrator"]["operators"]["gate"]["config"]["quality_metric"] == "hard"


@pytest.mark.live_env
def test_verified_archive_and_training_submission(tmp_path, monkeypatch):
    cache = os.environ.get("CORSI_SHEET_CACHE")
    if not cache:
        pytest.skip("CORSI_SHEET_CACHE points to the existing pinned dataset cache")
    raw = data.sources(Path(cache), offline=True)
    destination = tmp_path / "dataset"
    data.write_dataset(destination, raw, counts=dict(train=2, val=1, test=1), seed=42)
    manifest = destination / "manifest.json"
    _, files = data.verified(manifest)
    members = data.selection(data.SIZES, 42)
    cases = list(data.cases(members, files[data.ARCHIVE]))
    assert len(cases) == 400
    assert sum(bool(ini and gold) for *_, (ini, gold) in cases) == 400
    run = tmp_path / "run"
    prepared = SpreadsheetBench.prepare(dict(manifest=str(manifest)), PreparationContext(run, "r", "p", None))
    grader = SpreadsheetBench.create(prepared, ScoringContext(prepared, {}, directory=run, run_id="r", root_id="root"))
    task = Task(**next(t for t in prepared["tasks"] if t["split"] == "train"))
    assert task.task_id == "31915"
    assert "golden" not in str(task.public_input)
    if os.environ.get("CORSI_SHEET_DOCKER") != "1":
        pytest.skip("Set CORSI_SHEET_DOCKER=1 to run two isolated submissions")
    positive = """
from openpyxl import load_workbook
from collections import Counter
from pathlib import Path
import os
assert not Path('/job/expected.xlsx').exists()
assert not any(k in os.environ for k in ['OPENAI_API_KEY', 'MODEL_NAME', 'DOCKER_HOST'])
book = load_workbook('/job/input.xlsx')
sheet = book['Sheet2']
total = Counter()
for item, price in sheet.iter_rows(min_row=2, max_col=2, values_only=True):
    if item is not None:
        total[item] += price or 0
for i in range(2, sheet.max_row + 1):
    sheet.cell(i, 3).value = total.pop(sheet.cell(i, 1).value, None)
book.save('/tmp/output.xlsx')
"""
    negative = "import shutil; shutil.copy('/job/input.xlsx', '/tmp/output.xlsx')"
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    for score, answer in enumerate((negative, positive)):
        monkeypatch.setenv("CORSI_EXECUTION_ID", f"verified-{score}")
        verdict = grader.grade(
            task,
            dict(task_id=task.task_id, content_id=task.content_id, repetition=0, answer=answer, status="completed"),
            timeout=90,
        )
        assert verdict["scores"] == {"hard": score}
        assert len(verdict["artifacts"]) == 1
    (destination / data.ARCHIVE).write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        data.verified(manifest)
