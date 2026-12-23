"""Compose native grading and configured checks via existing ports."""

import importlib
import time
from dataclasses import replace

from corsi.adapters.benchmark.configured.benchmark import ConfiguredBenchmark
from corsi.adapters.benchmark.judge.checks import digest, encode, finite
from corsi.adapters.benchmark.judge.identity import implementation_identity
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields
from corsi.substrate.preparation import ScoringContext


def native_class(reference):
    return getattr(importlib.import_module(reference["module"]), reference["name"])


class NamespacedPreparation:
    def __init__(self, parent, name):
        self.parent, self.name = parent, name

    def __getattr__(self, key):
        return getattr(self.parent, key)

    def path(self, path):
        kind, relative = path.split("/", 1)
        return kind + "/" + self.name + "/" + relative

    def write_json(self, path, value):
        return self.parent.write_json(self.path(path), value)

    def write_bytes(self, path, value):
        return self.parent.write_bytes(self.path(path), value)


class NamespacedScoring(ScoringContext):
    def __init__(self, *args, namespace, **kwargs):
        super().__init__(*args, **kwargs)
        self.namespace = namespace

    def write_artifact(self, path, value):
        return super().write_artifact(self.namespace + "/" + path, value)


def failure_json(value):
    """Keep invalid component diagnostics serializable without inventing valid values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if finite(value) else "<nonfinite>"
    if isinstance(value, list):
        return [failure_json(v) for v in value]
    if isinstance(value, dict):
        return {str(k): failure_json(v) for k, v in value.items()}
    return "<unsupported:" + type(value).__name__ + ">"


class HybridBenchmark:
    metering = "external"
    retry_safe = False
    grading_timeout = 300
    grader_id = "hybrid-checks:v1"

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        value = fields(config, {"native_budget_fraction": 0.5}, required=("native", "checks", "native_requirements"))
        native = value["native"]
        if not isinstance(native, dict) or set(native) != {"module", "name", "config"}:
            raise ValueError("Native grading needs module/name/config")
        implementation = native_class(native)
        mode = getattr(implementation, "metering", None)
        if (
            mode not in {"none", "external", "gateway"}
            or mode == "none"
            and not getattr(implementation, "no_model", False)
        ):
            raise ValueError("Native grader must declare gateway/external receipts or deterministic no-model metering")
        if not finite(value["native_budget_fraction"]) or not 0 < value["native_budget_fraction"] < 1:
            raise ValueError("Native budget fraction must be in (0,1)")
        value["native"] = dict(native, config=implementation.resolve_config(native["config"], base_dir=base_dir))
        value["checks"] = ConfiguredBenchmark.resolve_config(value["checks"], base_dir=base_dir)
        requirements = value["native_requirements"]
        if (
            not isinstance(requirements, dict)
            or not requirements
            or any(not isinstance(k, str) or not finite(v) for k, v in requirements.items())
        ):
            raise ValueError("Declare required native metric thresholds")
        return value

    @classmethod
    def input_resources(cls, config):
        implementation = native_class(config["native"])
        return [
            dict(r, field="native." + r["field"]) for r in implementation.input_resources(config["native"]["config"])
        ] + [dict(r, field="checks." + r["field"]) for r in ConfiguredBenchmark.input_resources(config["checks"])]

    @classmethod
    def prepare(cls, config, context):
        native = native_class(config["native"]).prepare(
            config["native"]["config"], NamespacedPreparation(context, "native")
        )
        checks = ConfiguredBenchmark.prepare(config["checks"], NamespacedPreparation(context, "checks"))
        nrows = {t["task_id"]: t for t in native["tasks"]}
        crows = {t["task_id"]: t for t in checks["tasks"]}
        if nrows.keys() != crows.keys():
            raise ValueError("Hybrid task sets must match exactly")
        tasks = []
        for task_id, n in nrows.items():
            c = crows.get(task_id)
            if c is None:
                raise KeyError(task_id)
            if n["split"] != c["split"]:
                raise ValueError("Hybrid task splits differ")
            public = dict(n["public_input"], additional_requirements=c["public_input"])
            tasks.append(dict(n, public_input=public, content_id=digest(public)))
        metrics = {
            prefix + "." + k: v
            for prefix, p in [("native", native), ("checks", checks)]
            for k, v in p["conditions"]["metrics"].items()
        }
        for key in config["native_requirements"]:
            if key not in native["conditions"]["metrics"]:
                raise ValueError("Unknown required native metric")
        metrics["native_pass"] = metric(
            "Native requirements", "All required native conditions passed", failure_score=0, aggregation="min"
        )
        reference = context.write_json("private/hybrid-prepared.json", dict(native=native, checks=checks))
        grading = dict(
            prepared=reference,
            config=config,
            implementation=implementation_identity(__file__),
            component_metering=dict(
                native=native_class(config["native"]).metering, checks=ConfiguredBenchmark.metering
            ),
        )
        private = [reference, *native["private_artifacts"], *checks["private_artifacts"]]
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=native["public_artifacts"] + checks["public_artifacts"],
            private_artifacts=private,
            grader_id=cls.grader_id,
            runtime_id=digest(grading),
            metrics=metrics,
            primary_metric="native." + native["conditions"]["primary_metric"],
            execution=native["conditions"]["execution"],
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        g = conditions["grading"]
        if (
            conditions["grader_id"] != cls.grader_id
            or conditions["runtime_id"] != digest(g)
            or g["implementation"] != implementation_identity(__file__)
        ):
            raise ValueError("Hybrid grading identity changed")
        from corsi.substrate.json_io import load_json_strict

        children = load_json_strict(context.read_artifact(g["prepared"]))
        instances = {}
        for name, implementation, config in [
            ("native", native_class(g["config"]["native"]), g["config"]["native"]["config"]),
            ("checks", ConfiguredBenchmark, g["config"]["checks"]),
        ]:
            child_context = NamespacedScoring(
                children[name],
                config,
                namespace=name,
                directory=context.directory,
                run_id=context.run_id,
                root_id=context.root_id,
                evaluation_dispatch=context.dispatch,
            )
            instances[name] = implementation.create(children[name], child_context)
        return cls(context, g, children, instances, {t["task_id"]: t for t in prepared["tasks"]})

    def __init__(self, context, grading, children, instances, tasks):
        self.context, self.grading, self.children, self.instances, self.tasks = (
            context,
            grading,
            children,
            instances,
            tasks,
        )

    def grade(self, task, result, *, timeout):
        expected = self.tasks.get(task.task_id)
        if (
            expected is None
            or (expected["content_id"], expected["split"]) != (task.content_id, task.split)
            or tuple(result.get(k) for k in ("task_id", "content_id", "repetition"))
            != (task.task_id, task.content_id, task.repetition)
        ):
            raise AdapterError("Hybrid execution identity mismatch", fatal=True)
        deadline = time.monotonic() + timeout
        outputs = {}
        receipts = []

        def billing():
            return dict(components=receipts)

        def add_receipt(name, receipt) -> bool:
            mode = self.grading["component_metering"][name]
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
                    receipts.append(
                        dict(id=name + ":" + part["id"], metering=mode, receipt=part["receipt"])
                    )
            else:
                receipts.append(dict(id=name, metering=mode, receipt=normalized))
            return valid

        def failure(exc, name, started=True):
            facts = failure_json(dict(getattr(exc, "facts", {}) or {}))
            if "token_usage" in facts:
                add_receipt(name, facts["token_usage"])
            elif started:
                add_receipt(name, None)
            report = dict(
                schema="judge.hybrid.failure.v1",
                failed_component=name,
                reason=type(exc).__name__,
                completed=failure_json({k: v for k, v in outputs.items() if k != name}),
                failure=facts,
            )
            ref = self.context.write_artifact(
                "hybrid/failure-" + digest([task.task_id, task.repetition]) + ".json", encode(report).encode()
            )
            artifacts = [ref, *facts.get("artifacts", [])]
            for key, output in outputs.items():
                if key != name and isinstance(output, dict):
                    artifacts.extend(output.get("artifacts") or [])
            raise AdapterError(
                "Hybrid component failed: " + name,
                fatal=True,
                facts=dict(artifacts=artifacts, **({"token_usage": billing()} if receipts else {})),
            ) from exc

        for name in ("native", "checks"):
            original = next(t for t in self.children[name]["tasks"] if t["task_id"] == task.task_id)
            child = replace(Task(**original), repetition=task.repetition, seed=task.seed)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failure(TimeoutError("Hybrid grading budget exhausted"), name, started=False)
            if name == "native":
                remaining = min(remaining, timeout * self.grading["config"].get("native_budget_fraction", 0.5))
            try:
                outputs[name] = self.instances[name].grade(
                    child, dict(result, content_id=child.content_id), timeout=remaining
                )
                value = outputs[name]
                expected_metrics = self.children[name]["conditions"]["metrics"]
                if not isinstance(value, dict) or not isinstance(value.get("scores"), dict):
                    raise AdapterError("Invalid component result", facts=value if isinstance(value, dict) else {})
                if not isinstance(value.get("artifacts"), list) or any(
                    not finite(value["scores"].get(k))
                    for k in expected_metrics
                    if expected_metrics[k]["source"] == "benchmark"
                ):
                    raise AdapterError("Invalid component result", facts=value if isinstance(value, dict) else {})
            except (AdapterError, ValueError, OSError) as exc:
                failure(exc, name)
            receipt = outputs[name].get("token_usage")
            if not add_receipt(name, receipt):
                failure(AdapterError("Invalid component usage receipt"), name, started=False)
        native = outputs["native"]["scores"]
        definitions = self.children["native"]["conditions"]["metrics"]
        passed = True
        for key, threshold in self.grading["config"]["native_requirements"].items():
            value = native.get(key)
            if not finite(value):
                raise AdapterError("Invalid native result", fatal=True)
            passed &= value >= threshold if definitions[key]["direction"] == "maximize" else value <= threshold
        scores = {name + "." + k: v for name, output in outputs.items() for k, v in output["scores"].items()}
        scores["native_pass"] = float(passed)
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
        artifacts = [ref]
        for component in outputs.values():
            artifacts.extend(component["artifacts"])
        output = dict(scores=scores, artifacts=artifacts)
        if receipts:
            output["token_usage"] = billing()
        if task.split == "train":
            feedback = {
                name: component["public_feedback"]
                for name, component in outputs.items()
                if "public_feedback" in component
            }
            if feedback:
                output["public_feedback"] = feedback
        return output
