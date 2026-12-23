# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source-preserving SearchQA preparation and two intentionally distinct scorers."""

import json
import random

import pytest

from corsi.adapters.benchmark.searchqa import data as data
from corsi.adapters.benchmark.searchqa.benchmark import SearchQA, SearchQAText
from corsi.adapters.benchmark.searchqa.scoring import metrics
from tests.support.benchmark_sources import searchqa_source as searchqa_source_fixture


def test_native_roles_aliases_context_and_flashrsi_sampling(searchqa_source, tmp_path):
    config = dict(counts=dict(train=2, val=2, test=3), seed=42)
    manifest, files, _ = data.build(searchqa_source, **config)
    full, _, _ = data.build(searchqa_source, counts=dict.fromkeys(data.ROLES, "all"), seed=42)
    assert full["counts"] == dict(train=4, val=4, test=5)
    assert manifest == data.build(searchqa_source, **config)[0]
    indices = sorted(random.Random(42).sample(range(4), 2))
    assert manifest["members"]["train"] == [f"train-{i}" for i in indices]
    row = json.loads(files["train.jsonl"].splitlines()[0])
    source_row = json.loads((searchqa_source / "train.jsonl").read_text().splitlines()[indices[0]])
    assert row["prompt"] == source_row["input"]
    assert json.loads(row["expected"]) == source_row["answers"]
    assert all(x.startswith("dev-") for x in manifest["members"]["val"])
    assert all(x.startswith("test-") for x in manifest["members"]["test"])
    root = tmp_path / "dataset"
    data.write_dataset(root, searchqa_source, **config)
    assert data.verify_dataset(root / "manifest.json") == manifest
    (root / "val.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        data.verify_dataset(root / "manifest.json")
    p = root / "manifest.json"
    manifest_data = json.loads(p.read_text())
    manifest_data["scoring"] = "text_em_f1"
    p.write_text(json.dumps(manifest_data))
    with pytest.raises(ValueError, match="changed"):
        data.verify_dataset(p)
    (searchqa_source / "train.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        data.build(searchqa_source, counts=dict(train=1, val=1, test=1), seed=0)


@pytest.mark.parametrize(
    "answer,aliases,hard,f1",
    [
        ("Reasoning\n<ANSWER>The Nile!</ANSWER>", ["Nile", "river"], 1, 1),
        ("ＬＯＮＤＯＮ", ["London"], 0, 0),
    ],
)
def test_paper_protocol_answer_extraction_and_alias_max(answer, aliases, hard, f1):
    actual = SearchQA.score_answer(answer, json.dumps(aliases), "skillopt_hard_f1")
    assert actual["correct"] == actual["hard"] == hard
    assert actual["f1"] == pytest.approx(f1)


def test_lite_unicode_and_blank_semantics_are_distinct():
    assert metrics("ＬＯＮＤＯＮ", ["London"], lite=True)["exact_match"] == 1
    assert metrics("", ["The"], lite=True) == dict(exact_match=0, f1=0)
    assert SearchQAText.score_answer("The river", '["river"]', "text_em_f1")["correct"] == 1
    with pytest.raises(ValueError, match="protocol"):
        SearchQA.score_answer("42", '["42"]', "text_em_f1")


__all__ = ["searchqa_source_fixture"]


@pytest.mark.parametrize("enabled", [True])
def test_train_reference_feedback_is_explicit_and_never_exposes_validation_or_test(searchqa_source, tmp_path, enabled):
    from corsi.contracts.benchmark import Task
    from corsi.substrate.preparation import ScoringContext
    from tests.support.formal_agent_components_fixtures import ArtifactSink

    dataset = tmp_path / "dataset"
    data.write_dataset(dataset, searchqa_source, counts=dict(train=1, val=1, test=1), seed=42)
    raw = dict(source="skillopt2000", manifest=str(dataset / "manifest.json"), train_reference_feedback=enabled)
    provider = data.SKILLOPT_DATASET
    assert provider.recipe_config(raw)["train_reference_feedback"] is enabled
    assert provider.experiment_config(raw)["train_reference_feedback"] is enabled
    config = SearchQA.resolve_config(raw, base_dir=tmp_path)
    prepared = SearchQA.prepare(config, ArtifactSink(tmp_path / "runtime"))
    context = ScoringContext(prepared, config, directory=tmp_path / "runtime", run_id="fixture", root_id="root")
    grader = SearchQA.create(prepared, context)
    for row in prepared["tasks"]:
        task = Task(**row)
        result = grader.grade(task, dict(status="completed", answer="wrong"), timeout=1)
        assert ("public_feedback" in result) == (enabled and task.split == "train")
        if "public_feedback" in result:
            assert result["public_feedback"]["reference_answers"]
