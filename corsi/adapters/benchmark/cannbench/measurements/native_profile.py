"""Native CANN diagnostic collection; never a source of formal Gate scores."""

import base64
import hashlib
import json
import posixpath
import re
import shlex
from pathlib import Path

METRICS = {
    "msprof": {
        "timing",
        "PipeUtilization",
        "ArithmeticUtilization",
        "Memory",
        "MemoryL0",
        "MemoryUB",
        "L2Cache",
        "ResourceConflictRatio",
    },
    "msopprof": {
        "BasicInfo",
        "Roofline",
        "Occupancy",
        "MemoryDetail",
        "TimelineDetail",
        "KernelScale",
        "Source",
        "PCSampling",
        "PipeTimeline",
        "InstrTimeline",
        "PipeUtilization",
        "ArithmeticUtilization",
        "Memory",
        "MemoryL0",
        "MemoryUB",
        "L2Cache",
        "ResourceConflictRatio",
    },
}
OPTIONS = {"tool", "kernel", "launch_count", "warm_up", "replay_mode", "instr_pipe"}
REPORT_SKILL = Path("/opt/cannbot/stages/ops-profiling-report")


def preserve_raw_archive(service, value):
    """Persist private native originals before the Agent staging tree is removed.

    The normal Worker artifact channel is durable; a path in private-profiling
    is not. Keep bytes in a separate private artifact, never in model feedback.
    """
    profile = value.get("native_profile", {})
    ref = profile.get("raw_archive", {})
    if not ref.get("path"):
        return
    from corsi.adapters.benchmark.cannbench.benchmark import read_regular

    if type(ref.get("bytes")) is not int or not 0 <= ref["bytes"] <= 64 * 1024 * 1024:
        raise ValueError("Native archive exceeds persistence bound")
    data = read_regular(service.benchmark.directory, ref["path"])
    identity = hashlib.sha256(data).hexdigest()
    if len(data) != ref["bytes"] or identity != ref["sha256"]:
        raise ValueError("Native archive identity changed before persistence")
    name = "native-profiler-raw-" + identity
    saved = getattr(service, "native_archives", set())
    if identity not in saved:
        service.ctx.record(
            name,
            dict(
                schema="corsi-native-profile-raw-v1",
                visibility="private",
                encoding="base64",
                sha256=identity,
                bytes=len(data),
                data=base64.b64encode(data).decode("ascii"),
            ),
        )
        saved.add(identity)
        service.native_archives = saved
    profile["raw_archive"] = dict(
        artifact=name + ".json", sha256=identity, bytes=len(data), visibility="private", encoding="base64"
    )


def has_requested_metrics(request, projected):
    tables = projected.get("tables", [])
    if request["tool"] == "msprof":
        if request["metric_group"] == "timing":
            return bool(tables)
        return any(
            any(re.search(r"ratio|bw|cycles|instructions", key, re.I) for key in row["metrics"])
            for table in tables
            for row in table["rows"]
        )
    stems = {Path(t["file"]).stem.lower() for t in tables}
    group = request["metric_group"]
    if group == "BasicInfo":
        return "opbasicinfo" in stems
    if group == "Roofline":
        return {"memory", "arithmeticutilization"}.issubset(stems)
    if group in {"TimelineDetail", "PipeTimeline", "InstrTimeline"}:
        return bool(projected.get("kernel_timeline"))
    return any(group.lower() in stem for stem in stems)


def validate(request):
    tool = request.get("tool", "torch")
    if tool == "torch":
        if OPTIONS.intersection(request) - {"tool"}:
            raise ValueError("Native tool options require msprof or msopprof")
        return
    if tool not in METRICS or request.get("metric_group", "timing") not in METRICS[tool]:
        raise ValueError("Unsupported native tool or metric group")
    kernel = request.get("kernel")
    if kernel is not None and (
        not isinstance(kernel, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.$:<> ,()-]{0,199}", kernel)
    ):
        raise ValueError("Expected a runtime kernel symbol, not a command or path")
    if tool == "msopprof" and not kernel:
        raise ValueError("msopprof requires --kernel from a measured target kernel roster")
    for key, default, maximum in (("launch_count", 1, 64), ("warm_up", 3, 20)):
        value = request.get(key, default)
        minimum = 1 if key == "launch_count" else 0
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError("Invalid native sampling bound")
    if request.get("replay_mode", "kernel") not in {"kernel", "application"}:
        raise ValueError("Unsupported replay mode")
    if request.get("instr_pipe", "ALL") not in {"ALL", "VEC", "SCALAR", "MTE1", "MTE2", "MTE3", "CUBE", "FIXP"}:
        raise ValueError("Unsupported instruction pipe")
    if tool == "msprof" and set(request).intersection({"launch_count", "warm_up", "replay_mode", "instr_pipe"}):
        raise ValueError("Replay options are msopprof-only")


