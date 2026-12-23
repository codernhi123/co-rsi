# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Platform-owned quick measurements; formal scores never consume probe results."""

import json
import re
import shlex
import time
import uuid
from pathlib import Path, PurePosixPath

import yaml

from corsi.adapters.benchmark.cannbench.benchmark import locate_tasks
from corsi.adapters.benchmark.cannbench.feedback import (
    build_status,
    compile_log_tail,
    compiler_diagnostics,
)
from corsi.adapters.benchmark.cannbench.measurements.profile_summary import (
    GROUPS,
    failure_log,
    public_measurement,
)
from corsi.adapters.shared.project_bundle import digest, pack, unpack
from corsi.adapters.target.cannbench.client import _format, _ssh, _ssh_binary, dispatch_remote
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.process.command import bash_command, run
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

DEFAULTS = dict(
    enabled=True,
    automatic=False,
    representative_cases=2,
    max_calls=None,
    timeout=120,
    total_timeout=240,
    experiment_image="corsi-cannbench-probe:local",
    metric_groups=["PipeUtilization"],
)


def normalize(config):
    from corsi.substrate.configuration import fields, integer, number

    value = fields(config or {}, DEFAULTS)
    groups = value["metric_groups"]
    if not isinstance(groups, list) or not groups:
        raise ValueError("profiling.metric_groups must contain distinct supported groups")
    if len(groups) > len(GROUPS) or any(g not in GROUPS for g in groups) or len(set(groups)) != len(groups):
        raise ValueError("profiling.metric_groups must contain distinct supported groups")
    value["metric_groups"] = list(groups)
    if not isinstance(value["experiment_image"], str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]{0,255}", value["experiment_image"]
    ):
        raise ValueError("profiling.experiment_image requires an installed sandbox image")
    for key in ("enabled", "automatic"):
        if not isinstance(value[key], bool):
            raise ValueError(f"profiling.{key} must be boolean")
    # Legacy max_calls is accepted but no longer limits interactive evidence.
    value["max_calls"] = None
    for key, maximum in (("representative_cases", 3),):
        integer(value[key], key, 1)
        if value[key] > maximum:
            raise ValueError(f"profiling.{key} exceeds {maximum}")
    for key in ("timeout", "total_timeout"):
        number(value[key], key)
        if value[key] > 600:
            raise ValueError(f"profiling.{key} exceeds 600 seconds")
    return value


def public_case_ids(config):
    operator = config["operators"][0]
    path = locate_tasks(config["dataset_root"]) / operator / "cases.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {
        str(c["case_id"]): f"{operator}_{c['case_id']}"
        for c in raw.get("cases", [])
        if isinstance(c, dict) and re.fullmatch(r"[0-9]{1,12}", str(c.get("case_id", "")))
    }


