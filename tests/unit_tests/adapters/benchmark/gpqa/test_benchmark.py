"""Offline synthetic unit tests for the GPQA benchmark adapter and answer parser."""

import json

import pytest

from corsi.adapters.benchmark.gpqa import data
from corsi.adapters.benchmark.gpqa.benchmark import GPQA, parse_answer
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import ScoringContext
from tests.support.formal_agent_components_fixtures import ArtifactSink


def _synthetic_splits():
    prompt = "Synthetic question {}?\n(A) x\n(B) y\n(C) z\n(D) w"
    return {"dataset": "gpqa", "version": "synthetic-v1"}, {
        role: [{"task_id": f"gpqa:{role}:1", "prompt": prompt.format(i), "answer": ans}]
        for i, (role, ans) in enumerate((("train", "B"), ("val", "C"), ("test", "D")), 1)
    }


@pytest.fixture
def gpqa_scorer(tmp_path, monkeypatch):
    monkeypatch.setattr(data, "verified_splits", lambda path: _synthetic_splits())
    cfg = GPQA.resolve_config({"manifest": "dataset/manifest.json"}, base_dir=tmp_path)
    prepared = GPQA.prepare(cfg, ArtifactSink(tmp_path))
    ctx = ScoringContext(prepared, cfg, directory=tmp_path, run_id="test", root_id="root")
    return tmp_path, cfg, prepared, ctx, GPQA.create(prepared, ctx), Task(**prepared["tasks"][0])


_REASONING_B = (
    "**B**|**Final answer: B**|**Final answer: B**.|**Final answer:** (B)|**Final answer**: **B**|"
    "Final answer: **B**|Final answer: \\boxed{B}|\\boxed{B}"
).split("|")
VALID_ANSWER_CASES = [
    *[(s, s.strip("() .").upper()) for s in ("A", "b", "C.", "  d.  ", "(A)", "(b).", " (C) ")],
    *[(f"{prefix}Final answer: B", "B") for prefix in ("", "- ", "> ", "1. ", "Therefore the ", "> - ")],
    ("My final answer: B", "B"), ("The final answer: (c).", "C"), ("Therefore, my final answer:\n**D**", "D"),
    ("Final answer:\nB", "B"),
    ("**Final answer:**\n\n**B**", "B"),
    ("> Final answer:\n> B", "B"),
    ("final answer: (c).", "C"),
    ("Eliminate A and D.\nChoose B.\nFinal answer: B.", "B"),
    ("Consider A or C.\nFINAL ANSWER: (d)", "D"),
    ("Reasoning about A.\nB", "B"),
    ("Reasoning about A.\n(C).", "C"),
    *[(f"Reasoning...\n{tail}", "B") for tail in _REASONING_B],
    ("Reasoning...\nFinal answer: `C`", "C"),
    ("Reasoning...\n### Final answer: D", "D"),
    ("Reasoning...\nFinal answer: $\\boxed{(c)}$.", "C"),
    ("Reasoning...\n$\\boxed{\\text{D}}$.", "D"),
    ("Final answer: A\nFinal answer: A", "A"),
    ("- **A**\nToo small.\n- **B**\nMatches.\nFinal answer: B", "B"),
    ("### A\nThis option fails conservation.\n### B\nThis matches.\nFinal answer: B", "B"),
    ("**A**\nToo small by a factor of two.\n**B**\nMatches the derivation.\nFinal answer: B", "B"),
    ("### (A)\nIncorrect units.\n### (C)\nCorrect.\nC", "C"),
    ("**(A)**\nEliminated.\n**(D)**\nValid.\n\\boxed{D}", "D"),
    ("__A__\nWrong sign.\n__B__\nRight sign.\nB", "B"),
    ('Follow the form "Final answer: A".\nFinal answer: B', "B"),
]
_BAD_SINGLE = (
    "|   |E|(E)|Final answer: E|\\boxed{E}|A or B|A, B|AB|(A) (B)|Final answer: A or B|Final answer: A, B|"
    "Final answer: **A** or **B**|\\boxed{A} \\boxed{B}|The answer is A.|Option B looks right.|Final answer: A..."
).split("|")
_BAD_CONFLICTS_TO_B = (
    "Final answer: A|(A)|### A|**A**\n**B**\nMatches derivation.|### Final answer: A\nActually let me recheck.|"
    "\\boxed{A}\nActually let me recheck.|### \\boxed{A}\nOption A fails.|**Final answer: A** (because X)|"
    "__Final answer: A__ (note)|`Final answer: A` (note)|- Final answer: A|1. Final answer: A|"
    "> Final answer: A|> - **Final answer: A**|Therefore, Final answer: A"
).split("|")
INVALID_ANSWER_CASES = [
    *_BAD_SINGLE, "Eliminate:\n- B", "Options:\n1. A",
    "Final answer:\n**A**\nExplanation\nFinal answer: B",
    "Final answer:\nA or B\nB",
    "Therefore the final answer: A or B",
    "Final answer: A and final answer: B",
    "Not the final answer: B", "Not my final answer: B", '"My final answer: B"',
    "Not my final answer:\nB", "Not the final answer:\nB",
    "My final answer: A or B", "My final answer: A\nFinal answer: B",
    "Final answer: A\n- B",
    "Here is \\boxed{A} in the middle.\nSo option B is wrong.",
    "Let A = 5 and \\boxed{B} = 10.",
    "Final answer: B\nWait, maybe C",
    "Final answer: A\nB", "A\nB", "**B**\nA",
    "Final answer: A\n\\boxed{B}",
    "**Final answer: A**\n**Final answer: B**",
    "Final answer: A or B\nFinal answer: A",
    "**Final answer: A** or **B**\nFinal answer: A",
    "A\nOption A fails.\nB",
    *[f"{lead}\nFinal answer: B" for lead in _BAD_CONFLICTS_TO_B],
]