def argv(request, output, application):
    tool = request["tool"]
    if tool == "msprof":
        args = ["msprof", "--output=" + output, "--task-time=on", "--runtime-api=on"]
        if request["metric_group"] == "timing":
            args += ["--ai-core=off"]
        else:
            args += ["--aic-metrics=" + request["metric_group"]]
    else:
        args = [
            "msopprof",
            "--output=" + output,
            "--aic-metrics=" + request["metric_group"],
            "--kernel-name=" + re.escape(request["kernel"]),
            "--warm-up=" + str(request.get("warm_up", 3)),
            "--launch-count=" + str(request.get("launch_count", 1)),
            "--replay-mode=" + request.get("replay_mode", "kernel"),
        ]
        if request["metric_group"] == "InstrTimeline":
            args += ["--instr-timeline-pipe=" + request.get("instr_pipe", "ALL")]
    return args + application


def collect(config, values, tool_path, command, request, target_names, remaining, local_reports, *, dispatch=None):
    """Run a frozen official single-case application, then preserve bounded raw data.

    The caller has already verified this exact source/case. A separate single-pass
    correctness run supplies native launches, without nesting torch profiling.
    Target selection is tied to the official measured roster, not arbitrary names.
    """
    from corsi.adapters.target.cannbench.client import _ssh, _ssh_binary
    from corsi.substrate.process.command import bash_command, run
    from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

    def execute(script):
        if config["kind"] == "ssh":
            return _ssh(config, script, timeout=remaining())
        return run(bash_command(script), timeout=remaining())

    tool = request["tool"]
    kernel = request.get("kernel")
    if kernel and kernel not in target_names:
        return dict(available=False, reason="kernel_not_in_measured_target_roster", target_kernels=target_names)
    # Setup remains outside the profiler. Replace only the official application
    # entry; candidate installs and OPP isolation keep their existing semantics.
    entry = "bash scripts/run_evaluation.sh"
    if entry not in command:
        raise ValueError("Native probes require the frozen official application entry")
    output = posixpath.join(values["reports"], "native")
    application = ["bash", "scripts/run_evaluation.sh"]
    wrapped = shlex.join(argv(request, output, application))
    native = command.replace(entry, wrapped, 1)
    native += " --case-id " + request["case_id"] + " --single-pass --no-perf"
    # Native collectors inject their own runtime tracing; do not load the torch
    # metric adapter or retain a previous profiler configuration.
    script = "unset CORSI_PROFILE_GROUP; cd " + shlex.quote(config["cwd"]) + " && " + native
    script = "timeout --kill-after=5s " + str(max(1, int(remaining()))) + "s bash -lc " + shlex.quote(script)
    execution = dispatch(script) if dispatch is not None else execute(script)
    result = dict(
        tool=tool,
        metric_group=request["metric_group"],
        diagnostic_only=True,
        available=False,
        protocol=dict(
            application="official selected case; correctness launches",
            formal_score=False,
            target_kernels=target_names,
            cache="native tool; inspect warnings",
            replay_mode=request.get("replay_mode") if tool == "msopprof" else None,
            warm_up=request.get("warm_up", 3) if tool == "msopprof" else 0,
            launch_count=request.get("launch_count", 1) if tool == "msopprof" else None,
        ),
    )
    output_log = redact_text(execution.get("stdout", "") + "\n" + execution.get("stderr", ""), secrets_from(config))
    result.update(exit_code=execution["code"], timed_out=bool(execution["timed_out"]))
    if execution["code"] or execution["timed_out"]:
        from corsi.adapters.benchmark.cannbench.measurements.profile_summary import failure_log

        result.update(reason="native_collection_failed", failure_log=failure_log(output_log, "native-profiler"))
        return result
    # Use the original tool's parser on its native artifacts, not a fabricated
    # torch metric-group mapping. The complete bounded raw archive stays private.
    parser = posixpath.join(tool_path, "report", "tools", "tool-" + tool, "scripts", tool + "_tools.py")
    inspect = execute("python3 " + shlex.quote(parser) + " inspect " + shlex.quote(output) + " --brief")
    result["official_inspect_exit_code"] = inspect["code"]
    projection = execute(
        "python3 "
        + shlex.quote(posixpath.join(tool_path, "native_export.py"))
        + " "
        + shlex.quote(output)
        + " "
        + shlex.quote(json.dumps(target_names))
    )
    if projection["code"] or projection["timed_out"] or len(projection["stdout"]) > 1048576:
        result.update(reason="native_export_unavailable")
        return result
    projected = json.loads(projection["stdout"])
    result.update(projected)
    raw_command = (
        "python3 "
        + shlex.quote(posixpath.join(tool_path, "native_export.py"))
        + " "
        + shlex.quote(output)
        + " --archive"
    )
    if config["kind"] == "ssh":
        raw = _ssh_binary(config, raw_command, timeout=remaining())
        if not raw["code"] and not raw["timed_out"]:
            archive = Path(local_reports) / "native-raw.tar.gz"
            archive.write_bytes(raw["stdout"])
            result["raw_archive"] = dict(
                path=archive.name,
                sha256=hashlib.sha256(raw["stdout"]).hexdigest(),
                bytes=len(raw["stdout"]),
                visibility="private",
            )
        else:
            result["raw_archive_gap"] = "raw archive exceeds bound or retrieval failed; remote originals retained"
    # Complete text originals remain in the private archive. Public values only
    # include target-bound numbers and relative inventory, not arbitrary logs.
    result["available"] = has_requested_metrics(request, projected)
    result["requested_metric_available"] = result["available"]
    if not result["available"]:
        result["reason"] = "native_target_metrics_unavailable"
    return result