def validate_request(request, cases):
    if isinstance(request, dict) and request.get("kind") == "experiment":
        if (
            set(request) != {"kind", "experiment"}
            or not isinstance(request["experiment"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", request["experiment"])
        ):
            raise ValueError("Expected a simple experiment ID, not a path or command")
        return dict(request)
    from corsi.adapters.benchmark.cannbench.measurements.native_profile import METRICS, OPTIONS, validate

    if not isinstance(request, dict) or set(request) - ({"case_id", "metric_group", "steps"} | OPTIONS):
        raise ValueError("Only case_id, metric_group and steps are accepted")
    case = request.get("case_id")
    if not isinstance(case, str) or case not in cases:
        raise ValueError("Unknown public case ID")
    group = request.get("metric_group", "timing")
    validate(request)
    if group not in (GROUPS if request.get("tool", "torch") == "torch" else METRICS[request["tool"]]):
        raise ValueError("Unknown metric group")
    steps = request.get("steps", {})
    if not isinstance(steps, dict) or len(steps) > 16:
        raise ValueError("Expected at most 16 named kernel steps")
    for label, names in steps.items():
        if not isinstance(label, str) or not 1 <= len(label) <= 64:
            raise ValueError("Invalid step mapping")
        if not isinstance(names, list) or not 1 <= len(names) <= 16:
            raise ValueError("Invalid step mapping")
        if any(not isinstance(n, str) or not 1 <= len(n) <= 200 for n in names) or len(set(names)) != len(names):
            raise ValueError("Expected distinct exact kernel names")
    return dict(case_id=case, metric_group=group, steps=steps, **{k: request[k] for k in OPTIONS if k in request})


def build_feedback(execution, log=""):
    output = execution.get("stdout", "") + "\n" + execution.get("stderr", "")
    status = build_status(output)
    if status == "failed":
        return dict(build_status=status, compiler_diagnostics=compiler_diagnostics(log + "\n" + output))
    return dict(build_status=status)


def measure(benchmark, data, request, *, timeout):
    """Build and measure exactly one selected public case through the frozen scorer.

    Existing official setup, verifier lock, installation and correctness guard are
    retained. Only the subset, repeats and optional profiler metric group change.
    """
    request = validate_request(request, public_case_ids(benchmark.config))
    started = time.monotonic()
    from corsi.adapters.benchmark.cannbench.device_selection import (
        isolated_command,
        leased_device_config,
    )

    workspace = benchmark.directory / "probe-workspaces" / uuid.uuid4().hex
    with leased_device_config(benchmark, workspace.name, timeout=timeout) as (config, assignment):
        return _run_measure_probe(
            benchmark, data, request, config, assignment, workspace, started, timeout, isolated_command
        )


def _run_measure_probe(benchmark, data, request, config, assignment, workspace, started, timeout, isolated_command):
    if "scripts/run_evaluation.sh" not in config["command"]:
        raise ValueError("Quick probes require the CANNBench run_evaluation.sh scoring entry")
    operator = benchmark.config["operators"][0]
    from corsi.adapters.benchmark.cannbench.benchmark import _selected

    record = _selected(benchmark.config)[0]
    reports, tools = workspace / "reports", workspace / "tools"
    tools.mkdir(parents=True)
    reports.mkdir()
    unpack(data, workspace / "project")
    from corsi.adapters.shared.project_bundle import tree_digest

    source_id = tree_digest(workspace / "project")
    source = Path(__file__).parent
    (tools / "run_profiled_evaluation.py").write_bytes((source / "scripts" / "run_profiled_evaluation.py").read_bytes())
    (tools / "summary.py").write_bytes((source / "profile_summary.py").read_bytes())
    (tools / "profiler_diagnostics.py").write_bytes((source / "profiler_diagnostics.py").read_bytes())
    native = request.get("tool", "torch") != "torch"
    if native:
        from corsi.adapters.benchmark.cannbench.measurements.native_profile import REPORT_SKILL

        (tools / "native_export.py").write_bytes((source / "native_export.py").read_bytes())
        for relative in [
            "scripts/collect_profile.py",
            Path("tools") / ("tool-" + request["tool"]) / "scripts" / (request["tool"] + "_tools.py"),
        ]:
            dest = tools / "report" / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes((REPORT_SKILL / relative).read_bytes())
    (tools / "request.json").write_text(
        json.dumps(
            dict(
                request,
                metric_group="timing" if native else request["metric_group"],
                operator=operator,
                case_id=public_case_ids(benchmark.config)[request["case_id"]],
            )
        )
    )
    values = dict(
        cann_bench=config["cwd"],
        project=str(workspace / "project"),
        reports=str(reports),
        task=operator,
        task_dir=f"tasks/{operator}",
        operator=record["official_name"],
        device=config["device"],
        run_id=benchmark.run_id,
        nonce=uuid.uuid4().hex,
    )

    def remaining():
        budget = timeout - (time.monotonic() - started)
        if budget <= 0:
            raise TimeoutError("Probe time budget exhausted")
        return budget

    is_ssh = config["kind"] in ("ssh", "detached_ssh")
    if is_ssh:
        benchmark.upload_grading_workspace(config, workspace, values, remaining())
        remote_tools = str(PurePosixPath(values["remote_project"]).parent / "probe-tools")
        uploaded = _ssh_binary(
            config,
            "mkdir -p " + shlex.quote(remote_tools) + " && tar -xzf - -C " + shlex.quote(remote_tools),
            timeout=remaining(),
            data=pack(tools),
        )
        if uploaded["timed_out"] or uploaded["code"] != 0:
            raise RuntimeError("Probe tools staging failed")
        tool_path = remote_tools
    else:
        tool_path = str(tools.resolve())
    # Never accept application scripts or command templates from an Agent.
    command = _format(config["command"], values)
    if config.get("device_selection"):
        command = isolated_command(command, values)
    if "scripts/run_evaluation.sh" not in command:
        raise ValueError("Quick probes require the CANNBench run_evaluation.sh scoring entry")
    native_command = command
    if not native and request["metric_group"] != "timing":
        entry = "bash scripts/run_evaluation.sh"
        if command.count(entry) != 1:
            raise ValueError("Metric probes require one bash scripts/run_evaluation.sh entry")
        wrapper = PurePosixPath(tool_path) / "run_profiled_evaluation.py"
        command = command.replace(entry, shlex.join(["python3", "-I", str(wrapper), request["metric_group"]]), 1)
    command += (
        " --case-id " + request["case_id"] + " --warmup 1 --repeat 3 --no-perf-batch-cases --profiler-level Level1"
    )
    log_dir = shlex.quote(str(PurePosixPath(values["reports"]) / "device-logs"))
    prefix = "mkdir -p " + log_dir + " && export ASCEND_PROCESS_LOG_PATH=" + log_dir + " && "
    script = prefix + ("cd " + shlex.quote(config["cwd"]) + " && " if config["cwd"] else "") + command
    script = "timeout --kill-after=5s " + str(max(1, int(remaining()))) + "s bash -lc " + shlex.quote(script)
    result = (
        dispatch_remote(benchmark, workspace, config, values, script, timeout=remaining())
        if is_ssh
        else run(bash_command(script), timeout=remaining())
    )
    # Store private receipts only; never return arbitrary stdout/stderr to Agents.
    (workspace / "execution.json").write_text(json.dumps(result, ensure_ascii=False))
    build = build_feedback(result)
    build["measurement_device"] = config["device"]
    build["device_assignment"] = assignment
    build.update(
        case_id=public_case_ids(benchmark.config)[request["case_id"]],
        source_sha256=source_id,
        project_sha256=digest(data),
        diagnostic_only=True,
    )
    if result["code"] != 0 or result["timed_out"]:
        output = redact_text(result.get("stdout", "") + "\n" + result.get("stderr", ""), secrets_from(config))
        build["failure_log"] = failure_log(output, "timeout" if result["timed_out"] else "runtime")
        build["failure_log"].update(exit_code=result["code"], timed_out=bool(result["timed_out"]))
    if build["build_status"] == "failed":
        log = compile_log_tail(config, values["project"], timeout=timeout - (time.monotonic() - started))
        build.update(build_feedback(result, log))
        if log:
            build["compile_log"] = log
        return dict(available=False, reason="probe_build_failed", **build)
    if result["timed_out"] or result["code"] == 124 or time.monotonic() - started >= timeout:
        return dict(available=False, reason="probe_timeout", **build)
    from corsi.adapters.benchmark.cannbench.measurements.profile_summary import (
        device_initialization_failure,
    )

    failure = device_initialization_failure(result) if result["code"] != 0 else None

    def unavailable(reason):
        value = dict(available=False, reason=reason, **build)
        if failure:
            value.update(
                reason="probe_device_initialization_failed", correctness_status="unknown", runtime_diagnostics=failure
            )
        return value

    tool_dir = PurePosixPath(tool_path)
    summary_path = str(tool_dir / "result.json")
    summary_command = (
        "python3 -I "
        + shlex.quote(str(tool_dir / "summary.py"))
        + " "
        + " ".join(shlex.quote(v) for v in (values["reports"], str(tool_dir / "request.json"), summary_path))
    )
    # The summary is stdlib-only, independent of SDK/venv and candidate PYTHONPATH.
    try:
        parsed = (
            _ssh(config, summary_command, timeout=remaining())
            if is_ssh
            else run(bash_command(summary_command), timeout=remaining())
        )
    except (AdapterError, TimeoutError):
        return unavailable("probe_summary_unavailable")
    if parsed["timed_out"] or parsed["code"] != 0:
        return unavailable("probe_summary_unavailable")
    if is_ssh:
        try:
            fetched = _ssh_binary(config, "cat " + shlex.quote(summary_path), timeout=remaining())
        except (AdapterError, TimeoutError):
            return unavailable("probe_result_unavailable")
        if fetched["timed_out"] or fetched["code"] != 0 or len(fetched["stdout"]) > 65536:
            return unavailable("probe_result_unavailable")
        value = json.loads(fetched["stdout"])
    else:
        value = json.loads(Path(summary_path).read_text())
    value = public_measurement(
        value,
        dict(request, metric_group="timing") if native else request,
        public_case_ids(benchmark.config)[request["case_id"]],
    )
    if failure and not value["available"]:
        value.setdefault("runtime_diagnostics", failure)
        value["correctness_status"] = "unknown"
        value["reason"] = "probe_device_initialization_failed"
    runtime = value.get("runtime_diagnostics", {})
    if "message" in runtime:
        runtime["message"] = redact_text(runtime["message"], secrets_from())
    if value["available"]:
        build["build_status"] = "passed"
    receipt_log = value.get("failure_log")
    value.update(build)
    if receipt_log:
        previous = build.get("failure_log", {})
        value["failure_log"] = failure_log(
            redact_text(previous.get("text", "") + "\n" + receipt_log["text"], secrets_from(config)),
            receipt_log["stage"],
            accuracy=value.get("case_accuracy"),
        )
        value["failure_log"]["truncated"] |= previous.get("truncated", False) or receipt_log.get("truncated", False)
        if "exit_code" in previous:
            value["failure_log"].update(exit_code=previous["exit_code"], timed_out=previous["timed_out"])
    value.update(
        project_sha256=digest(data),
        elapsed_seconds=round(time.monotonic() - started, 3),
        source_sha256=source_id,
        diagnostic_only=True,
        warmup=1,
        repeat=3,
    )
    from corsi.adapters.benchmark.cannbench.measurements.profiler_diagnostics import attach_storage_failure

    attach_storage_failure(benchmark, values, tool_path, value, remaining)
    if native and value.get("available") and value.get("correctness_status") == "passed":
        from corsi.adapters.benchmark.cannbench.measurements.native_profile import collect

        names = [k["name"] for k in value.get("kernels", [])]
        try:
            value["native_profile"] = collect(
                config,
                values,
                tool_path,
                native_command,
                request,
                names,
                remaining,
                reports,
                dispatch=(
                    lambda script: dispatch_remote(
                        benchmark,
                        workspace.with_name(workspace.name + "-native"),
                        config,
                        values,
                        script,
                        timeout=remaining(),
                    )
                )
                if config["kind"] == "ssh"
                else None,
            )
        except (AdapterError, ValueError, OSError) as exc:
            if isinstance(exc, AdapterError) and (exc.facts or {}).get("remote_execution"):
                raise
            # Retain the already verified source/case evidence even if native
            # collection, parsing or artifact retrieval runs out of budget.
            value["native_profile"] = dict(
                available=False,
                tool=request["tool"],
                diagnostic_only=True,
                reason="native_collection_or_export_unavailable",
                error_type=type(exc).__name__,
            )
        raw = value["native_profile"].get("raw_archive")
        if raw:
            raw["path"] = (reports / raw["path"]).relative_to(benchmark.directory).as_posix()
        value["available"] = value["native_profile"]["available"]
        if not value["available"]:
            value["reason"] = value["native_profile"].get("reason", "native_collection_unavailable")
        value["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return value
