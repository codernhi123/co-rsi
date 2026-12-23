# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ACE derivation is Train-only and retains original task/output/private integrity."""

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from corsi.algorithm.ace.reflection_grading import PREFIX, ACEReflectionBenchmark, implementation
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import ScoringContext


@pytest.fixture
def scene(tmp_path):
    directory = tmp_path / "runtime"
    directory.mkdir()

    def write_json(name, value):
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False))
        return dict(path=name, sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    paths = {}
    for split in ("train", "val", "test"):
        path = tmp_path / (split + ".jsonl")
        path.write_text(
            json.dumps(
                dict(
                    task_id=split,
                    group=split,
                    prompt="Original question " + split + " 中文",
                    expected="42",
                )
            )
            + "\n"
        )
        paths[split] = str(path)
    config = ACEReflectionBenchmark.resolve_config(
        dict(
            benchmark=dict(
                module="tests.support.benchmarks.reference_answer",
                name="ReferenceAnswerBenchmark",
                config=paths,
            )
        ),
        base_dir=tmp_path,
    )
    prepared = ACEReflectionBenchmark.prepare(config, SimpleNamespace(write_json=write_json))
    context = ScoringContext(prepared, config, directory=directory, run_id="run", root_id="root")
    grader = ACEReflectionBenchmark.create(prepared, context)
    return grader, {t["task_id"]: Task(**t) for t in prepared["tasks"]}, prepared


def test_ace_rejects_inner_factory_that_returns_another_class(scene, monkeypatch):
    grader, _, prepared = scene
    inner = type(grader.inner)
    monkeypatch.setattr(
        inner, "create", classmethod(lambda cls, prepared, context: SimpleNamespace(grade=grader.inner.grade))
    )
    with pytest.raises(ValueError, match="must return an instance of the selected Benchmark"):
        ACEReflectionBenchmark.create(prepared, grader.context)


def reflected(task):
    public = dict(task.public_input)
    public["prompt"] = PREFIX + "Check evidence carefully.\n" + public["prompt"]
    identity = hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()
    return replace(task, public_input=public, content_id=identity)


def answer(task):
    return dict(
        status="completed",
        snapshot_id="root",
        elapsed=0.0,
        payload=None,
        artifacts=[],
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=task.repetition,
        answer="42",
    )


def test_original_and_unicode_reflected_train_use_same_private_answer(scene):
    grader, tasks, prepared = scene
    for task in tasks.values():
        assert grader.grade(task, answer(task), timeout=1)["scores"]["correct"] == 1
    task = replace(reflected(tasks["train"]), repetition=2)
    evidence = answer(task)
    before = deepcopy(evidence)
    result = grader.grade(task, evidence, timeout=1)
    assert result["scores"] == dict(correct=1)
    assert prepared["conditions"]["metrics"]["tokens"]["source"] == "observed_execution_tokens"
    assert evidence == before and task.content_id != tasks["train"].content_id


def test_current_ace_retry_tasks_retain_identity_and_private_grading_integrity(scene):
    from corsi.algorithm.ace.orchestrator import _retry_tasks

    grader, tasks, prepared = scene
    directory = grader.context.directory
    before_tasks = deepcopy(tasks)
    before_files = {
        path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob("*") if path.is_file()
    }
    retries = _retry_tasks(
        SimpleNamespace(tasks=tuple(tasks.values())),
        ["train"],
        "Check supplied evidence carefully.",
    )
    for task in retries:
        original = tasks[task.task_id]
        assert task.content_id == original.content_id
        if task.split == "train":
            assert (
                task.public_input["prompt"]
                == PREFIX + "Check supplied evidence carefully.\n" + original.public_input["prompt"]
            )
        else:
            assert task == original
        evidence = answer(task)
        before_output = deepcopy(evidence)
        assert grader.grade(task, evidence, timeout=1)["scores"]["correct"] == 1
        assert evidence == before_output
    assert tasks == before_tasks
    assert before_files == {
        path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob("*") if path.is_file()
    }


def test_reflected_scoring_preserves_each_existing_benchmark_protocol(scene):
    module, name = "searchqa", "SearchQA"
    grader, tasks, prepared = scene
    cls = implementation(dict(module=f"corsi.adapters.benchmark.{module}.benchmark", name=name, config={}))
    directory = grader.context.directory
    original_ref = prepared["conditions"]["grading"]["answers"]
    path = directory / original_ref["path"]
    answers = json.loads(path.read_text())
    for row in answers.values():
        row.update(
            grading="aime" if module == "aime" else cls.scoring,
            expected="42" if module == "aime" else json.dumps(["42"]),
        )
    path.write_text(json.dumps(answers))
    reference = dict(original_ref, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    inner_prepared = deepcopy(prepared)
    inner_prepared["private_artifacts"][0] = reference
    inner_prepared["conditions"].update(grader_id=cls.grader_id, metrics=cls.metrics)
    inner_prepared["conditions"]["grading"]["answers"] = reference
    inner_context = ScoringContext(inner_prepared, {}, directory=directory, run_id="run", root_id="root")
    grader.inner = cls.create(inner_prepared, inner_context)
    original = tasks["train"]
    retry = reflected(original)
    first = grader.grade(original, answer(original), timeout=1)["scores"]
    second = grader.grade(retry, answer(retry), timeout=1)["scores"]
    assert first == second and second["correct"] == 1
    wrong_answer = dict(answer(original), answer="certainly wrong")
    assert grader.grade(original, wrong_answer, timeout=1)["scores"]["correct"] == 0

    altered_split = replace(original, split="val")
    with pytest.raises(AdapterError, match="Grading task identity mismatch") as mismatch:
        grader.inner.grade(altered_split, answer(altered_split), timeout=1)
    assert mismatch.value.fatal

    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(AdapterError, match="Private grading artifact changed") as tamper:
        grader.grade(original, answer(original), timeout=1)
    assert tamper.value.fatal


@pytest.mark.parametrize(
    "case",
    [
        "val",
        "answers_tampered",
    ],
)
def test_invalid_identity_or_derivation_is_fatal(scene, case):
    grader, tasks, prepared = scene
    task = reflected(tasks[case] if case == "val" else tasks["train"])
    if case == "answers_tampered":
        reference = prepared["conditions"]["grading"]["answers"]
        (grader.context.directory / reference["path"]).write_text("{}")
    evidence = answer(task)
    with pytest.raises(AdapterError) as failure:
        grader.grade(task, evidence, timeout=1)
    assert failure.value.fatal


def test_retired_grader_module_is_rejected_when_wrapped(tmp_path):
    module = "corsi.adapters.benchmark.context_qa.nq"
    from corsi.algorithm.ace.reflection_grading import ACEReflectionBenchmark

    with pytest.raises((ModuleNotFoundError, ValueError), match="corsi.adapters.benchmark"):
        ACEReflectionBenchmark.resolve_config(
            dict(
                benchmark=dict(
                    module=module,
                    name="NaturalQuestions",
                    config={"manifest": "dataset/manifest.json"},
                )
            ),
            base_dir=tmp_path,
        )
