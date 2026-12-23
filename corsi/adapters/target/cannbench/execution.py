# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CANN execution, remote measurement, and profiling."""

import copy
import json
import time
import uuid
from pathlib import Path

import yaml

from corsi.adapters.shared.project_bundle import digest
from corsi.adapters.target.cannbench import client
from corsi.contracts.benchmark import AdapterError


class CannBenchExecution:
    @classmethod
    def from_runtime(cls, runtime):
        conditions = runtime["conditions"]
        config = conditions.get("measurement_config")
        evaluation = runtime.get("evaluation_conditions", {})
        if not isinstance(config, dict) or not evaluation.get("runtime_id"):
            raise ValueError("CANN Target requires frozen measurement configuration and conditions")
        from corsi.adapters.benchmark.cannbench.benchmark import CannBench

        config = CannBench.resolve_config(config, base_dir=None)
        expected = CannBench.prepare(config, None)["conditions"]
        if conditions != expected["execution"] or any(
            evaluation.get(k) != expected[k] for k in ("runtime_id", "grader_id", "metrics")
        ):
            raise ValueError("CANN Target measurement conditions changed since preparation")
        value = cls(
            runtime["directory"], runtime["run_id"], config, conditions["dataset_revision"],
            evaluation["grader_id"], evaluation["runtime_id"],
        )
        value.evaluation_dispatch = runtime.get("evaluation_dispatch")
        return value

    def __init__(self, directory, run_id, config, revision, grader_id, runtime_id):
        self.directory, self.run_id = Path(directory), run_id
        self.config, self.revision = config, revision
        self.grader_id, self.runtime_id = grader_id, runtime_id
        self.evaluation_dispatch = None
        self.write_evidence = self.write_standalone_evidence

    def score_project(self, snapshot_id, task, data, project, *, timeout):
        """Execute once and publish a receipt; Benchmark accepts it independently."""
        measured = self.grade_official_project(task, data, project, timeout=timeout)
        evidence = dict(project=project, report=measured["artifacts"][1], execution=measured["artifacts"][2])
        return dict(
            schema_version=1, snapshot_id=snapshot_id, task_id=task.task_id,
            content_id=task.content_id, repetition=task.repetition,
            conditions_id=self.runtime_id, scores=measured["scores"],
            artifacts=measured["artifacts"], evidence=evidence,
            public_feedback=measured.get("public_feedback", {}),
        )

    def grade_official_project(self, task, data, project, *, timeout):
        """Grade a frozen project with the official suite and this Benchmark's policy."""
        if self.config["variant"] == "fixed-operator":
            return self._shared_public_measurement(task, data, project, timeout=timeout)
        return self._official(task, data, project, timeout=timeout)

    def validate_official_project(self, task, data, project, *, timeout):
        """Run public correctness only, skipping product performance and profiling."""
        return self._official(task, data, project, timeout=timeout, correctness_only=True)

    def _official(self, task, data, project, *, timeout, correctness_only=False):
        report, artifact, log_ref, result, config = client.measure(
            self,
            task,
            data,
            timeout=timeout,
            correctness_only=correctness_only,
            read_report=self._report,
            failure_facts=self.feedback_facts,
        )
        assignment = result["device_assignment"]
        feedback = self.feedback_facts(report, task, result)
        if config.get("device_selection"):
            feedback.setdefault("public_feedback", {})["device_assignment"] = assignment
        elif "public_feedback" in feedback:
            feedback["public_feedback"]["device_assignment"] = assignment
        if correctness_only:
            from corsi.adapters.benchmark.cannbench.measurements.profiling import public_case_ids
            from corsi.adapters.benchmark.cannbench.measurements.public_validation import check_report

            validation = check_report(report, task, set(public_case_ids(self.config).values()), result)
            return dict(
                validation=validation,
                measurement_device=config["device"],
                artifacts=[project, artifact, log_ref],
                **feedback,
            )
        if report.get("result_stage") != "final" or report.get("contains_performance") is not True:
            raise AdapterError(
                "Official grading requires a final performance report",
                retryable=True,
                facts=feedback,
            )
        from corsi.adapters.benchmark.cannbench.benchmark import _scores

        scores = _scores(report)
        if scores is None:
            raise AdapterError("Official report has no usable score", retryable=True, facts=feedback)
        operators = report.get("operators")
        wrong_operator = "Official report belongs to a different operator"
        if not isinstance(operators, list) or len(operators) != 1 or not isinstance(operators[0], dict):
            raise AdapterError(wrong_operator, fatal=True)
        operator = operators[0]
        if (
            operator.get("rel_path") != task.public_input["spec_dir"]
            or operator.get("operator") != task.public_input["official_name"]
        ):
            raise AdapterError(wrong_operator, fatal=True)
        return dict(scores=scores, artifacts=[project, artifact, log_ref], **feedback)

    def measure_experiment(self, project_bundle, manifest, *, timeout):
        """Run a source-only microprobe in the platform-selected verifier sandbox."""
        from corsi.adapters.benchmark.cannbench.measurements.kernel_experiment import measure_experiment

        return measure_experiment(self, project_bundle, manifest, timeout=timeout)

    def measure_probe(self, project_bundle, request, *, timeout):
        """Diagnostic subset measurements; never produces a formal score."""
        from corsi.adapters.benchmark.cannbench.measurements.profiling import measure

        return measure(self, project_bundle, request, timeout=timeout)

    def _shared_public_measurement(self, task, data, project, *, timeout):
        from filelock import FileLock

        from corsi.adapters.benchmark.cannbench.measurements.feedback_cache import cache_path, reuse, store

        cached = cache_path(self, task, data)
        if task.split != "train":
            result = self._with_training_profile(task, data, project, timeout=timeout)
            store(cached, result)
            return result
        started = time.monotonic()
        cached.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(cached) + ".train.lock", timeout=timeout):
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("Train feedback deadline exhausted waiting for shared source")
            result = reuse(self, cached, project)
            if result is None:
                result = self._with_training_profile(task, data, project, timeout=remaining)
                store(cached, result)
            elif (
                self.config["profiling"]["enabled"]
                and self.config["profiling"]["automatic"]
                and "measurements" not in result.get("public_feedback", {}).get("profiler", {})
            ):
                # A missing diagnostic does not invalidate a complete score.
                result = self._with_training_profile(task, data, project, timeout=remaining, measured=result)
                store(cached, result)
            from corsi.adapters.benchmark.cannbench.measurements.collection import export_collection

            result = copy.deepcopy(result)
            export_collection(self, cached, result, data, None)
            return result

    def _with_training_profile(self, task, data, project, *, timeout, measured=None):
        from corsi.adapters.benchmark.cannbench.measurements.profile_summary import (
            select_representatives,
        )

        started = time.monotonic()
        result = measured if measured is not None else self._official(task, data, project, timeout=timeout)
        limits = self.config["profiling"]
        feedback = result.get("public_feedback", {})
        profiling = self
        auto_profile = limits["enabled"] and limits["automatic"] and task.split == "train"
        if auto_profile and self.config["eval"].get("device_selection"):
            profiling = copy.copy(self)
            profiling.evaluation_dispatch = dict(
                device=feedback["device_assignment"]["device"],
                policy="paired-profiler",
            )
        if auto_profile:
            measurements = []
            probe_started = time.monotonic()
            selected = select_representatives(feedback.get("cases", []), limits["representative_cases"])
            for case_id in selected:
                remaining = min(
                    limits["timeout"],
                    limits["total_timeout"] - (time.monotonic() - probe_started),
                    timeout - (time.monotonic() - started),
                )
                if remaining <= 0:
                    measurements.append(dict(available=False, case_id=case_id, reason="probe_time_budget_exhausted"))
                    break
                try:
                    value = profiling.measure_probe(
                        data,
                        dict(case_id=case_id.rsplit("_", 1)[-1], metric_group="PipeUtilization"),
                        timeout=remaining,
                    )
                except AdapterError as exc:
                    if (exc.facts or {}).get("remote_execution"):
                        measurements.append(
                            dict(
                                available=False,
                                case_id=case_id,
                                reason="remote_execution_uncertain",
                            )
                        )
                        break
                    value = dict(
                        available=False,
                        case_id=case_id,
                        reason="representative_profile_unavailable",
                    )
                except Exception:
                    value = dict(
                        available=False,
                        case_id=case_id,
                        reason="representative_profile_unavailable",
                    )
                measurements.append(value)
            feedback["profiler"] = dict(
                available=any(v.get("available") for v in measurements),
                selection="slowest successful public case, then distinct shape/dtype/attrs",
                diagnostic_only=True,
                representative_cases=selected,
                measurements=measurements,
            )
        return result

    def feedback_facts(self, report, task, execution):
        """Project report facts for Benchmark acceptance and execution failures."""
        if self.config["variant"] != "fixed-operator":
            return {}
        # Specs, not report payloads, are the source of shape/dtype/attribute data.
        from corsi.adapters.benchmark.cannbench.benchmark import locate_tasks
        from corsi.adapters.benchmark.cannbench.feedback import public_feedback

        path = locate_tasks(self.config["dataset_root"]) / task.public_input["spec_dir"] / "cases.yaml"
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
        if report and not any(
            isinstance(op, dict)
            and op.get("rel_path") == task.public_input["spec_dir"]
            and op.get("operator") == task.public_input["official_name"]
            for op in report.get("operators", [])
        ):
            return {}
        public_cases = {}
        for case in raw.get("cases", []) if isinstance(raw, dict) else []:
            case_id = case.get("case_id") if isinstance(case, dict) else None
            if not isinstance(case_id, bool) and isinstance(case_id, (str, int)):
                key = f"{task.public_input['spec_dir']}_{case['case_id']}"
                public_cases[key] = {k: case[k] for k in ("input_shape", "dtype", "attrs") if k in case}
        feedback = public_feedback(report, task, execution, public_cases)
        if execution.get("device_assignment"):
            feedback["device_assignment"] = execution["device_assignment"]
        return dict(public_feedback=feedback)

    @staticmethod
    def upload_grading_workspace(config, workspace, values, budget):
        """Stage the workspace for the configured remote grading job."""
        return client.upload(config, workspace, values, budget)

    def _report(self, reports):
        for pattern in (self.config["report_glob"], self.config["fallback_glob"]):
            found = [path for path in reports.glob(pattern) if path.is_file() and path.stat().st_size > 0]
            if not found:
                continue
            newest = max(found, key=lambda path: path.stat().st_mtime_ns)
            try:
                parsed = json.loads(newest.read_bytes())
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            data = json.dumps(parsed, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
            return parsed, self.write_evidence(f"cannbench/{uuid.uuid4().hex}.json", data)
        return None, None

    def write_standalone_evidence(self, path, data):
        """Publish measurement evidence when no managed writer is bound."""
        relative = f"grading/{path}"
        target = self.directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return dict(path=relative, sha256=digest(data))
