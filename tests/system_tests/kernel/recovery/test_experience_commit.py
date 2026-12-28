# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Experience must survive rejection/recovery and actually reach the next mutator."""

import json
import os

import pytest

from tests.unit_tests.orchestration.common.experience.history_pipeline import make

pytestmark = [pytest.mark.skipif(os.name != "posix", reason="Managed Kernel requires POSIX"), pytest.mark.replay_e2e]


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize("mode", ["facts", "model"])
def test_rejected_round_is_visible_next_round_and_survives_resume(tmp_path, mode):
    kernel, root = make(tmp_path, mode)
    result = kernel.run(root)
    assert result["reason"] == "attempt_limit"
    log = [json.loads(x) for x in (tmp_path / "history-input.jsonl").read_text().splitlines()]
    assert log[0] == []
    assert len(log[1]) == 1
    assert log[1][0]["kind"] == "pitfall"
    assert "attempt-0" in log[1][0]["summary"] and "rejected_gate" in log[1][0]["summary"]
    assert root.snapshot_id in log[1][0]["evidence_ids"]
    assert "not visible" not in log[1][0]["summary"]
    assert "parent-val" not in log[1][0]["summary"]
    assert "candidate-val" not in log[1][0]["summary"]
    records = kernel.archive.query(kind="experience_recorded")
    assert len(records) == 2
    text = (kernel.archive.directory / "experience/HISTORY.md").read_text()
    assert "attempt-0" in text and "attempt-1" in text
    evidence = json.loads((kernel.archive.directory / "experience/attempt-0-input.json").read_text())
    assert "not visible" not in json.dumps(evidence)
    assert any(e["split"] == "val" for e in evidence["evaluations"])
    assert all(e["split"] != "test" for e in evidence["evaluations"])
    assert all("items" not in e and "calls" not in e for e in evidence["evaluations"])
    (kernel.archive.directory / "experience/HISTORY.md").unlink()
    kernel.run(root)
    assert len(kernel.archive.query(kind="experience_recorded")) == 2
    assert len(kernel.run_state.insights()) == 2
    assert (kernel.archive.directory / "experience/HISTORY.md").read_text() == text
    assert len((tmp_path / "history-input.jsonl").read_text().splitlines()) == 2
    if mode == "model":
        prompt_lines = (tmp_path / "summary-model.jsonl").read_text().splitlines()
        assert len(prompt_lines) == 2
        prompt_contents = [json.loads(line)[-1]["content"] for line in prompt_lines]
        assert all("parent-val" not in content and "candidate-val" not in content for content in prompt_contents)
        assert all('"split": "val"' not in content for content in prompt_contents)
        assert all(ev["split"] == "train" for content in prompt_contents for ev in json.loads(content)["evaluations"])
        assert "本轮调整" in text
        assert "本轮调整" in log[1][0]["summary"]
        assert kernel.meter.summary(purpose="experience")["known_calls"] == 2
