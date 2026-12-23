"""One text submission per task. Only the grader can read the private fixtures."""

import time

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.task_selection import resolve_manifest, selection_options
from corsi.contracts.benchmark import AdapterError, Task, accuracy, observed_tokens, prepared_benchmark
from corsi.substrate.json_io import load_json_strict

from . import data, scoring


class PolyglotBenchmark:
    metering = "none"
    no_model = True
    accepts_text_answer = True
    retry_safe = False
    grading_timeout = 120
    grader_id = "polyglot:docker-pass-at-1-v3"
    metrics = {
        "pass_at_1": dict(accuracy("pass@1"), zero_is_failure=True),
        "tokens": observed_tokens(),
    }

    @staticmethod
    def resolve_config(config, *, base_dir):
        return resolve_manifest(config, base_dir)

    @staticmethod
    def input_resources(config):
        return [dict(field="manifest", path=config["manifest"], kind="file")]

    @classmethod
    def implementation_dependencies(cls, config):
        return (data.verified_exercises, scoring.run_tests)

    @classmethod
    def prepare(cls, config, context):
        manifest, exercises = data.verified_exercises(config["manifest"], **selection_options(config))
        tasks, references = [], {}
        for split in data.COUNTS:
            for task_id in manifest["members"][split]:
                public, fixture = data.exercise(task_id, exercises[task_id])
                content_id = digest(encode(public))
                tasks.append(Task(task_id, content_id, split, public))
                fixture.update(task_id=task_id, content_id=content_id, split=split)
                references[task_id] = context.write_json(f"private/polyglot/{task_id}.json", fixture)
        provenance = context.write_json("private/polyglot/manifest.json", manifest)
        multilingual = any(not key.startswith("python__") for key in references)
        grading = dict(fixtures=references, provenance=provenance, runtime=scoring.runtime(multilingual=multilingual))
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[*references.values(), provenance],
            grader_id=cls.grader_id,
            runtime_id=digest(encode(grading)),
            metrics=cls.metrics,
            primary_metric="pass_at_1",
            execution={},
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        grading = conditions["grading"]
        if conditions["grader_id"] != cls.grader_id or conditions["runtime_id"] != digest(encode(grading)):
            raise ValueError("Polyglot grading identity changed")
        multilingual = any(not key.startswith("python__") for key in grading["fixtures"])
        if grading["runtime"] != scoring.runtime(multilingual=multilingual):
            raise ValueError("Polyglot runner changed")
        fixtures = grading["fixtures"]
        if any(ref not in prepared["private_artifacts"] for ref in [*fixtures.values(), grading["provenance"]]):
            raise ValueError("Polyglot grading inputs must be private")
        return cls(context, fixtures, grading["runtime"]["toolchain"])

    def __init__(self, context, fixtures, toolchain):
        self.toolchain = toolchain
        self.context = context
        self.fixtures = fixtures

    def grade(self, task, result, *, timeout):
        start = time.monotonic()
        try:
            fixture = load_json_strict(self.context.read_artifact(self.fixtures[task.task_id]))
        except (OSError, KeyError, ValueError) as exc:
            raise AdapterError("Polyglot grading artifact unavailable or changed", fatal=True) from exc
        identity = dict(task_id=task.task_id, split=task.split, content_id=task.content_id)
        if not isinstance(fixture, dict) or any(fixture.get(k) != v for k, v in identity.items()):
            raise AdapterError("Polyglot fixture identity mismatch", fatal=True)
        if digest(encode(task.public_input)) != task.content_id or task.repetition != 0:
            raise AdapterError("Polyglot requires the original task and a single submission", fatal=True)
        for key in ("task_id", "content_id", "repetition"):
            if result.get(key) != getattr(task, key):
                raise AdapterError("Polyglot result identity mismatch", fatal=True)
        answer = result.get("answer")
        if result.get("status") != "completed" or not isinstance(answer, str):
            raise AdapterError("Expected a completed text execution", fatal=True)
        files = scoring.submission(answer, fixture["outputs"])
        outcome = (
            "invalid_submission"
            if files is None
            else scoring.run_tests(
                fixture, files, timeout=timeout - (time.monotonic() - start), toolchain=self.toolchain
            )
        )
        return dict(scores={"pass_at_1": int(outcome == "passed")}, artifacts=[], public_feedback={"outcome": outcome})
