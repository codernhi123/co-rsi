"""SearchQA scoring for the joint example and its research reproduction."""

from __future__ import annotations

from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.searchqa.benchmark import SearchQA, _split_tasks
from corsi.contracts.benchmark import prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict


class OfflineSearchQABenchmark(SearchQA):
    """Unpinned SearchQA-scoring benchmark for prepared local splits."""

    grader_id = "offline-searchqa:skillopt-hard-f1:v1"

    @classmethod
    def implementation_dependencies(cls, config):
        return (SearchQA, _split_tasks)

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        result = fields(config, {"test": None}, required=("train", "val"))
        for split in ("train", "val", "test"):
            value = result[split]
            if value is None and split == "test":
                continue
            text(value, split)
            path = Path(value)
            if not path.is_absolute():
                path = Path(base_dir) / path
            result[split] = str(path.resolve())
        return result

    @classmethod
    def input_resources(cls, config):
        return [
            dict(field=split, path=config[split], kind="file")
            for split in ("train", "val", "test")
            if config[split] is not None
        ]

    @classmethod
    def prepare(cls, config, context):
        splits = {}
        for split, path in config.items():
            if path:
                lines = Path(path).read_text(encoding="utf-8").splitlines()
                splits[split] = [load_json_strict(line) for line in lines if line.strip()]
        tasks, answers = _split_tasks(splits, cls.grading_modes)
        private = context.write_json("private/harness-answers.json", answers)
        runtime_id = digest(encode(dict(tasks=tasks, answers_sha256=private["sha256"])))
        private_artifacts = [private]
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=private_artifacts,
            grader_id=cls.grader_id,
            runtime_id=runtime_id,
            metrics=cls.metrics,
            primary_metric="correct",
            execution={},
            grading=dict(answers=private),
        )
