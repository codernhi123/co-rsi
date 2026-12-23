import hashlib
import json

from corsi.adapters.benchmark.registration import Registration, registration
from corsi.adapters.benchmark.registry import BENCHMARKS

SPLITS = ("train", "val", "test")


class SyntheticDataset(Registration):
    def dataset_provider(self):
        return self

    def resolve_input_paths(self, config, base_dir):
        provider = super().dataset_provider()
        provider.resolve_input_paths(config, base_dir)

    def validate_sampling(self, config):
        if "counts" not in config:
            super().dataset_provider().validate_sampling(config)
        counts = config["counts"]
        if set(counts) != set(SPLITS) or any(type(count) is not int or count < 1 for count in counts.values()):
            raise ValueError("Synthetic method fixtures require positive splits")
        config.setdefault("seed", 0)
        return True

    def experiment_config(self, config):
        return {split: f"dataset/{split}.jsonl" for split in SPLITS}

    def binding(self, config):
        return dict(module=self.module, name=self.name, config=dict(config))

    def plan_dataset(self, config, context):
        return dict(
            data=dict(benchmark="synthetic", cache_key="synthetic", files={}),
            options=dict(counts=config["counts"]),
            recipe_config=self.experiment_config(config),
            generated_resources=[dict(field=split, path=f"dataset/{split}.jsonl", kind="file") for split in SPLITS],
        )

    def materialize_dataset(self, plan, context):
        root = context["root"] / "dataset"
        root.mkdir()
        checksums = {}
        for split, count in plan["options"]["counts"].items():
            path = root / f"{split}.jsonl"
            payload = "".join(json.dumps(row) + "\n" for row in self.rows(split, count)).encode()
            path.write_bytes(payload)
            checksums[path.name] = hashlib.sha256(payload).hexdigest()
        (root / "manifest.json").write_text(json.dumps(dict(sha256=checksums)), encoding="utf-8")

    def rows(self, split, count):
        return [
            dict(
                task_id=f"{split}-{index}",
                group=f"{split}-family-{index}",
                prompt=f"{split.upper()}_QUESTION_{index}: Reply with the required exact format.",
                expected="42",
                grading="exact",
            )
            for index in range(count)
        ]


def install_synthetic_dataset(
    monkeypatch,
    name,
    dataset=SyntheticDataset,
    *,
    module="tests.support.benchmarks.reference_answer",
    scorer="ReferenceAnswerBenchmark",
):
    entries = BENCHMARKS[name]

    def replace(variant=None):
        values = vars(registration(name, variant)) | dict(module=module, name=scorer)
        return dataset(**values)

    replacement = {variant: replace(variant) for variant in entries} if isinstance(entries, dict) else replace()
    monkeypatch.setitem(BENCHMARKS, name, replacement)


def set_offline_models(monkeypatch):
    for key, value in (
        ("OPENAI_API_KEY", "offline-fixture"),
        ("OPENAI_BASE_URL", "https://example.invalid/v1"),
        ("MODEL_NAME", "offline"),
        ("WORKER_MODEL_NAME", "offline"),
    ):
        monkeypatch.setenv(key, value)