@pytest.mark.parametrize(("raw", "expected"), VALID_ANSWER_CASES)
def test_parse_answer_valid(raw, expected):
    assert parse_answer(raw) == expected


@pytest.mark.parametrize("raw", INVALID_ANSWER_CASES)
def test_parse_answer_rejects_invalid_or_ambiguous(raw):
    assert parse_answer(raw) is None


def test_prepare_privacy_and_strict_grading(gpqa_scorer):
    _, cfg, prepared, _, scorer, task = gpqa_scorer
    assert GPQA.input_resources(cfg) == [{"field": "manifest", "path": cfg["manifest"], "kind": "file"}]
    assert prepared["public_artifacts"] == []
    assert prepared["conditions"]["primary_metric"] == "correct"
    assert set(prepared["conditions"]["metrics"]) == {"correct", "tokens"}
    assert all(set(record["public_input"]) == {"prompt"} for record in prepared["tasks"])
    assert '"answer"' not in json.dumps(prepared["tasks"])

    def grade(answer):
        return scorer.grade(task, {"status": "completed", "answer": answer}, timeout=10)

    assert grade("B") == {"scores": {"correct": 1}, "artifacts": []}
    assert grade("(b).") == {"scores": {"correct": 1}, "artifacts": []}
    assert grade("Check A and C.\nFinal answer: B.") == {"scores": {"correct": 1}, "artifacts": []}
    assert grade("A") == {"scores": {"correct": 0}, "artifacts": []}
    assert grade("Maybe B or C") == {"scores": {"correct": 0}, "artifacts": []}
    assert grade("Option B is best.") == {"scores": {"correct": 0}, "artifacts": []}


def test_grade_errors_on_incomplete_mismatch_or_tampering(gpqa_scorer):
    tmp_path, _, prepared, ctx, scorer, task = gpqa_scorer

    for bad_result in ({"status": "failed", "answer": "B"}, {"status": "completed", "answer": None}):
        with pytest.raises(AdapterError) as exc_info:
            scorer.grade(task, bad_result, timeout=10)
        assert exc_info.value.fatal

    wrong_split = Task(task.task_id, task.content_id, "val", task.public_input)
    with pytest.raises(AdapterError) as exc_info:
        scorer.grade(wrong_split, {"status": "completed", "answer": "B"}, timeout=10)
    assert exc_info.value.fatal and "identity mismatch" in str(exc_info.value)

    wrong_content = Task(task.task_id, "0" * 64, task.split, task.public_input)
    with pytest.raises(AdapterError) as exc_info:
        scorer.grade(wrong_content, {"status": "completed", "answer": "B"}, timeout=10)
    assert exc_info.value.fatal and "identity mismatch" in str(exc_info.value)

    artifact = tmp_path / prepared["private_artifacts"][0]["path"]
    artifact.write_bytes(b"{}")
    with pytest.raises(AdapterError) as exc_info:
        scorer.grade(task, {"status": "completed", "answer": "B"}, timeout=10)
    assert exc_info.value.fatal and "digest" in str(exc_info.value).lower()
    assert str(tmp_path) not in str(exc_info.value)

    artifact.unlink()
    with pytest.raises(AdapterError) as exc_info:
        scorer.grade(task, {"status": "completed", "answer": "B"}, timeout=10)
    assert exc_info.value.fatal and str(tmp_path) not in str(exc_info.value)

    bad_prepared = {**prepared, "conditions": {**prepared["conditions"], "grader_id": "gpqa:other"}}
    with pytest.raises(ValueError, match="conditions"):
        GPQA.create(bad_prepared, ctx)


def test_prepare_rejects_invalid_rows(tmp_path, monkeypatch):
    bad_splits = {"train": [{"task_id": "gpqa:1", "prompt": "Q?", "answer": "b"}], "val": [], "test": []}
    monkeypatch.setattr(data, "verified_splits", lambda path: ({"dataset": "gpqa"}, bad_splits))
    cfg = GPQA.resolve_config({"manifest": "dataset/manifest.json"}, base_dir=tmp_path)
    with pytest.raises(ValueError, match="answer"):
        GPQA.prepare(cfg, ArtifactSink(tmp_path))


@pytest.mark.parametrize("answer", [
    "I will end with `Final answer: A`.\nFinal answer: B",
    "End with Final answer: A, B, C, or D.\nFinal answer: B",
    "Therefore, **Final answer: B**", "Therefore, the **Final answer: B**",
    "Thus, the final answer: B", "***Final answer: B***", "Final answer:\nFinal answer: B",
])
def test_explicit_conclusions_after_format_examples(answer):
    assert parse_answer(answer) == "B"


@pytest.mark.parametrize("answer", [
    "Final answer: A\nThus, the final answer: B", "***Final answer: A***\nFinal answer: B",
    "- ***Final answer:*** E\nFinal answer: B", "> *Final answer:* E\nFinal answer: B",
    "### `Final answer:` E\nFinal answer: B", "Thus, *Final answer:* E\nFinal answer: B",
    "Final answer: A, B\nFinal answer: B", "Final answer:\nFinal answer: B or A",
    "Not the final answer:\nB", "Final answer: A\nFinal answer:\nFinal answer: B",
])
def test_conflicting_conclusions(answer):
    assert parse_answer(answer) is None
