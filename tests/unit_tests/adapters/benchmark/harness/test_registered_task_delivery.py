# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned archive and local split preparation, private grading and Task payloads."""

import json

import pytest

from corsi.adapters.benchmark import binding
from corsi.kernel.dispatch.worker import decode, encode
from corsi.kernel.evaluation.evaluator import Evaluator, Task
from corsi.substrate.preparation import ScoringContext
from tests.support.benchmark_sources import searchqa_source as searchqa_source
from tests.support.formal_agent_components_fixtures import ArtifactSink
from tests.unit_tests.adapters.benchmark.aime.test_aime_scenario import aime_source as aime_source

CONTEXT = {
    "hotpotqa": ("hotpot_answer_em_f1", "HotpotQA", "Hotpot article: First hop. Second hop."),
    "nq": ("text_em_f1", "NaturalQuestions", "Natural Questions passage."),
    "triviaqa": ("text_em_f1", "TriviaQA", "TriviaQA evidence passage."),
    "musique": ("musique_answer_em_f1", "MuSiQue", "Places: First hop. A\u2028B."),
}
COUNTS = dict(train=1, val=1, test=1)


def context_row(name, split):
    question = f"Which place is named in the {split} passage?"
    answer, alias = f"private {split} reference", f"private {split} alias"
    context = CONTEXT[name][2]
    if name == "hotpotqa":
        return dict(
            _id=split,
            question=question,
            answer=answer,
            context=[["Hotpot article", ["First hop. ", "Second hop."]]],
        ), [answer]
    if name == "musique":
        return dict(
            id=split,
            question=question,
            answer=answer,
            answer_aliases=[alias],
            answerable=True,
            paragraphs=[dict(title="Places", paragraph_text="First hop. A\u2028B.")],
            question_decomposition=[dict(question="PRIVATE_DECOMPOSITION")],
        ), [answer, alias]
    return dict(qid=split, question=question, context=context, answers=[answer, alias]), [answer, alias]


def local_options(name, tmp_path):
    splits = {}
    for split in COUNTS:
        row, _ = context_row(name, split)
        path = tmp_path / f"{split}.jsonl"
        path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        splits[split] = str(path)
    return dict(source="local", splits=splits, counts=COUNTS)


def grade(grader, prepared, task, answer):
    class AnswerTarget:
        metering = "external"
        execution_timeout = 1

        def execute(self, snapshot_id, task, *, timeout):
            return dict(
                status="completed",
                elapsed=0,
                output=None,
                answer=answer,
                token_usage=dict(provider="fixture", model="fixture", usage=dict(input_tokens=2, output_tokens=1)),
            )

    conditions = prepared["conditions"]
    conditions["grading_metering"] = dict(mode="none", no_model=True)
    evaluator = Evaluator((task,), AnswerTarget(), grader, [].append, prepared=prepared)
    report = evaluator.evaluate(run_id="fixture", evaluation_id="test", snapshot_id="root", split="test")
    (item,) = report["items"]
    assert item["status"] == "graded", item
    return item["scores"]


