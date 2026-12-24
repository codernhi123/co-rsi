# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compose native grading and configured checks via existing ports."""

import hashlib
import time
from dataclasses import replace

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.adapters.benchmark.judge.checks import digest, encode, finite
from corsi.adapters.benchmark.judge.identity import implementation_identity
from corsi.adapters.benchmark.judge.planning import index_tasks
from corsi.adapters.benchmark.native import NamespacedPreparation, load_native_class, normalize_native_reference
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.preparation import ScoringContext
from corsi.substrate.storage._archive_storage import read_regular


class NamespacedScoring(ScoringContext):
    def __init__(self, *args, namespace, **kwargs):
        super().__init__(*args, **kwargs)
        self.namespace = namespace

    def write_artifact(self, path, value):
        return super().write_artifact(f"{self.namespace}/{path}", value)


def failure_json(value):
    """Keep invalid component diagnostics serializable without inventing valid values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if finite(value) else "<nonfinite>"
    if isinstance(value, list):
        return [failure_json(val) for val in value]
    if isinstance(value, dict):
        return {str(key): failure_json(val) for key, val in value.items()}
    return "<unsupported:" + value.__class__.__name__ + ">"


def _split_check_progress_with_plan(plan_checks, report_checks, fallback_hard, mechanism_check_ids=()):
    if not plan_checks or not report_checks or len(plan_checks) != len(report_checks):
        return fallback_hard, 1.0
    mech_set = set(mechanism_check_ids or ())
    hard_w = 0.0
    hard_s = 0.0
    mech_w = 0.0
    mech_s = 0.0
    for p_item, r_item in zip(plan_checks, report_checks, strict=True):
        weight = float(p_item.get("weight", 1.0))
        score = float(r_item.get("score") or 0.0) if r_item.get("status") in {"pass", "fail"} else 0.0
        cid = p_item.get("id")
        is_req = bool(p_item.get("required", True))
        if cid in mech_set or not is_req:
            mech_w += weight
            mech_s += weight * score
        if is_req and cid not in mech_set:
            hard_w += weight
            hard_s += weight * score
    hard_prog = (hard_s / hard_w) if hard_w > 0 else float(fallback_hard)
    mech_prog = (mech_s / mech_w) if mech_w > 0 else 1.0
    return hard_prog, mech_prog


class HybridBenchmark:
    metering = "external"
    retry_safe = False
    grading_timeout = 300
    grader_id = "hybrid-checks:v1"

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        value = fields(
            config,
            {"native_budget_fraction": 0.5, "preserve_native_input": False, "mechanism_check_ids": []},
            required=("native", "checks", "native_requirements"),
        )
        if not isinstance(value.get("preserve_native_input"), bool):
            raise ValueError("preserve_native_input must be a boolean")
        mech_ids = value.get("mechanism_check_ids")
        if not isinstance(mech_ids, list) or any(not isinstance(x, str) or not x.strip() for x in mech_ids):
            raise ValueError("mechanism_check_ids must be a list of nonempty strings")
        if mech_ids:
            value["mechanism_check_ids"] = list(mech_ids)
        else:
            value.pop("mechanism_check_ids", None)
        native = normalize_native_reference(value.get("native"), label="Native grading")
        implementation = load_native_class(native)
        mode = getattr(implementation, "metering", None)
        if (
            mode not in {"none", "external", "gateway"}
            or mode == "none"
            and not getattr(implementation, "no_model", False)
        ):
            raise ValueError("Native grader must declare gateway/external receipts or deterministic no-model metering")
        budget_frac = value.get("native_budget_fraction")
        if not finite(budget_frac) or not 0 < budget_frac < 1:
            raise ValueError("Native budget fraction must be in (0,1)")
        value["native"] = dict(native, config=implementation.resolve_config(native.get("config"), base_dir=base_dir))
        value["checks"] = ConfiguredBenchmark.resolve_config(value.get("checks"), base_dir=base_dir)
        requirements = value.get("native_requirements")
        if (
            not isinstance(requirements, dict)
            or not requirements
            or any(not isinstance(key, str) or not finite(val) for key, val in requirements.items())
        ):
            raise ValueError("Declare required native metric thresholds")
        return value

    @classmethod
    def input_resources(cls, config):
        native_cfg = config.get("native") or {}
        implementation = load_native_class(native_cfg)
        in_res = getattr(implementation, "input_resources", None)
        native_items = in_res(native_cfg.get("config")) if callable(in_res) else ()
        native_res = [dict(item, field="native." + str(item.get("field"))) for item in native_items]
        checks_res = [
            dict(item, field="checks." + str(item.get("field")))
            for item in ConfiguredBenchmark.input_resources(config.get("checks"))
        ]
        return native_res + checks_res

    @classmethod
    def prepare(cls, config, context):
        native_ref = config.get("native") or {}
        native_cls = load_native_class(native_ref)
        native = native_cls.prepare(native_ref.get("config"), NamespacedPreparation(context, "native"))
        checks = ConfiguredBenchmark.prepare(config.get("checks"), NamespacedPreparation(context, "checks"))
        nrows = index_tasks(native.get("tasks"))
        crows = index_tasks(checks.get("tasks"))
        if nrows.keys() != crows.keys():
            raise ValueError("Hybrid task sets must match exactly")
        tasks = []
        preserve_input = bool(config.get("preserve_native_input", False))
        for task_id, n_row in nrows.items():
            c_row = crows.get(task_id)
            if c_row is None:
                raise KeyError(task_id)
            if n_row.get("split") != c_row.get("split"):
                raise ValueError("Hybrid task splits differ")
            if preserve_input:
                tasks.append(dict(n_row))
            else:
                public = dict(n_row.get("public_input") or {}, additional_requirements=c_row.get("public_input"))
                tasks.append(dict(n_row, public_input=public, content_id=digest(public)))
        metrics = {
            prefix + "." + key: val
            for prefix, prep_part in [("native", native), ("checks", checks)]
            for key, val in ((prep_part.get("conditions") or {}).get("metrics") or {}).items()
        }
        native_metrics = (native.get("conditions") or {}).get("metrics") or {}
        for key in config.get("native_requirements") or {}:
            if key not in native_metrics:
                raise ValueError("Unknown required native metric")
        metrics["native_pass"] = metric(
            "Native requirements", "All required native conditions passed", failure_score=0, aggregation="min"
        )
        metrics["hard_progress"] = metric(
            "Hard check progress", "Weighted pass rate of required self-supervised checks", failure_score=0
        )
        metrics["mechanism_purity"] = metric(
            "Mechanism purity", "Weighted pass rate of anti-shortcut mechanism checks", failure_score=0
        )
        metrics["effective_hybrid_progress"] = metric(
            "Effective hybrid progress",
            "False-kill-proofed correctness progress (1.0 when native_pass==1)",
            failure_score=0,
        )
        metrics["official_plus_progress"] = metric(
            "Official plus progress",
            "Official pass (1.0) plus 0.05 * self-supervised progress on failed tasks",
            failure_score=0,
        )
        metrics["observed_tokens"] = metric(
            "Observed tokens",
            "Known Target token usage",
            failure_score=0,
            unit="token",
            direction="minimize",
            source="observed_execution_tokens",
            format="integer",
            visibility="detail",
        )
        reference = context.write_json("private/hybrid-prepared.json", dict(native=native, checks=checks))
        grading = dict(
            prepared=reference,
            config=config,
            implementation=implementation_identity(__file__),
            component_metering=dict(native=native_cls.metering, checks=ConfiguredBenchmark.metering),
        )
        private = [reference, *(native.get("private_artifacts") or ()), *(checks.get("private_artifacts") or ())]
        native_cond = native.get("conditions") or {}
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=list(native.get("public_artifacts") or ()) + list(checks.get("public_artifacts") or ()),
            private_artifacts=private,
            grader_id=cls.grader_id,
            runtime_id=digest(grading),
            metrics=metrics,
            primary_metric="native." + str(native_cond.get("primary_metric")),
            execution=native_cond.get("execution"),
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared.get("conditions") or {}
        grading = conditions.get("grading") or {}
        if (
            conditions.get("grader_id") != cls.grader_id
            or conditions.get("runtime_id") != digest(grading)
            or grading.get("implementation") != implementation_identity(__file__)
        ):
            raise ValueError("Hybrid grading identity changed")
        children = load_json_strict(context.read_artifact(grading.get("prepared")))
        g_cfg = grading.get("config") or {}
        native_ref = g_cfg.get("native") or {}
        instances = {}
        for name, implementation, sub_cfg in [
            ("native", load_native_class(native_ref), native_ref.get("config")),
            ("checks", ConfiguredBenchmark, g_cfg.get("checks")),
        ]:
            child_prepared = children.get(name)
            child_context = NamespacedScoring(
                child_prepared,
                sub_cfg,
                namespace=name,
                directory=context.directory,
                run_id=context.run_id,
                root_id=context.root_id,
                evaluation_dispatch=context.dispatch,
            )
            instances[name] = implementation.create(child_prepared, child_context)
        task_map = {item.get("task_id"): item for item in (prepared.get("tasks") or ())}
        return cls(context, grading, children, instances, task_map)

    def __init__(self, context, grading, children, instances, tasks):
        self.context, self.grading, self.children, self.instances, self.tasks = (
            context,
            grading,
            children,
            instances,
            tasks,
        )

    def _read_checks_report_on_demand(self, checks_out):
        checks_arts = checks_out.get("artifacts") or ()
        if not checks_arts:
            return None
        first_ref = checks_arts[0] if isinstance(checks_arts[0], dict) else {}
        ref_path = first_ref.get("path")
        ref_sha = first_ref.get("sha256")
        if not isinstance(ref_path, str) or not ref_path.startswith("grading-evidence/"):
            return None
        if not isinstance(ref_sha, str) or len(ref_sha) != 64:
            return None
        try:
            raw_rep = read_regular(self.context.directory, ref_path)
        except (OSError, ValueError):
            return None
        if hashlib.sha256(raw_rep).hexdigest() != ref_sha:
            return None
        return load_json_strict(raw_rep)

    def grade(self, task, result, *, timeout):
        expected = self.tasks.get(task.task_id)
        if (
            expected is None
            or (expected.get("content_id"), expected.get("split")) != (task.content_id, task.split)
            or tuple(result.get(key) for key in ("task_id", "content_id", "repetition"))
            != (task.task_id, task.content_id, task.repetition)
        ):
            raise AdapterError("Hybrid execution identity mismatch", fatal=True)
        deadline = time.monotonic() + timeout
        outputs = {}
        receipts = []

        def billing():
            return dict(components=receipts)

        def add_receipt(name, receipt) -> bool:
            comp_metering = self.grading.get("component_metering") or {}
            mode = comp_metering.get(name)
            if receipt is None:
                if mode in {"external", "gateway"}:
                    receipts.append(dict(id=name, metering=mode, receipt={"complete": False}))
                return True
            from corsi.kernel.evaluation.evaluator import _stage_receipt

            normalized, valid = _stage_receipt(receipt, "grade", mode, {})
            if not valid:
                normalized["complete"] = False
            parts = normalized.get("components")
            if parts:
                for part in parts:
                    part_id = str(part.get("id", ""))
                    receipts.append(dict(id=f"{name}:{part_id}", metering=mode, receipt=part.get("receipt")))
            else:
                receipts.append(dict(id=name, metering=mode, receipt=normalized))
            return valid

        def failure(exc, name, started=True):
            facts = failure_json(dict(getattr(exc, "facts", {}) or {}))
            if "token_usage" in facts:
                add_receipt(name, facts.get("token_usage"))
            elif started:
                add_receipt(name, None)
            report = dict(
                schema="judge.hybrid.failure.v1",
                failed_component=name,
                reason=type(exc).__name__,
                completed=failure_json({key: val for key, val in outputs.items() if key != name}),
                failure=facts,
            )
            ref = self.context.write_artifact(
                "hybrid/failure-" + digest([task.task_id, task.repetition]) + ".json", encode(report).encode()
            )
            artifacts = [ref, *(facts.get("artifacts") or [])]
            for comp_key, comp_out in outputs.items():
                if comp_key != name and isinstance(comp_out, dict):
                    artifacts.extend(comp_out.get("artifacts") or ())
            raise AdapterError(
                "Hybrid component failed: " + name,
                fatal=True,
                facts=dict(artifacts=artifacts, **({"token_usage": billing()} if receipts else {})),
            ) from exc

        g_cfg = self.grading.get("config") or {}
        for name in ("native", "checks"):
            child_part = self.children.get(name) or {}
            original = next(t_row for t_row in (child_part.get("tasks") or ()) if t_row.get("task_id") == task.task_id)
            child = replace(Task(**original), repetition=task.repetition, seed=task.seed)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure(TimeoutError("Hybrid grading budget exhausted"), name, started=False)
            if name == "native":
                remaining = min(remaining, timeout * float(g_cfg.get("native_budget_fraction", 0.5)))
            try:
                inst = self.instances.get(name)
                outputs[name] = inst.grade(child, dict(result, content_id=child.content_id), timeout=remaining)
                value = outputs.get(name)
                expected_metrics = ((child_part.get("conditions") or {}).get("metrics")) or {}
                bad_shape = (
                    not isinstance(value, dict)
                    or not isinstance(value.get("scores"), dict)
                    or not isinstance(value.get("artifacts"), list)
                )
                scores_map = value.get("scores") if isinstance(value, dict) else {}
                bad_scores = not bad_shape and any(
                    not finite(scores_map.get(key))
                    for key, meta in expected_metrics.items()
                    if (meta or {}).get("source") == "benchmark"
                )
                if bad_shape or bad_scores:
                    raise AdapterError("Invalid component result", facts=value if isinstance(value, dict) else {})
            except (AdapterError, ValueError, OSError) as exc:
                failure(exc, name)
            receipt = (outputs.get(name) or {}).get("token_usage")
            if not add_receipt(name, receipt):
                failure(AdapterError("Invalid component usage receipt"), name, started=False)

        native = (outputs.get("native") or {}).get("scores") or {}
        definitions = (((self.children.get("native") or {}).get("conditions") or {}).get("metrics")) or {}
        passed = True
        for key, threshold in (g_cfg.get("native_requirements") or {}).items():
            value = native.get(key)
            if not finite(value):
                raise AdapterError("Invalid native result", fatal=True)
            direction = (definitions.get(key) or {}).get("direction")
            passed &= value >= threshold if direction == "maximize" else value <= threshold

        scores = {
            name + "." + key: val
            for name, comp_out in outputs.items()
            for key, val in ((comp_out.get("scores")) or {}).items()
        }
        scores["native_pass"] = float(passed)
        checks_out = outputs.get("checks") or {}
        hard_prog = float((checks_out.get("scores") or {}).get("quality_lower_bound", 0.0))
        mech_prog = 1.0
        c_inst = self.instances.get("checks")
        rep_obj = self._read_checks_report_on_demand(checks_out)
        if rep_obj is not None and c_inst is not None and hasattr(c_inst, "cached_manifest_records"):
            records = c_inst.cached_manifest_records()
            plan_checks = ((records.get(task.task_id) or {}).get("plan") or {}).get("checks") or ()
            rep_checks = rep_obj.get("checks") or ()
            mech_ids = g_cfg.get("mechanism_check_ids") or ()
            hard_prog, mech_prog = _split_check_progress_with_plan(
                plan_checks,
                rep_checks,
                hard_prog,
                mechanism_check_ids=mech_ids,
            )
        scores["hard_progress"] = float(hard_prog)
        scores["mechanism_purity"] = float(mech_prog)
        scores["effective_hybrid_progress"] = 1.0 if passed else float(hard_prog)
        scores["official_plus_progress"] = 1.0 if passed else 0.05 * float(hard_prog)
        report = dict(
            schema="judge.hybrid.v1",
            task_id=task.task_id,
            snapshot_id=result.get("snapshot_id"),
            grading_id=digest(self.grading),
            native_pass=passed,
            components=outputs,
            coverage=dict(
                native="Declared native metrics", additional="Frozen configured checks; see component report"
            ),
        )
        ref = self.context.write_artifact(
            f"hybrid/{digest([task.task_id, task.repetition])}.json", encode(report).encode()
        )
        output = dict(
            scores=scores,
            artifacts=[ref, *[art for out in outputs.values() for art in (out.get("artifacts") or ())]],
        )
        if receipts:
            output["token_usage"] = billing()
        if task.split == "train":
            feedback = {name: out.get("public_feedback") for name, out in outputs.items() if "public_feedback" in out}
            if feedback:
                output["public_feedback"] = feedback
        return output
