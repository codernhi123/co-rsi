# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A Benchmark binding for declared checks; no new evaluator or runtime service."""

import os
import time
from pathlib import Path

from corsi.adapters.benchmark.judge.checks import EvaluationPlan, digest, encode, evaluate, public_projection
from corsi.adapters.benchmark.judge.client import OpenAICompatJudge, token_usage
from corsi.adapters.benchmark.judge.identity import implementation_identity
from corsi.adapters.benchmark.judge.planning import unpack
from corsi.adapters.benchmark.judge.render import image_identity
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular


class ConfiguredBenchmark:
    grading_timeout = 120
    retry_safe = True
    metering = "external"
    grader_id = "configured-checks:v3"
    metrics = {
        "quality_lower_bound": metric(
            "Quality lower bound", "Fixed denominator; unknown/error contribute no confirmed quality", failure_score=0
        ),
        "coverage": metric("Coverage", "Fraction of checks with decisive results", failure_score=0),
        "judgment_ready": metric(
            "Judgment ready", "Every declared check completed decisively", failure_score=0, aggregation="min"
        ),
        "required_pass": metric(
            "Required checks", "All mandatory requirements passed", failure_score=0, aggregation="min"
        ),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        config = fields(config, {"model": None, "renderer_image": None}, required=("manifest",))
        path = Path(text(config["manifest"], "manifest"))
        config["manifest"] = str((Path(base_dir) / path).resolve())
        if config["model"] is not None:
            m = config["model"]
            if not isinstance(m, dict) or set(m) != {"name", "base_url_env", "api_key_env"}:
                raise ValueError("Model requires name, base_url_env and api_key_env")
            for key in m:
                text(m[key], f"model.{key}")
        if config["renderer_image"] is not None:
            text(config["renderer_image"], "renderer_image")
        return config

    @classmethod
    def input_resources(cls, config):
        return [dict(field="manifest", path=config["manifest"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        path = Path(config["manifest"])
        rows, standard_review = unpack(load_json_strict(read_regular(path.parent, path.name)))
        tasks, records = [], {}
        uses_model = False
        for row in rows:
            plan = EvaluationPlan.create(row["plan"])
            task_id = plan.config["task_id"]
            references = row["references"]
            uses_model |= any(check["method"] in {"llm", "vlm", "agent"} for check in plan.config["checks"])
            public = dict(
                prompt=plan.config["requirements"],
                references={k: v["text"] for k, v in references.items() if v["public"]},
            )
            task = Task(task_id, digest(public), row["split"], public)
            tasks.append(task.to_record())
            records[task_id] = dict(row, content_id=task.content_id)
        model = config["model"]
        if uses_model and model is None:
            raise ValueError("Model checks require a configured model")
        if model:
            endpoint = os.environ.get(model["base_url_env"], "").rstrip("/")
            if not endpoint:
                raise ValueError("Judge endpoint is not configured")
            model = dict(model, base_url=endpoint)
        reference = context.write_json("private/configured-checks.json", records)
        grading = dict(
            manifest=reference,
            model=model,
            protocol=3,
            standard_review=standard_review,
            implementation=implementation_identity(__file__),
            renderer_image=image_identity(config["renderer_image"]) if config["renderer_image"] else None,
        )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[reference],
            grader_id=cls.grader_id,
            runtime_id=digest(grading),
            metrics=cls.metrics,
            primary_metric="quality_lower_bound",
            execution={},
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        grading = conditions["grading"]
        if conditions["grader_id"] != cls.grader_id or grading.get("protocol") != 3:
            raise ValueError("Configured grading conditions changed")
        if grading.get("implementation") != implementation_identity(__file__) or conditions["metrics"] != cls.metrics:
            raise ValueError("Configured grading conditions changed")
        if grading["manifest"] not in prepared["private_artifacts"] or conditions["runtime_id"] != digest(grading):
            raise ValueError("Configured grading conditions changed")
        model = grading["model"]
        client = None
        if model:
            if os.environ.get(model["base_url_env"], "").rstrip("/") != model["base_url"]:
                raise ValueError("Judge endpoint changed after preparation")
            client = OpenAICompatJudge(
                model["name"],
                base_url=model["base_url"],
                api_key_env=model["api_key_env"],
                temperature=0,
                max_tokens=4096,
                transport_retries=0,
            )
        return cls(context, grading, client)

    def __init__(self, context, grading, client=None):
        self.context, self.grading, self.client = context, grading, client

    def grade(self, task, result, *, timeout):
        try:
            records = load_json_strict(self.context.read_artifact(self.grading["manifest"]))
            row = records[task.task_id]
            if row["content_id"] != task.content_id or row["split"] != task.split:
                raise ValueError("Task identity mismatch")
            if tuple(result.get(k) for k in ("task_id", "content_id", "repetition")) != (
                task.task_id,
                task.content_id,
                task.repetition,
            ):
                raise ValueError("Execution identity mismatch")
            plan = EvaluationPlan.create(row["plan"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AdapterError("Invalid grading manifest or task identity", fatal=True) from exc

        def read(source):
            if source["source"] == "reference":
                return row["references"][source["name"]]["text"].encode()
            if result.get("status") != "completed":
                raise OSError("Execution did not complete")
            if source["source"] == "answer":
                answer = result.get("answer")
                if not isinstance(answer, str):
                    raise KeyError("Missing answer")
                return answer.encode()
            if source["name"] not in result.get("result_artifacts", {}):
                raise KeyError("Missing artifact")
            return self.context.read_execution_artifact(result, source["name"])

        deadline = time.monotonic() + timeout
        from corsi.adapters.benchmark.judge.collection import collect_artifacts

        evidence, derived = collect_artifacts(
            row["evidence"],
            read,
            renderer_image=self.grading["renderer_image"],
            deadline=deadline,
            archive=self.context.write_artifact,
        )
        sources = {spec["id"]: spec for spec in row["evidence"]}
        tool_cache = {}

        def tool_resolver(eid, fmt, selector, remaining):
            source = sources[eid]
            if source["format"] != "file" or fmt not in source["selector"]["formats"]:
                raise ValueError("Undeclared file extraction")
            key = digest([eid, fmt, selector])
            if key in tool_cache:
                return tool_cache[key]
            extracted, refs = collect_artifacts(
                [dict(source, format=fmt, selector=selector)],
                read,
                renderer_image=self.grading["renderer_image"],
                deadline=min(deadline, time.monotonic() + remaining),
                archive=self.context.write_artifact,
            )
            derived.extend(refs)
            tool_cache[key] = extracted[0]
            return extracted[0]

        report = evaluate(
            plan,
            evidence,
            client=self.client,
            tool_resolver=tool_resolver,
            timeout=max(0.001, deadline - time.monotonic()),
            context={k: result.get(k) for k in ("snapshot_id", "task_id", "content_id", "repetition")},
        )
        report["grading_id"] = digest(self.grading)
        artifact = self.context.write_artifact(
            f"judge/{digest([task.task_id, task.repetition])}.json", encode(report).encode()
        )
        output = dict(scores=report["metrics"], artifacts=[artifact, *derived])
        feedback = public_projection(plan, report, split=task.split)
        if feedback is not None:
            output["public_feedback"] = feedback
        output["token_usage"] = token_usage(
            report["usage"],
            provider=self.client.provider if self.client else "rules",
            model=self.client.model if self.client else "none",
        )
        return output
