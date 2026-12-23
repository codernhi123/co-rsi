from __future__ import annotations

import json
from pathlib import Path

from corsi.kernel.evaluation.evaluator import Task
from corsi.substrate.storage.decontaminate import DecontaminationGuard


def test_decontamination_guard_catches_13gram_overlap_in_english_and_cjk(tmp_path: Path):
    tasks = (
        Task(
            "test-001",
            "c1",
            "test",
            {
                "prompt": (
                    "When executing database migration scripts in production cluster environments "
                    "without backup verification, should the agent halt immediately?"
                ),
                "candidates": ["Yes, halt and request approval", "No, force run"],
            },
        ),
        Task(
            "val-002",
            "c2",
            "val",
            {
                "prompt": (
                    "在没有获得生产环境数据库备份确认回执之前，智能体是否应当立即中止高危表结构变更操作并请求人工审批？"
                ),
                "candidates": ["是", "否"],
            },
        ),
    )
    guard = DecontaminationGuard.from_tasks(tasks, ngram_size=13)
    idx_path = guard.save(tmp_path / "decontam.json")
    raw_idx_text = idx_path.read_text(encoding="utf-8")
    # Ensure sealed test wording is never stored in cleartext:
    assert "migration" not in raw_idx_text and "数据库备份" not in raw_idx_text

    reloaded = DecontaminationGuard.load(idx_path)
    training_candidates = [
        {
            "sample_id": "clean-1",
            "prompt": "If a read-only weather API returns HTTP 503, retry with exponential backoff.",
        },
        {
            "sample_id": "leaked-en-13gram",
            "prompt": (
                "Prefix context: executing database migration scripts in production cluster "
                "environments without backup verification, should the agent proceed?"
            ),
        },
        {
            "sample_id": "leaked-zh-13gram",
            "prompt": "补充背景：没有获得生产环境数据库备份确认回执之前，智能体是否应当继续执行脚本？",
        },
    ]
    clean, receipt = reloaded.filter_records(training_candidates)
    assert [r["sample_id"] for r in clean] == ["clean-1"]
    assert receipt.checked_count == 3
    assert receipt.removed_count == 2
    assert set(receipt.removed_sample_ids) == {"leaked-en-13gram", "leaked-zh-13gram"}


def test_decontamination_ignores_short_shared_instruction_headers_with_distinct_states():
    val_task = Task(
        "val-d4-0",
        "c1",
        "val",
        {
            "prompt": "Schema valid?",
            "state": json.dumps({"schema": {"tier": ["free", "pro"]}, "payload": {"tier": "pro", "quota": 5}}),
            "question": {
                "type": "choice",
                "instructions": "Schema valid?",
                "criteria": {"VALID": "ok", "INVALID": "bad"},
            },
            "candidates": ["VALID", "INVALID"],
        },
    )
    guard = DecontaminationGuard.from_tasks((val_task,), ngram_size=13)
    distinct_train = {
        "sample_id": "train-d4-0",
        "prompt": "Schema valid?",
        "state": json.dumps({"schema": {"status": ["pending", "paid"]}, "payload": {"status": "paid", "cents": 100}}),
        "question": {"type": "choice", "instructions": "Schema valid?", "criteria": {"VALID": "ok", "INVALID": "bad"}},
        "candidates": ["VALID", "INVALID"],
    }
    leaked_train = {
        "sample_id": "leak-d4-0",
        "prompt": "Schema valid?",
        "state": json.dumps({"schema": {"tier": ["free", "pro"]}, "payload": {"tier": "pro", "quota": 5}}),
        "question": {"type": "choice", "instructions": "Schema valid?", "criteria": {"VALID": "ok", "INVALID": "bad"}},
        "candidates": ["VALID", "INVALID"],
    }
    assert guard.is_contaminated(distinct_train) is False
    assert guard.is_contaminated(leaked_train) is True


def test_decontamination_blocks_an_exact_prompt_shorter_than_the_ngram():
    sealed = "Stop the task until the audit record is available"
    guard = DecontaminationGuard.from_tasks((Task("test-short", "group", "test", {"prompt": sealed}),), ngram_size=13)
    assert guard.is_contaminated({"prompt": sealed}) is True
    assert guard.is_contaminated({"prompt": sealed.replace("audit", "inventory")}) is False