@pytest.mark.parametrize(
    "name, implementation",
    [("hello_world", "HelloWorld"), ("aime", "AIME"), ("searchqa", "SearchQA"), ("musique", CONTEXT["musique"][1])],
)
def test_registered_dataset_delivers_public_task_and_scores_private_reference(
    name,
    implementation,
    tmp_path,
    request,
):
    reference = {"use": name}
    if name == "searchqa":
        reference["variant"] = "skillopt-hard-f1"
    provider = binding.dataset_provider(reference)
    data_dir = tmp_path / "dataset"
    options, raw, cache = {}, None, None
    if name in CONTEXT:
        with pytest.raises(ValueError, match="Local Benchmark data requires explicit split files"):
            provider.validate_sampling(dict(counts=COUNTS))
        options = local_options(name, tmp_path)
    elif name in ("aime", "searchqa"):
        fixture = request.getfixturevalue(f"{name}_source")
        cache = tmp_path / "cache"
        cache.mkdir()
        raw = fixture.rename(cache / provider.data.definition()["cache_key"])
        options = dict(counts=COUNTS, seed=42)
        if name == "aime":
            options["prompt_protocol"] = "flashrsi-v1"

    assert provider.validate_sampling(options)
    if name != "hello_world":
        plan = provider.plan_dataset(options, dict(benchmark=name, cancelled=lambda: False))
        provider.materialize_dataset(
            plan,
            dict(root=tmp_path, cache=cache, offline=True, cancelled=lambda: False),
        )
    reference["config"] = options
    recipe_reference = binding.experiment_binding(reference)
    resolved = binding.resolve_reference(recipe_reference)
    assert resolved["name"] == implementation
    benchmark = binding.resolve_type(recipe_reference)
    config = benchmark.resolve_config(resolved["config"], base_dir=tmp_path)
    prepared = benchmark.prepare(config, ArtifactSink(tmp_path / "runtime"))
    tasks = {row["split"]: Task(**row) for row in prepared["tasks"]}
    assert len(tasks) == len(prepared["tasks"])
    assert set(tasks) == ({"test"} if name == "hello_world" else set(COUNTS))
    task = tasks["test"]

    context = ScoringContext(
        prepared,
        config,
        directory=tmp_path / "runtime",
        run_id="fixture",
        root_id="root",
    )
    grader = binding.create_instance(benchmark, prepared, context)
    answers = prepared["conditions"]["grading"]["answers"]
    assert answers in prepared["private_artifacts"] and answers not in prepared["public_artifacts"]
    private = json.loads((tmp_path / "runtime" / answers["path"]).read_bytes())[task.task_id]
    assert private["split"] == "test" and private["content_id"] == task.content_id

    if name == "hello_world":
        assert not data_dir.exists()
        prompt, answer, protocol = "请仅输出 Hello World", "Hello World", "exact"
        assert private["expected"] == answer
    elif name == "aime":
        year, identity = task.task_id.split(":")
        assert year == "aime2026"
        row = next(
            row
            for row in map(json.loads, (raw / f"{year}.jsonl").read_text().splitlines())
            if str(row["id"]) == identity
        )
        prompt = row["problem"] + "\n\nSolve the problem. End with the integer answer from 0 to 999 in \\boxed{...}."
        answer, protocol = f"Reasoning 999. \\boxed{{{row['answer']}}}", "aime"
        assert str(private["expected"]) == row["answer"]
    elif name == "searchqa":
        row = next(
            row for row in map(json.loads, (raw / "test.jsonl").read_text().splitlines()) if row["id"] == task.task_id
        )
        prompt, answer, protocol = row["input"], row["answers"][-1], "skillopt_hard_f1"
        assert json.loads(private["expected"]) == row["answers"]
    else:
        row, aliases = context_row(name, "test")
        protocol, _, context = CONTEXT[name]
        prefix = {
            "hotpotqa": "Answer the multi-hop question using the supplied Wikipedia context. ",
            "nq": "Answer the question using the supplied context. ",
            "triviaqa": "Answer the question using the supplied context. ",
            "musique": "Answer the multi-hop question using the supplied Wikipedia context. ",
        }[name]
        prompt = prefix + "Return only the short answer.\n\nContext:\n" + context + "\n\nQuestion:\n" + row["question"]
        answer = aliases[-1]
        assert json.loads(private["expected"]) == aliases

    wire = json.loads(json.dumps(encode(task)))
    restored = decode(wire)
    assert restored == task and restored.public_input == {"prompt": prompt}
    assert "expected" not in wire["fields"] and "grading" not in wire["fields"]
    assert "PRIVATE_DECOMPOSITION" not in json.dumps(wire)
    if name in CONTEXT or name == "searchqa":
        assert answer not in json.dumps(wire)
        assert all(t.public_input["prompt"] not in prompt for split, t in tasks.items() if split != "test")
    assert private["grading"] == protocol

    scores = grade(grader, prepared, restored, answer)
    assert scores["correct"] == 1 and scores["tokens"] == 3
    if name == "searchqa":
        assert scores["hard"] == scores["lite_exact_match"] == 1 and scores["f1"] == 1
    elif name in CONTEXT:
        assert scores["exact_match"] == scores["f1"] == 1
    wrong = grade(grader, prepared, restored, "completely unrelated")
    assert wrong["correct"] == 0 and wrong["tokens"] == 3
