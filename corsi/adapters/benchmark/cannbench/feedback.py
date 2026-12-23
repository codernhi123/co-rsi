# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Allowlisted public diagnostics; never return raw grader logs or tensor values."""

import math
import re
import shlex
from pathlib import Path, PurePosixPath

from corsi.contracts.benchmark import AdapterError
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

COMPILE_LOG_BYTES = 16384


def compile_log_tail(config, project, *, timeout):
    """Read only the fixed build log inside this grading workspace."""
    if timeout <= 0:
        return ""
    try:
        if config["kind"] == "ssh":
            from corsi.adapters.target.cannbench.client import _ssh_binary

            path = shlex.quote(str(PurePosixPath(project) / "_compile.log"))
            result = _ssh_binary(
                config,
                f"test ! -L {path} && test -f {path} && tail -c {COMPILE_LOG_BYTES} -- {path}",
                timeout=min(5, timeout),
            )
            if result["timed_out"] or result["code"] != 0:
                return ""
            data = result["stdout"]
        else:
            path = Path(project) / "_compile.log"
            if path.is_symlink() or not path.is_file():
                return ""
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - COMPILE_LOG_BYTES))
                data = stream.read(COMPILE_LOG_BYTES)
    except (OSError, RuntimeError, AdapterError):
        return ""
    text = redact_text(data[-COMPILE_LOG_BYTES:].decode("utf-8", "replace"), secrets_from(config))
    text = re.sub(r"(?<![\w./])(?:[A-Za-z]:)?[/\\](?:[^\s:/\\'\"<>]+[/\\])+", "<path>/", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip()


def numeric_fields(value, keys):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in keys if type(value.get(key)) in (int, float) and math.isfinite(value[key])}


def compiler_diagnostics(text):
    # Compiler diagnostics only. Source excerpts, checker error messages, stdout
    # dumps and nested perf objects may contain answers and are never projected.
    compiler = []
    secrets = secrets_from()
    for line in text.splitlines():
        match = re.match(
            r"^\s*(?:[^\s:]+[/\\])?([\w.-]+\.(?:cpp|cc|cce|asc|h|hpp)):"
            r"(\d+)(?::(\d+))?:\s*((?:fatal )?error|warning):\s*(.*)$",
            line,
        )
        if match:
            file, number, column, level, message = match.groups()
        else:
            # BiSheng backend errors can have no source location. Accept only
            # compiler prefixes or the explicit LLVM backend diagnostic.
            match = re.match(
                r"^\s*(?:(?:bisheng|clang(?:\+\+)?|clang-[0-9]+):\s*)"
                r"((?:fatal )?error):\s*(.+)$",
                line,
            )
            if match is None:
                match = re.match(r"^\s*(fatal error):\s*(error in backend: .+)$", line)
            if match is None:
                continue
            file = number = column = None
            level, message = match.groups()
        message = redact_text(message, secrets)
        message = re.sub(r"(?:[A-Za-z]:)?[/\\][^\s'\"]+", "<path>", message)
        entry = dict(
            file=file,
            line=int(number) if number else None,
            column=int(column) if column else None,
            level=level,
            message=message[:500],
        )
        if entry not in compiler:
            compiler.append(entry)
    return sorted(compiler, key=lambda item: item["level"] == "warning")[:30]


def build_status(output):
    if "[staged_eval] stage 2/3: correctness" in output:
        return "passed"
    if "[staged_eval] compile rejected:" in output or "编译失败（rc=" in output:
        return "failed"
    return "unknown"


def public_feedback(report, task, execution, public_cases):
    from corsi.adapters.benchmark.cannbench.measurements.profile_summary import failure_log

    cases = []
    operators = report.get("operators", []) if isinstance(report, dict) else []
    for operator in operators:
        if not isinstance(operator, dict) or (
            operator.get("rel_path"),
            operator.get("operator"),
        ) != (task.public_input["spec_dir"], task.public_input["official_name"]):
            continue
        for case in operator.get("cases", []):
            if not isinstance(case, dict) or case.get("case_id") not in public_cases:
                continue
            row = dict(case_id=case["case_id"], inputs=public_cases[case["case_id"]])
            row.update(numeric_fields(case, ("elapsed_us", "baseline_perf_us", "speedup", "perf_score", "t_hw_us")))
            if case.get("status") in {"success", "failed", "error", "timeout", "skipped"}:
                row["status"] = case["status"]
            accuracy = case.get("accuracy")
            if isinstance(accuracy, dict):
                row["accuracy"] = numeric_fields(accuracy, ("threshold",))
                if isinstance(accuracy.get("passed"), bool):
                    row["accuracy"]["passed"] = accuracy["passed"]
                row["accuracy"].update(
                    numeric_fields(
                        accuracy.get("metadata"),
                        (
                            "max_diff",
                            "mean_diff",
                            "mare",
                            "mere",
                            "mismatch_count",
                            "mismatch_ratio",
                            "total_count",
                        ),
                    )
                )
            if isinstance(case.get("perf_collection_failed"), bool):
                row["perf_collection_failed"] = case["perf_collection_failed"]
            if case.get("failure_type") in {
                "accuracy",
                "precision",
                "runtime",
                "timeout",
                "compile",
                "performance",
            }:
                row["failure_type"] = case["failure_type"]
            if row.get("accuracy", {}).get("passed") is False or row.get("status") in {
                "failed",
                "error",
                "timeout",
            }:
                stage = "correctness" if row.get("accuracy", {}).get("passed") is False else "runtime"
                row["failure_log"] = failure_log(
                    redact_text(str(case.get("error_msg") or ""), secrets_from()),
                    stage,
                    accuracy=row.get("accuracy"),
                )
            cases.append(row)
    output = execution.get("stdout", "") + "\n" + execution.get("stderr", "")
    compile_log = execution.get("compile_log", "")
    result = dict(
        schema_version=1,
        visibility="shared-public-suite",
        operator=task.public_input["spec_dir"],
        cases=cases,
        compiler_diagnostics=compiler_diagnostics(compile_log + "\n" + output),
        evaluation=dict(
            exit_code=execution.get("code"),
            timed_out=bool(execution.get("timed_out")),
            build_status=build_status(output),
        ),
        profiler=dict(
            available=False,
            reason="Only case timings are projected; no pipeline counters were supplied",
        ),
    )
    if report:
        result["counts"] = numeric_fields(report, ("total_cases", "passed_cases", "failed_cases"))
    if compile_log:
        result["compile_log"] = compile_log
    if isinstance(execution.get("measurement_device"), str):
        result["evaluation"]["measurement_device"] = execution["measurement_device"]
    if execution.get("code") not in (None, 0) or execution.get("timed_out"):
        result["failure_log"] = failure_log(
            redact_text(output, secrets_from()), "timeout" if execution.get("timed_out") else "runtime"
        )
        result["failure_log"].update(exit_code=execution.get("code"), timed_out=bool(execution.get("timed_out")))
    return result
