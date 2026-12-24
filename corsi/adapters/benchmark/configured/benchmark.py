# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A Benchmark binding for declared checks; no new evaluator or runtime service."""

import os
import time
from pathlib import Path

from corsi.adapters.benchmark.judge.checks import (
    EvaluationPlan,
    digest,
    encode,
    evaluate,
    finite,
    public_projection,
)
from corsi.adapters.benchmark.judge.client import OpenAICompatJudge, token_usage
from corsi.adapters.benchmark.judge.identity import implementation_identity
from corsi.adapters.benchmark.judge.planning import index_tasks, unpack
from corsi.adapters.benchmark.judge.render import image_identity
from corsi.adapters.benchmark.native import NamespacedPreparation, load_native_class, normalize_native_reference
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, integer, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular


class ConfiguredBenchmark:
    grading_timeout = 300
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
        config = fields(config, {"model": None, "renderer_image": None, "native_input": None}, required=("manifest",))
        path = Path(text(config.get("manifest"), "manifest"))
        config["manifest"] = str((Path(base_dir) / path).resolve())
        if config.get("model") is not None:
            model_cfg = config.get("model")
            req = {"name", "base_url_env", "api_key_env"}
            allowed = req | {"temperature", "max_tokens"}
            if not isinstance(model_cfg, dict) or not (req <= set(model_cfg) <= allowed):
                raise ValueError("Model requires name, base_url_env and api_key_env")
            out_m = {key: text(model_cfg.get(key), f"model.{key}") for key in ("name", "base_url_env", "api_key_env")}
            if "temperature" in model_cfg:
                t_val = model_cfg.get("temperature")
                if t_val is not None and (isinstance(t_val, bool) or not finite(t_val)):
                    raise ValueError("model.temperature must be a finite number or null")
                out_m["temperature"] = None if t_val is None else float(t_val)
            if "max_tokens" in model_cfg:
                out_m["max_tokens"] = integer(model_cfg.get("max_tokens"), "model.max_tokens", 1)
            config["model"] = out_m
        if config.get("renderer_image") is not None:
            text(config.get("renderer_image"), "renderer_image")
        native_in = config.get("native_input")
        if native_in is not None:
            norm_native = normalize_native_reference(native_in, label="native_input")
            impl = load_native_class(norm_native)
            resolved_native = impl.resolve_config(norm_native.get("config"), base_dir=base_dir)
            config["native_input"] = dict(norm_native, config=resolved_native)
        else:
            config.pop("native_input", None)
        return config

    @classmethod
    def input_resources(cls, config):
        resources = [dict(field="manifest", path=config.get("manifest"), kind="file")]
        native_in = config.get("native_input")
        if native_in is not None:
            impl = load_native_class(native_in)
            in_res = getattr(impl, "input_resources", None)
            for item in in_res(native_in.get("config")) if callable(in_res) else ():
                resources.append(dict(item, field="native_input." + str(item.get("field"))))
        return resources

    @classmethod
    def prepare(cls, config, context):
        path = Path(config.get("manifest"))
        rows, standard_review = unpack(load_json_strict(read_regular(path.parent, path.name)))
        native_tasks_by_id = None
        execution_cond = {}
        public_arts = []
        native_in = config.get("native_input")
        if native_in is not None:
            impl = load_native_class(native_in)
            native_prep = impl.prepare(native_in.get("config"), NamespacedPreparation(context, "native_input"))
            native_tasks_by_id = index_tasks(native_prep.get("tasks"))
            row_ids = {EvaluationPlan.create(r.get("plan")).config.get("task_id") for r in rows}
            if set(native_tasks_by_id.keys()) != row_ids:
                raise ValueError("Configured native_input task set must match manifest tasks")
            execution_cond = dict((native_prep.get("conditions") or {}).get("execution") or {})
            public_arts = list(native_prep.get("public_artifacts") or ())

        tasks, records = [], {}
        uses_model = False
        for row in rows:
            plan = EvaluationPlan.create(row.get("plan"))
            task_id = plan.config.get("task_id")
            references = row.get("references") or {}
            uses_model |= any(
                check.get("method") in {"llm", "vlm", "agent"} for check in (plan.config.get("checks") or ())
            )
            if native_tasks_by_id is not None:
                n_row = native_tasks_by_id.get(task_id)
                if n_row is None or n_row.get("split") != row.get("split"):
                    raise ValueError("Configured native_input task split mismatch")
                tasks.append(dict(n_row))
                records[task_id] = dict(row, content_id=n_row.get("content_id"))
            else:
                public = dict(
                    prompt=plan.config.get("requirements"),
                    references={key: val.get("text") for key, val in references.items() if val.get("public")},
                )
                task = Task(task_id, digest(public), row.get("split"), public)
                tasks.append(task.to_record())
                records[task_id] = dict(row, content_id=task.content_id)
        model = config.get("model")
        if uses_model and model is None:
            raise ValueError("Model checks require a configured model")
        if model:
            endpoint = os.environ.get(model.get("base_url_env", ""), "").rstrip("/")
            if not endpoint:
                raise ValueError("Judge endpoint is not configured")
            model = dict(model, base_url=endpoint)
        reference = context.write_json("private/configured-checks.json", records)
        renderer_img = config.get("renderer_image")
        grading = dict(
            manifest=reference,
            model=model,
            protocol=3,
            standard_review=standard_review,
            implementation=implementation_identity(__file__),
            renderer_image=image_identity(renderer_img) if renderer_img else None,
        )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=public_arts,
            private_artifacts=[reference],
            grader_id=cls.grader_id,
            runtime_id=digest(grading),
            metrics=cls.metrics,
            primary_metric="quality_lower_bound",
            execution=execution_cond,
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared.get("conditions") or {}
        grading = conditions.get("grading") or {}
        bad_proto = conditions.get("grader_id") != cls.grader_id or grading.get("protocol") != 3
        bad_impl = grading.get("implementation") != implementation_identity(__file__) or conditions.get(
            "runtime_id"
        ) != digest(grading)
        priv_arts = prepared.get("private_artifacts") or ()
        bad_meta = conditions.get("metrics") != cls.metrics or grading.get("manifest") not in priv_arts
        if bad_proto or bad_impl or bad_meta:
            raise ValueError("Configured grading conditions changed")
        model = grading.get("model")
        client = None
        if model:
            if os.environ.get(model.get("base_url_env", ""), "").rstrip("/") != model.get("base_url"):
                raise ValueError("Judge endpoint changed after preparation")
            client = OpenAICompatJudge(
                model.get("name"),
                base_url=model.get("base_url"),
                api_key_env=model.get("api_key_env"),
                temperature=model.get("temperature", 0),
                max_tokens=int(model.get("max_tokens", 4096)),
                transport_retries=0,
            )
        return cls(context, grading, client)

    def __init__(self, context, grading, client=None):
        self.context, self.grading, self.client = context, grading, client
        self._records_cache = None

    def manifest_records(self):
        manifest_ref = self.grading.get("manifest")
        raw = self.context.read_artifact(manifest_ref)
        ref_sha = manifest_ref.get("sha256") if isinstance(manifest_ref, dict) else None
        if self._records_cache is not None and self._records_cache[0] == ref_sha:
            return self._records_cache[1]
        records = load_json_strict(raw)
        if not isinstance(records, dict):
            raise ValueError("Configured manifest records must be a mapping")
        self._records_cache = (ref_sha, records)
        return records

    def cached_manifest_records(self):
        if self._records_cache is not None:
            return self._records_cache[1]
        return self.manifest_records()

    def grade(self, task, result, *, timeout):
        try:
            records = self.manifest_records()
            row = records.get(task.task_id)
            if not isinstance(row, dict):
                raise KeyError(task.task_id)
            if row.get("content_id") != task.content_id or row.get("split") != task.split:
                raise ValueError("Task identity mismatch")
            if tuple(result.get(key) for key in ("task_id", "content_id", "repetition")) != (
                task.task_id,
                task.content_id,
                task.repetition,
            ):
                raise ValueError("Execution identity mismatch")
            plan = EvaluationPlan.create(row.get("plan"))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AdapterError("Invalid grading manifest or task identity", fatal=True) from exc

        def read(source):
            if source.get("source") == "reference":
                ref_map = row.get("references") or {}
                ref_item = ref_map.get(source.get("name")) or {}
                return str(ref_item.get("text") or "").encode()
            if result.get("status") != "completed":
                raise OSError("Execution did not complete")
            if source.get("source") == "answer":
                answer = result.get("answer")
                if not isinstance(answer, str):
                    raise KeyError("Missing answer")
                return answer.encode()
            src_name = source.get("name")
            if src_name not in (result.get("result_artifacts") or {}):
                raise KeyError("Missing artifact")
            return self.context.read_execution_artifact(result, src_name)

        deadline = time.monotonic() + timeout
        from corsi.adapters.benchmark.judge.collection import collect_artifacts

        evidence, derived = collect_artifacts(
            row.get("evidence"),
            read,
            renderer_image=self.grading.get("renderer_image"),
            deadline=deadline,
            archive=self.context.write_artifact,
        )
        sources = {spec.get("id"): spec for spec in (row.get("evidence") or ())}
        tool_cache = {}

        def tool_resolver(eid, fmt, selector, remaining):
            source = sources.get(eid)
            if not isinstance(source, dict):
                raise KeyError(eid)
            sel_formats = (source.get("selector") or {}).get("formats") or ()
            if source.get("format") != "file" or fmt not in sel_formats:
                raise ValueError("Undeclared file extraction")
            key = digest([eid, fmt, selector])
            if key in tool_cache:
                return tool_cache.get(key)
            extracted, refs = collect_artifacts(
                [dict(source, format=fmt, selector=selector)],
                read,
                renderer_image=self.grading.get("renderer_image"),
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
            context={key: result.get(key) for key in ("snapshot_id", "task_id", "content_id", "repetition")},
        )
        report["grading_id"] = digest(self.grading)
        artifact = self.context.write_artifact(
            f"judge/{digest([task.task_id, task.repetition])}.json", encode(report).encode()
        )
        output = dict(scores=report.get("metrics"), artifacts=[artifact, *derived])
        feedback = public_projection(plan, report, split=task.split)
        if feedback is not None:
            output["public_feedback"] = feedback
        output["token_usage"] = token_usage(
            report.get("usage"),
            provider=self.client.provider if self.client else "rules",
            model=self.client.model if self.client else "none",
        )
        return output
