# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CANNBench Ascend operator tasks: deterministic splits and official-report grading.

The dataset lives in the ``cann-bench`` repository (``tasks/levelN/<operator>``).
One Task is one operator: the agent under test writes a complete Ascend C
project for it and the frozen grader replays the official evaluation script.

Run the configured verification command against the submitted project and
score its official ``cann_final_eval_*.json`` report. The HAP-based
``overall_score`` is the primary metric.
"""

import copy
import hashlib
import json
import math
import random
import re
from pathlib import Path

import yaml

from corsi.adapters.shared.project_bundle import digest
from corsi.adapters.target.cannbench import client as client
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text
from corsi.substrate.storage._archive_storage import read_regular

SPEC_FILES = ("desc.md", "proto.yaml", "cases.yaml", "cases.csv", "golden.py")
LEVEL_PATTERN = re.compile(r"level(\d+)")


def locate_tasks(dataset_root):
    """Accept the repository root, the ``cann-bench`` directory, or ``tasks``."""
    root = Path(dataset_root)
    for candidate in (root / "cann-bench" / "tasks", root / "tasks", root):
        if candidate.is_dir() and any(
            path.is_dir() and LEVEL_PATTERN.fullmatch(path.name) for path in candidate.iterdir()
        ):
            return candidate
    raise ConfigurationError("dataset_root", f"No CANNBench level directories under {root}")


def scan_operators(dataset_root, levels=None):
    """Read every operator specification without copying dataset bytes."""
    tasks_root = locate_tasks(dataset_root)
    wanted = None if not levels else {int(level) for level in levels}
    records = []
    for level in sorted(
        (path for path in tasks_root.iterdir() if path.is_dir() and LEVEL_PATTERN.fullmatch(path.name)),
        key=lambda path: int(LEVEL_PATTERN.fullmatch(path.name).group(1)),
    ):
        number_ = int(LEVEL_PATTERN.fullmatch(level.name).group(1))
        if wanted is not None and number_ not in wanted:
            continue
        for operator in sorted(path for path in level.iterdir() if path.is_dir()):
            files = {name: (operator / name).read_bytes() for name in SPEC_FILES if (operator / name).is_file()}
            if not files:
                continue
            content_sha256 = hashlib.sha256()
            for name in sorted(files):
                content_sha256.update(name.encode("utf-8"))
                content_sha256.update(b"\0")
                content_sha256.update(files.get(name, b""))
                content_sha256.update(b"\0")
            proto = _proto(files.get("proto.yaml"))
            records.append(
                dict(
                    task_id=f"{level.name}/{operator.name}",
                    official_name=proto.get("name") or operator.name,
                    category=proto.get("category") or "",
                    difficulty=proto.get("difficulty") or f"L{number_}",
                    level=number_,
                    spec_dir=f"{level.name}/{operator.name}",
                    content_sha256=content_sha256.hexdigest(),
                )
            )
    if not records:
        raise ConfigurationError("dataset_root", "CANNBench dataset contains no usable operator")
    return tuple(records)


def dataset_revision(records):
    """Stable identity of the selected operator specifications."""
    payload = [[record["task_id"], record["content_sha256"]] for record in records]
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def partition(records, *, train, val, test, seed):
    """Seeded, disjoint split; the Validation set stays fixed for the whole run."""
    total = train + val + test
    if val < 1:
        raise ConfigurationError("val", "At least one Validation operator is required")
    pool = sorted(records, key=lambda record: record["task_id"])
    if total > len(pool):
        raise ConfigurationError("counts", f"Requested {total} operators but only {len(pool)} are available")
    random.Random(seed).shuffle(pool)
    picked = pool[:total]
    return picked[:train], picked[train:train + val], picked[train + val:]


class CannBench:
    metering = "none"
    no_model = True
    grading_timeout = 60
    # Missing receipts require physical measurement; do not replay grade blindly.
    retry_safe = False
    metrics = {
        "correct": dict(
            metric(
                "Correctness",
                "Whether the candidate passes official correctness checks.",
                failure_score=0,
            ),
            zero_is_failure=True,
        ),
        "score": dict(
            metric(
                "CANNBench score",
                "Official candidate performance score.",
                failure_score=0,
                unit="points",
                format="number",
            ),
            zero_is_failure=True,
        ),
    }
    failure_scores = {"correct": 0.0, "score": 0.0}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        if not isinstance(config, dict):
            raise ConfigurationError("config", "Expected a mapping")
        config = dict(config)
        variant = config.get("variant")
        if variant not in ("operator-split", "fixed-operator"):
            raise ConfigurationError("variant", "Expected operator-split or fixed-operator")
        if variant == "fixed-operator":
            from corsi.adapters.benchmark.cannbench.measurements.profiling import normalize

            operator = config.pop("operator", None)
            if operator is not None:
                if "operators" in config:
                    raise ConfigurationError("operator", "Specify only one operator")
                config["operators"] = [operator]
            config.setdefault("train", 1)
            config.setdefault("val", 1)
            config.setdefault("test", 0)
            profiling = normalize(config.pop("profiling", None))
            from corsi.adapters.benchmark.cannbench.measurements import measurement_sources

            tool_digest = hashlib.sha256()
            for path in measurement_sources():
                tool_digest.update(hashlib.sha256(path.read_bytes()).digest())
            identity = tool_digest.hexdigest()
            if config.pop("tool_implementation", identity) != identity:
                raise ConfigurationError("tool_implementation", "CANNBench tool implementation changed")
        result = fields(
            config,
            dict(
                variant=variant,
                levels=[],
                operators=[],
                train=0,
                val=0,
                test=0,
                seed=0,
                mode="official",
                report_glob="**/cann_final_eval_*.json",
                fallback_glob="**/*_eval_*.json",
                eval=None,
            ),
            ("dataset_root",),
        )
        result["dataset_root"] = _path(result["dataset_root"], base_dir, "dataset_root")
        if not isinstance(result["levels"], list):
            raise ConfigurationError("levels", "Expected a list of level numbers")
        for level in result["levels"]:
            integer(level, "levels", 1)
        if not isinstance(result["operators"], list) or any(not isinstance(item, str) for item in result["operators"]):
            raise ConfigurationError("operators", "Expected a list of levelN/operator strings")
        for key in ("train", "val", "test", "seed"):
            integer(result[key], key, 0)
        if result["val"] < 1:
            raise ConfigurationError("val", "At least one Validation operator is required")
        if result["mode"] != "official":
            raise ConfigurationError("mode", "Expected official grading")
        text(result["report_glob"], "report_glob")
        text(result["fallback_glob"], "fallback_glob")
        result["eval"] = _eval_config(result["eval"])
        evaluation = result["eval"]
        if evaluation.get("device_selection"):
            if max(result[key] for key in ("train", "val", "test")) > 1:
                raise ConfigurationError("counts", "Dynamic batch dispatch requires one operator per evaluation")
        if variant == "fixed-operator":
            if len(result["operators"]) != 1:
                raise ConfigurationError("operators", "Fixed mode requires exactly one operator")
            if (result["train"], result["val"], result["test"]) != (1, 1, 0):
                raise ConfigurationError("counts", "Fixed operator requires train=1, val=1, test=0")
            result["profiling"] = profiling
            result["tool_implementation"] = identity
        return result

    @classmethod
    def prepare(cls, config, context):
        records = _selected(config)
        revision = dataset_revision(records)
        fixed = config["variant"] == "fixed-operator"
        splits = (
            (records, records, ())
            if fixed
            else partition(
                records,
                train=config["train"],
                val=config["val"],
                test=config["test"],
                seed=config["seed"],
            )
        )
        public_fields = ("task_id", "official_name", "category", "difficulty", "spec_dir")
        tasks = tuple(
            Task(
                task_id=f"{record['task_id']}::{split}" if fixed else record["task_id"],
                content_id=record["content_sha256"],
                split=split,
                public_input={key: record[key] for key in public_fields},
            )
            for split, members in zip(("train", "val", "test"), splits, strict=True)
            for record in members
        )
        grading = cls.grading_identity(config)
        execution = dict(
            adapter="cannbench-source-product-v1" if fixed else "cannforge-agent-v1",
            variant=config["variant"],
            dataset_revision=revision,
            dataset_full_revision=dataset_revision(scan_operators(config["dataset_root"])),
        )
        execution["measurement_config"] = copy.deepcopy(config)
        if fixed:
            execution["fixed_operator"] = config["operators"][0]
        runtime_id = hashlib.sha256(
            json.dumps(
                dict(
                    execution=execution,
                    grading=grading,
                    metrics=cls.metrics,
                    tasks=[(task.split, task.task_id, task.content_id) for task in tasks],
                ),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[],
            grader_id=f"cannbench:{config['variant']}:{revision}:{config['mode']}:v1",
            runtime_id=runtime_id,
            metrics=cls.metrics,
            failure_scores=cls.failure_scores,
            primary_metric="score",
            execution=execution,
            grading=grading,
        )

    @classmethod
    def grading_identity(cls, config):
        identity = dict(
            _grading_identity(config),
            variant=config["variant"],
            report_glob=config["report_glob"],
            fallback_glob=config["fallback_glob"],
        )
        if config["variant"] == "fixed-operator":
            identity.update(
                suite_policy="shared-public-suite", feedback_policy="cannbench-public-v1", profiling=config["profiling"]
            )
        else:
            identity["suite_policy"] = "disjoint-operators"
        return identity

    @classmethod
    def create(cls, prepared, context):
        config = cls.resolve_config(context.config, base_dir=None)
        current = cls.prepare(config, None)
        expected = current["conditions"]
        revision = expected["execution"]["dataset_revision"]
        conditions = prepared["conditions"]
        execution = conditions.get("execution") or {}
        if execution.get("dataset_revision") != revision:
            raise ValueError("CANNBench dataset revision changed since preparation")
        if execution.get("variant") != config["variant"]:
            raise ValueError("CANNBench variant changed since preparation")
        if conditions.get("grading", {}).get("mode") != config["mode"]:
            raise ValueError("CANNBench grading mode changed since preparation")
        if conditions.get("grading") != cls.grading_identity(config):
            raise ValueError("CANNBench grading configuration changed since preparation")
        if execution != expected["execution"] or prepared["tasks"] != current["tasks"]:
            raise ValueError("CANNBench execution conditions or task splits changed since preparation")
        for key in ("grader_id", "runtime_id", "metrics", "primary_metric"):
            if conditions.get(key) != expected[key]:
                raise ValueError(f"CANNBench {key} changed since preparation")
        instance = cls(
            context.directory,
            context.run_id,
            config,
            revision,
            conditions["grader_id"],
            conditions["runtime_id"],
        )
        instance.evaluation_dispatch = context.dispatch
        instance.write_evidence = context.write_artifact
        return instance

    @classmethod
    def batch_dispatch_enabled(cls, config):
        return bool(config.get("eval") and config["eval"].get("device_selection"))

    def plan_evaluations(self, requests):
        from corsi.adapters.benchmark.cannbench.device_selection import dispatch_plan

        evaluation = self.config["eval"]
        return dispatch_plan(evaluation, requests, timeout=evaluation["device_selection"]["query_timeout"])

    def __init__(self, directory, run_id, config, revision, grader_id, runtime_id):
        self.directory, self.run_id = Path(directory), run_id
        self.config, self.revision = config, revision
        self.grader_id, self.runtime_id = grader_id, runtime_id
        self.metrics, self.failure_scores = type(self).metrics, type(self).failure_scores
        self.mode = config["mode"]
        self.evaluation_dispatch = None
        self.write_evidence = self._write_standalone_evidence
        self.grading_timeout = config["eval"]["timeout"] if config["eval"] else self.grading_timeout

    @staticmethod
    def stage_tools(config):
        if config["variant"] != "fixed-operator":
            raise ValueError("CANNBench stage tools require fixed-operator")
        from corsi.adapters.benchmark.cannbench.tools import stage_tools

        return stage_tools()

    def grade(self, task, result, *, timeout):
        if result["status"] == "failed":
            return dict(scores=dict(self.failure_scores), artifacts=result["artifacts"])
        evidence = result["payload"]
        if not isinstance(evidence, dict):
            raise AdapterError("Candidate evidence is missing", fatal=True)
        project, data = self._project(evidence, result["artifacts"])
        if "score_receipt" not in result:
            # One-way fallback: invoke the measurement executor, never Target.execute
            # or grade again. Invalid supplied receipts must not enter this branch.
            receipt = self._executor().score_project(
                result["snapshot_id"], task, data, project, timeout=timeout,
            )
            result = dict(result, score_receipt=receipt, artifacts=list(result["artifacts"]) + [
                ref for ref in receipt["artifacts"] if ref not in result["artifacts"]
            ])
        from corsi.contracts.external_score import validate_score_receipt

        try:
            receipt = validate_score_receipt(
                result.get("score_receipt"), result, result["artifacts"],
                conditions_id=self.runtime_id, metrics=self.metrics,
            )
        except ValueError as exc:
            raise AdapterError(str(exc), fatal=True) from exc
        for reference in receipt["artifacts"]:
            raw = read_regular(self.directory, reference["path"])
            if digest(raw) != reference["sha256"]:
                raise AdapterError("External score artifact changed", fatal=True)
        proof = receipt.get("evidence", {})
        if not isinstance(proof, dict) or proof.get("project") != project:
            raise AdapterError("External score project mismatch", fatal=True)
        report = self._score_evidence(proof.get("report"), receipt)
        execution = self._score_evidence(proof.get("execution"), receipt)
        if report.get("result_stage") != "final" or report.get("contains_performance") is not True:
            raise AdapterError("External score requires a final performance report", fatal=True)
        operators = report.get("operators")
        if not isinstance(operators, list) or len(operators) != 1 or not isinstance(operators[0], dict):
            raise AdapterError("External score operator mismatch", fatal=True)
        operator = operators[0]
        if (operator.get("rel_path"), operator.get("operator")) != (
            task.public_input["spec_dir"], task.public_input["official_name"],
        ):
            raise AdapterError("External score operator mismatch", fatal=True)
        expected = _scores(report)
        feedback = self._executor().feedback_facts(report, task, execution)
        public = feedback.get("public_feedback", {})
        supplied = receipt.get("public_feedback", {})
        diagnostics = {"profiler", "collection", "reuse"}
        if not isinstance(supplied, dict) or any(
            supplied.get(k) != v for k, v in public.items() if k not in diagnostics
        ):
            raise AdapterError("External score feedback does not match its report", fatal=True)
        for key in diagnostics:
            if key in supplied:
                public[key] = copy.deepcopy(supplied[key])
        if expected is None or receipt["scores"] != expected:
            raise AdapterError("External scores do not match the official report", fatal=True)
        return dict(scores=expected, artifacts=receipt["artifacts"], **feedback)

    def _score_evidence(self, reference, receipt):
        if reference not in receipt["artifacts"]:
            raise AdapterError("External score proof is not declared", fatal=True)
        value = json.loads(read_regular(self.directory, reference["path"]))
        if not isinstance(value, dict):
            raise AdapterError("External score proof must be an object", fatal=True)
        return value

    def _project(self, evidence, artifacts):
        reference = evidence.get("project")
        invalid = "Candidate project reference is invalid"
        if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
            raise AdapterError(invalid, fatal=True)
        if not all(isinstance(reference[key], str) for key in ("path", "sha256")):
            raise AdapterError(invalid, fatal=True)
        if reference not in artifacts:
            raise AdapterError("Candidate project is not a declared execution artifact", fatal=True)
        data = read_regular(self.directory, reference["path"])
        if digest(data) != reference["sha256"]:
            raise AdapterError("Candidate project bundle changed", fatal=True)
        return reference, data

    def _executor(self):
        from corsi.adapters.target.cannbench.execution import CannBenchExecution

        executor = CannBenchExecution(
            self.directory, self.run_id, self.config, self.revision, self.grader_id, self.runtime_id,
        )
        executor.evaluation_dispatch = self.evaluation_dispatch
        executor.write_evidence = self.write_evidence
        return executor

    def grade_official_project(self, task, data, project, *, timeout):
        """Explicit probe entry using the same execution-side measurement code."""
        return self._executor().grade_official_project(task, data, project, timeout=timeout)

    def validate_official_project(self, task, data, project, *, timeout):
        return self._executor().validate_official_project(task, data, project, timeout=timeout)

    def measure_experiment(self, project_bundle, manifest, *, timeout):
        return self._executor().measure_experiment(project_bundle, manifest, timeout=timeout)

    def measure_probe(self, project_bundle, request, *, timeout):
        return self._executor().measure_probe(project_bundle, request, timeout=timeout)

    def _write_standalone_evidence(self, path, data):
        return self._executor().write_standalone_evidence(path, data)


def _proto(raw):
    if not raw:
        return {}
    try:
        parsed = yaml.safe_load(raw.decode("utf-8", "replace"))
    except yaml.YAMLError:
        return {}
    if not isinstance(parsed, dict) or not isinstance(parsed.get("operator"), dict):
        return {}
    return parsed["operator"]


def _selected(config):
    records = scan_operators(config["dataset_root"], config["levels"])
    if config["operators"]:
        wanted = set(config["operators"])
        records = tuple(record for record in records if record["task_id"] in wanted)
        missing = wanted - {record["task_id"] for record in records}
        if missing:
            raise ConfigurationError("operators", "Unknown operator: " + ", ".join(sorted(missing)))
    return records


def _eval_config(value):
    if value is None:
        raise ConfigurationError("eval", "Official grading requires an eval mapping")
    result = fields(
        value,
        dict(
            kind="local",
            command="",
            cwd="",
            ssh_host="",
            ssh_user="",
            remote_workdir="",
            askpass="",
            password_env="",
            device="",
            device_selection=None,
            remote_execution="attached",
            receipt_poll_interval=5,
            timeout=1800,
        ),
    )
    if result["kind"] not in ("local", "ssh", "detached_ssh"):
        raise ConfigurationError("eval.kind", "Expected one of: local, ssh, detached_ssh")
    for key in (
        "command",
        "cwd",
        "ssh_host",
        "ssh_user",
        "remote_workdir",
        "askpass",
        "password_env",
        "device",
    ):
        if not isinstance(result[key], str):
            raise ConfigurationError(f"eval.{key}", "Expected text")
    if not result["command"].strip():
        raise ConfigurationError("eval.command", "Expected a nonempty command template")
    if result["kind"] in ("ssh", "detached_ssh"):
        if not result["ssh_host"].strip():
            raise ConfigurationError("eval.ssh_host", "SSH evaluation requires a host")
        if not result["remote_workdir"].strip():
            result["remote_workdir"] = "/tmp/corsi-grading/{run_id}/{nonce}"
    number(result["timeout"], "eval.timeout")
    if result["remote_execution"] not in ("attached", "detached"):
        raise ConfigurationError("eval.remote_execution", "Expected attached or detached")
    if result["remote_execution"] == "detached" and result["kind"] != "ssh":
        raise ConfigurationError("eval.remote_execution", "Detached execution requires SSH transport")
    number(result["receipt_poll_interval"], "eval.receipt_poll_interval", 0.1)
    from corsi.adapters.benchmark.cannbench.device_selection import normalize

    selection = normalize(result.pop("device_selection"))
    if selection is not None:
        if "{device}" not in result["command"] or "bash scripts/run_evaluation.sh" not in result["command"]:
            raise ConfigurationError("eval.command", "Dynamic selection requires the official entry and {device}")
        result["device_selection"] = selection
    return result


def _grading_identity(config):
    evaluation = config["eval"]
    identity = dict(
        mode="official",
        kind=evaluation["kind"],
        command=evaluation["command"],
        cwd=evaluation["cwd"],
        device=evaluation["device"],
        ssh_host=evaluation["ssh_host"],
        ssh_user=evaluation["ssh_user"],
        remote_workdir=evaluation["remote_workdir"],
        timeout=evaluation["timeout"],
    )
    if evaluation.get("device_selection"):
        identity["device_selection"] = evaluation["device_selection"]
    if evaluation.get("remote_execution") == "detached":
        identity["remote_execution"] = "detached-v1"
    return identity


def _scores(report):
    if not isinstance(report, dict):
        return None
    if report.get("result_stage", "final") != "final" or report.get("contains_performance", True) is not True:
        return None
    total, passed, failed = (
        report.get("total_cases"),
        report.get("passed_cases"),
        report.get("failed_cases"),
    )
    if not all(isinstance(value, int) for value in (total, passed, failed)):
        operators = report.get("operators")
        if isinstance(operators, list) and len(operators) == 1 and isinstance(operators[0], dict):
            single = operators[0]
            total = single.get("total_cases")
            passed = single.get("passed_cases")
            failed = single.get("failed_cases")
    if not all(type(value) is int for value in (total, passed, failed)) or total <= 0:
        return None
    elif passed < 0 or failed < 0 or passed + failed != total:
        return None
    elif failed == 0 and passed == total:
        correct = 1.0
    else:
        correct = round(max(0, min(passed, total)) / total, 6)
    score = report.get("overall_score")
    if not _finite(score) or score < 0:
        return None
    return dict(correct=float(correct), score=float(score))


def _path(value, base_dir, path):
    text(value, path)
    candidate = Path(value)
    if not candidate.is_absolute():
        if base_dir is None:
            raise ConfigurationError(path, "Absolute path is required when the base directory is unknown")
        candidate = Path(base_dir) / candidate
    return str(candidate.resolve())


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)
