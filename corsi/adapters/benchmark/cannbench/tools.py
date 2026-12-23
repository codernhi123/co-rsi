# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Named CANNBench tools over the current managed Agent workspace."""

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.benchmark.cannbench.measurements.branch_source import delivery_source_digest
from corsi.adapters.benchmark.cannbench.measurements.profiling import public_case_ids, validate_request
from corsi.adapters.shared.project_bundle import pack
from corsi.adapters.worker.agentic.workspace import scan_live
from corsi.contracts.benchmark import AdapterError
from corsi.contracts.benchmark_tools import ToolResult, ToolSpec


@dataclass(frozen=True)
class _Tool:
    spec: ToolSpec
    handler: object

    def invoke(self, arguments, *, context):
        try:
            result = self.handler(arguments, context=context)
        except (ValueError, TypeError, KeyError):
            return ToolResult("error", {"reason": "invalid_arguments"})
        if result.get("correctness_status") == "failed" or result.get("build_status") == "failed":
            return ToolResult("validation_failed", result)
        return ToolResult("ok" if result.get("available") else "error", result)


def stage_tools():
    def bind(name, description, properties, required, handler):
        schema = dict(type="object", properties=properties, required=required, additionalProperties=False)
        return _Tool(ToolSpec(name, description, schema, {"type": "object"}), handler)

    string = {"type": "string"}
    return {
        "profile": bind(
            "profile",
            "Measure one public case of the current project",
            dict(case_id=string, metric_group=string, steps={"type": "object"}),
            ["case_id"],
            profile,
        ),
        "compare_sources": bind(
            "compare_sources",
            "Compare two changes to existing op_kernel sources",
            dict(
                A={"type": "object", "additionalProperties": string},
                B={"type": "object", "additionalProperties": string},
                descriptions={
                    "type": "object",
                    "properties": dict(A=string, B=string),
                    "required": ["A", "B"],
                },
            ),
            ["A", "B", "descriptions"],
            compare_sources,
        ),
        "validate_public": bind(
            "validate_public",
            "Check all public cases of the current project",
            {},
            [],
            validate_public,
        ),
    }


def profile(arguments, *, context):
    if set(arguments) - {"case_id", "metric_group", "steps"}:
        raise ValueError("Unknown profile arguments")
    return _measure("case", arguments, context=context)


def validate_public(arguments, *, context):
    if arguments:
        raise ValueError("validate_public accepts no arguments")
    return _measure("public_correctness", {"kind": "public_correctness"}, context=context)


def compare_sources(arguments, *, context):
    return _measure("experiment", arguments, context=context)


@dataclass
class _Measurements:
    benchmark: object
    cases: dict
    calls: int = 0
    charged: int = 0
    spent: float = 0.0
    cache: dict = field(default_factory=dict)
    remote_uncertain: bool = False


def _measurements(context):
    state = context.state.get("cannbench")
    if state is None:
        from corsi.adapters.benchmark.cannbench.benchmark import CannBench

        private = context.private_directory / "private-profiling"
        cases = public_case_ids(context.config)
        private.mkdir(mode=0o700, exist_ok=True)
        benchmark = CannBench(private, context.call_id, context.config, "probe", "probe", "probe")
        state = context.state["cannbench"] = _Measurements(benchmark, cases)
    return state


def _current_sources(context):
    candidate = context.candidate
    original = {path: candidate.read_bytes(path) for path in candidate.list_paths()}
    files = scan_live(context.workspace, context.max_bytes)
    for path in original.keys() | files.keys():
        if path.startswith(".diagnosis/"):
            continue
        if original.get(path) == files.get(path):
            continue
        if candidate.access(path) != "editable":
            raise ValueError("Non-editable source changed")
        if path != "delivery.json" and not path.startswith("project/"):
            raise ValueError("Non-project source changed")
    if "project/sitecustomize.py" in files:
        raise ValueError("Project conflicts with trusted profiler bootstrap")
    return files, original


