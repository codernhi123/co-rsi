# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Use generated benchmark splits while exercising real experiment preflight."""

import hashlib
import json

from corsi.adapters.benchmark.registration import Registration
from corsi.adapters.benchmark.registry import BENCHMARKS


class SyntheticRegistration(Registration):
    def dataset_provider(self):
        return self

    def validate_sampling(self, config):
        return super().dataset_provider().validate_sampling(config)

    def resolve_input_paths(self, config, base_dir):
        return super().dataset_provider().resolve_input_paths(config, base_dir)

    def binding(self, config):
        return dict(
            module="tests.support.benchmarks.reference_answer",
            name="ReferenceAnswerBenchmark",
            config={split: f"dataset/{split}.jsonl" for split in ("train", "val", "test")},
        )

    def plan_dataset(self, config, context):
        return dict(
            data=dict(benchmark="synthetic", files={}),
            counts=config["counts"],
            generated_resources=[
                dict(field=split, path=f"dataset/{split}.jsonl", kind="file") for split in ("train", "val", "test")
            ],
        )

    def materialize_dataset(self, plan, context):
        root = context["root"] / "dataset"
        root.mkdir()
        checksums = {}
        for split, count in plan["counts"].items():
            rows = [
                dict(
                    task_id=f"{split}-{index}",
                    group=f"{split}-family-{index}",
                    prompt=(f"{split.upper()}_QUESTION_{index}: Reply with the required exact format."),
                    expected="42",
                    grading="exact",
                )
                for index in range(count)
            ]
            path = root / f"{split}.jsonl"
            payload = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
            path.write_bytes(payload)
            checksums[path.name] = hashlib.sha256(payload).hexdigest()
        (root / "manifest.json").write_text(json.dumps(dict(sha256=checksums)), encoding="utf-8")


def install_synthetic_benchmark(monkeypatch):
    """Use synthetic preparation and declare its actual generated inputs."""
    variants = BENCHMARKS["searchqa"]
    monkeypatch.setitem(
        BENCHMARKS, "searchqa", {protocol: SyntheticRegistration(**vars(entry)) for protocol, entry in variants.items()}
    )


def synthetic_source_plan(monkeypatch):
    """Declare synthetic generated splits to the real preflight checks."""
    from corsi.application import experiment

    original = experiment.plan_experiment

    def planned(*args, **kwargs):
        plan = original(*args, **kwargs)
        plan["data_plan"] = dict(benchmark="synthetic", cache_key="synthetic", files={})
        return plan

    monkeypatch.setattr(experiment, "plan_experiment", planned)
    for key, value in [
        ("OPENAI_API_KEY", "offline-fixture"),
        ("OPENAI_BASE_URL", "https://example.invalid/v1"),
        ("MODEL_NAME", "offline"),
        ("WORKER_MODEL_NAME", "offline"),
    ]:
        monkeypatch.setenv(key, value)
