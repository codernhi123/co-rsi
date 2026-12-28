# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Data and method selection share matching baseline Task conditions."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from corsi.adapters.benchmark.binding import resolve_reference, resolve_type
from corsi.application.recipe.loader import infer_strategy
from tests.support.benchmarks.reference_answer import ReferenceAnswerBenchmark
from tests.unit_tests.run.experiment_configurations import configuration


@pytest.mark.parametrize("name", sorted(("aime", "searchqa", "hotpotqa", "nq", "triviaqa", "musique")))
def test_pair_and_registered_default(name):
    baseline = configuration(name, mode="baseline", dataset="sampled")
    evolution = configuration(name, dataset="sampled")
    assert baseline["loop"]["max_attempts"] == 0
    expected = {
        "aime": dict(train=30, val=10, test=20),
        "searchqa": dict(train=32, val=16, test=32),
    }.get(name, dict(train=2, val=2, test=2))
    assert evolution["evaluation"]["benchmark"]["config"]["counts"] == expected
    assert evolution["orchestrator"]["operators"]["rollout"]["config"] == dict(num_epochs=1, batch_size=20)
    assert infer_strategy(evolution["orchestrator"]) == "component_rca"
    assert evolution["target"]["runtime"]["trusted_model_gateway"] is True
    assert baseline["evaluation"] == evolution["evaluation"]
    assert baseline["target"] == evolution["target"]


@pytest.mark.parametrize(
    ("variant", "source", "module", "name"),
    [("text-em-f1", "local", "corsi.adapters.benchmark.searchqa.benchmark", "SearchQAText")],
)
def test_named_benchmark_resolves_protocol_and_metering(variant, source, module, name):
    named = dict(
        use="searchqa", variant=variant, metering="none", config=dict(source=source, manifest="dataset/manifest.json")
    )
    explicit = dict(module=module, name=name, config=dict(manifest="dataset/manifest.json"), metering="none")
    if source == "local":
        explicit["config"]["source"] = source
    assert resolve_reference(named) == explicit
    assert resolve_type(named) is resolve_type(explicit)


@pytest.mark.parametrize(
    "reference",
    [
        {"use": "searchqa"},
        {"use": "aime", "variant": "text-em-f1"},
    ],
)
def test_invalid_benchmark_reference_rejected_at_selection(reference):
    with pytest.raises(ValueError, match="Benchmark"):
        resolve_reference(reference)


class PlannedText(ReferenceAnswerBenchmark):
    task_kind = "text"

    @classmethod
    def plan_dataset(cls, config, context):
        return dict(
            data=dict(benchmark=context["benchmark"], files={}),
            recipe_config=dict(train="fixture/train.jsonl", val="fixture/val.jsonl"),
            generated_resources=[
                dict(field=split, path=f"fixture/{split}.jsonl", kind="file") for split in ("train", "val")
            ],
            input_resources=[
                dict(path=path, sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest())
                for path in (config["train"], config["val"])
            ],
            inputs={"train": config["train"], "val": config["val"]},
        )

    @classmethod
    def materialize_dataset(cls, plan, context):
        assert context["offline"]
        for split, path in plan["inputs"].items():
            destination = context["root"] / plan["recipe_config"][split]
            destination.parent.mkdir(exist_ok=True)
            destination.write_bytes(Path(path).read_bytes())


def test_experiment_materializes_the_selected_provider_without_rebinding(tmp_path, monkeypatch):
    from corsi.application.experiment import prepare_validated_experiment, validate_experiment

    for key, value in {
        "OPENAI_API_KEY": "offline-fixture",
        "OPENAI_BASE_URL": "https://example.invalid/v1",
        "MODEL_NAME": "offline",
    }.items():
        monkeypatch.setenv(key, value)
    config = {
        "name": "pi-hello-world",
        "target": {"kind": "agent", "backend": "pi", "system_prompt": "Follow instructions."},
        "orchestrator": {"use": "evaluation", "operators": {}},
        "loop": {"max_attempts": 0, "run_seed": 42},
        "evaluation": {},
    }
    config["evaluation"]["benchmark"] = dict(
        module=__name__,
        name="PlannedText",
        metering="none",
        config=dict(train="train.jsonl", val="val.jsonl"),
    )
    for split in ("train", "val"):
        (tmp_path / f"{split}.jsonl").write_text(
            json.dumps(dict(task_id=split, group=split, prompt=split, expected="yes")) + "\n",
        )
    config_path = tmp_path / "experiment.yaml"
    config_path.write_text(yaml.safe_dump(config))
    planned_root, staging = tmp_path / "input", tmp_path / "staging"
    plan = validate_experiment(config_path, planned_root, offline=True)
    checked_recipe = deepcopy(plan["checked_recipe"].config)
    assert not planned_root.exists()
    train = tmp_path / "train.jsonl"
    initial = train.read_bytes()
    train.write_bytes(initial + b"\n")
    with pytest.raises(ValueError, match="Benchmark source file changed after planning"):
        prepare_validated_experiment(plan, staging, offline=True)
    assert not staging.exists()
    train.write_bytes(initial)
    recipe_path = prepare_validated_experiment(plan, staging, offline=True)
    prepared = yaml.safe_load(recipe_path.read_text())
    assert prepared == plan["recipe"] and plan["checked_recipe"].config == checked_recipe
    assert prepared["evaluation"]["benchmark"] == dict(
        module=__name__,
        name="PlannedText",
        metering="none",
        config=dict(train="fixture/train.jsonl", val="fixture/val.jsonl"),
    )
    assert "environment" not in plan["resolved"]["config"]["target"]
    assert prepared["target"]["adapter"] == plan["recipe"]["target"]["adapter"]
    for split in ("train", "val"):  # test-lint: allow-loop (verify splits from single prepare_validated_experiment call)
        assert (staging / "fixture" / f"{split}.jsonl").read_bytes() == (tmp_path / f"{split}.jsonl").read_bytes()


def test_same_scoring_protocol_does_not_allow_another_datasets_manifest(tmp_path):
    from corsi.adapters.benchmark.nq import data
    from corsi.adapters.benchmark.triviaqa.benchmark import TriviaQA

    source = tmp_path / "test.jsonl"
    row = dict(qid="first", question="An MRQA question?", context="Some context", answers=["42"])
    source.write_text(json.dumps(row) + "\n")
    manifest, payloads = data.build_local({"test": source}, data.SCORING, cancelled=lambda: False)
    destination = tmp_path / "dataset"
    data.write_local_dataset(destination, manifest, payloads)
    assert data.SCORING == TriviaQA.scoring

    config = TriviaQA.resolve_config({"manifest": "dataset/manifest.json"}, base_dir=tmp_path)
    with pytest.raises(ValueError, match="unsupported format or scorer"):
        TriviaQA.prepare(config, None)