def _measure(kind, request, *, context):
    state = _measurements(context)
    if state.remote_uncertain:
        return dict(available=False, reason="remote_execution_uncertain")
    state.calls += 1
    limits = context.config["profiling"]
    admitted = False
    started = time.monotonic()

    def remaining():
        now = time.monotonic()
        limit = limits["timeout"] if kind in {"case", "kernel_experiment"} else limits["total_timeout"]
        seconds = min(
            limit - (now - started),
            limits["total_timeout"] - state.spent - (now - started),
            context.deadline - now,
        )
        if seconds <= 0:
            raise _Budget("probe_time_budget_exhausted")
        return seconds

    try:
        if limits["max_calls"] is not None and state.charged >= limits["max_calls"]:
            raise _Budget("probe_call_budget_exhausted")
        remaining()
        admitted = True
        files, original = _current_sources(context)
        if kind == "experiment":
            value = _compare(state, files, original, request, context=context, remaining=remaining)
        elif kind == "kernel_experiment":
            from corsi.adapters.benchmark.cannbench.measurements.kernel_experiment import submit_source

            validate_request({"kind": "experiment", "experiment": request["experiment"]}, {})
            value = submit_source(
                state.benchmark, request, cache=state.cache, call=state.calls, context=context, remaining=remaining
            )
        else:
            if kind == "case":
                request = validate_request(request, state.cases)
            value = _measure_project(state, files, kind, request, remaining)
    except _Budget as exc:
        value = dict(available=False, reason=str(exc))
    except TimeoutError as exc:
        value = dict(
            available=False,
            reason="probe_timeout",
            build_status="unknown",
            failure_log=_failure_log(state.benchmark, exc, "timeout"),
        )
    except AdapterError as exc:
        remote = (exc.facts or {}).get("remote_execution")
        if remote is not None:
            state.remote_uncertain = True
            from corsi.adapters.target.cannbench.client import uncertain_session_evidence

            context.record(
                f"profiling-remote-{state.calls}-uncertain", uncertain_session_evidence(state.benchmark, remote)
            )
        value = dict(
            available=False,
            reason="remote_execution_uncertain" if remote is not None else "probe_platform_unavailable",
            build_status="unknown",
            failure_log=_failure_log(state.benchmark, exc, "platform"),
        )
        if kind == "public_correctness":
            feedback = (exc.facts or {}).get("public_feedback", {})
            value.update(
                public_feedback=feedback, build_status=feedback.get("evaluation", {}).get("build_status", "unknown")
            )
            if feedback.get("failure_log"):
                value["failure_log"] = feedback["failure_log"]
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        value = dict(
            available=False,
            reason="invalid_request_or_measurement_unavailable",
            failure_log=_failure_log(state.benchmark, exc, "platform"),
        )
    finally:
        if admitted:
            state.spent += time.monotonic() - started
            if "value" in locals() and not (
                value.get("build_status") == "failed"
                or value.get("correctness_status") == "failed"
                or value.get("reason") == "probe_device_initialization_failed"
            ):
                state.charged += 1
        if "value" in locals():
            context.record(
                f"profiling-probe-{state.calls}",
                dict(
                    request=(
                        {"kind": kind, "experiment": request["experiment"]} if kind == "kernel_experiment" else request
                    ),
                    result=value,
                    call=state.calls,
                    spent_seconds=round(state.spent, 3),
                    budget_kind=kind,
                    budget_calls_used=state.charged,
                    budget_seconds_used=round(state.spent, 3),
                ),
            )
    return value


def _measure_project(state, files, kind, request, remaining):
    # Snapshot exactly what is measured, outside the Agent-writable tree.
    with TemporaryDirectory(dir=state.benchmark.directory) as temporary:
        project = Path(temporary)
        for path, data in files.items():
            if path.startswith("project/"):
                target = project / path.removeprefix("project/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        bundle = pack(project)
        from corsi.adapters.shared.project_bundle import tree_digest

        source_id = tree_digest(project)
    key = hashlib.sha256((source_id + json.dumps(request, sort_keys=True)).encode()).hexdigest()
    remaining()
    if key in state.cache and state.benchmark.config.get("reuse_measurements", True):
        value = dict(state.cache[key], measurement_reuse=dict(hit=True, scope="session"))
    else:
        if kind == "public_correctness":
            from corsi.adapters.benchmark.cannbench.measurements.public_validation import validate_suite

            value = validate_suite(state.benchmark, bundle, timeout=remaining())
        else:
            value = state.benchmark.measure_probe(bundle, request, timeout=remaining())
        value = dict(value, measurement_reuse=dict(hit=False, scope="session"))
        if value.get("available") and value.get("correctness_status") != "failed":
            state.cache[key] = value
    correct = value.get("build_status") == "passed" and value.get("correctness_status") == "passed"
    if correct:
        value = dict(value, delivery_source_sha256=delivery_source_digest(files))
    return value


def _failure_log(benchmark, exc, stage):
    from corsi.adapters.benchmark.cannbench.measurements.profile_summary import failure_log
    from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

    text = redact_text(type(exc).__name__ + ": " + str(exc), secrets_from(benchmark.config["eval"]))
    # Operator validation exceptions do not necessarily end in Error.
    # Keep their sanitized diagnostic through the public error-line filter.
    return dict(failure_log("PlatformError: " + text, stage), error_type=type(exc).__name__)


def _compare(state, files, original, arguments, *, context, remaining):
    from corsi.adapters.benchmark.cannbench.measurements.paired_comparison import measure_pair

    if set(arguments) != {"A", "B", "descriptions"}:
        raise ValueError("Two source arms and descriptions are required")
    descriptions = arguments["descriptions"]
    if (
        not isinstance(descriptions, dict)
        or set(descriptions) != {"A", "B"}
        or any(
            not isinstance(value, str) or not 1 <= len(value.strip()) <= 160 or not value.isprintable()
            for value in descriptions.values()
        )
    ):
        raise ValueError("Expected short A/B mechanism descriptions")
    baseline = _project_sources(original)
    parent = _project_sources(files)
    if parent.keys() != baseline.keys():
        return dict(
            available=False, verdict="NO_VERDICT", reason="ablation_file_set_differs", descriptions=descriptions
        )
    if any(data != baseline[name] and not _editable_kernel(context, name) for name, data in parent.items()):
        return dict(
            available=False,
            verdict="NO_VERDICT",
            reason="ablation_protected_source_changed",
            descriptions=descriptions,
        )
    sources = {}
    for label in ("A", "B"):
        changes = arguments[label]
        if not isinstance(changes, dict) or set(changes) - parent.keys():
            raise ValueError("A/B changes must refer to existing source")
        if not all(isinstance(value, str) for value in changes.values()):
            raise ValueError("A/B source must be text")
        arm = dict(parent)
        for name, value in changes.items():
            data = value.encode()
            if data != parent[name] and not _editable_kernel(context, name):
                return dict(
                    available=False,
                    verdict="NO_VERDICT",
                    reason="ablation_protected_source_changed",
                    arm=label,
                    descriptions=descriptions,
                )
            arm[name] = data
        if sum(map(len, arm.values())) > context.max_bytes:
            raise ValueError("A/B source exceeds size limit")
        sources[label] = arm
    if sources.get("A") == sources.get("B"):
        return dict(available=False, verdict="NO_VERDICT", reason="ablation_arms_identical", descriptions=descriptions)
    return dict(
        measure_pair(state.benchmark, sources, set(state.cases.values()), timeout=remaining()),
        descriptions=descriptions,
    )


def _project_sources(files):
    return {
        name.removeprefix("project/"): data
        for name, data in files.items()
        if name.startswith("project/") and name != "project/DELIVERY.md"
    }


def _editable_kernel(context, name):
    path = Path(name)
    return (
        context.candidate.access(f"project/{name}") == "editable"
        and "op_kernel" in path.parts
        and path.suffix in {".cpp", ".cc", ".c", ".h", ".hpp", ".asc", ".cce"}
    )


def measure_kernel_experiment(experiment, files, *, context):
    """Measure an internal source-only experiment in the managed stage."""
    return _measure("kernel_experiment", {"experiment": experiment, "files": files}, context=context)


class _Budget(Exception):
    pass
