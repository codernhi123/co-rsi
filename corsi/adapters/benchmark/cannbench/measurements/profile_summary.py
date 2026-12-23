# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Small numeric profiler projection, also executed on the verifier (stdlib only).

Use ops-profiling's metric groups and target-kernel CSV selection, but retain
all target kernels rather than picking only the longest one. Ratios are never
converted to elapsed time. Tensor values, paths and arbitrary CSV text stay private.
"""

import csv
import json
import math
import re
import statistics
from pathlib import Path

GROUPS = (
    "timing",
    "PipeUtilization",
    "ArithmeticUtilization",
    "Memory",
    "MemoryL0",
    "MemoryUB",
    "L2Cache",
    "ResourceConflictRatio",
)
COUNTER = (
    r"(?:ratio|utilization|bandwidth|throughput|hit rate|"
    r"conflict|[a-z0-9]+_time\(us\)|[a-z0-9]+_cycles)"
)


FAILURE_LOG_BYTES = 16384


def failure_log(text, stage, *, accuracy=None):
    """Keep public failure/stack lines, never arbitrary prints or tensor dumps.

    This stdlib-only projection also runs on the verifier. The caller additionally
    redacts configured credentials at the platform boundary.
    """
    lines = []
    for line in str(text or "")[-131072:].splitlines():
        if re.search(
            r"golden|expected\s*[:=]|reference\s*[:=]|tensor\s*\(|\b(?:actual|output|input)\s*[:=]\s*\[",
            line,
            re.I,
        ):
            continue
        if not re.search(
            r'Traceback \(most recent call last\)|^\s*File "|\b\w*(?:Error|Exception)\b|\[ERROR\]|'
            r"error code|errcode:|fault kernel_name|subErrType|out of memory|segmentation fault|"
            r"SIG(?:SEGV|ABRT|KILL)|timed? ?out|timeout|精度不达标|精度校验|精度检查|"
            r"AI算子.*(?:失败|错误)|评测异常|\[staged_eval\]|^accuracy:",
            line,
            re.I,
        ):
            continue
        line = re.sub(r"(?i)((?:password|token|api_key|secret)\s*[:=]\s*)[^\s,;]+", r"\1<redacted>", line)
        line = re.sub(r"(?<![\w./])(?:[A-Za-z]:)?[/\\](?:[^\s:/\\'\"<>]+[/\\])+", "<path>/", line)
        line = re.sub(r"\[(?:\s*[-+\d.eE]+\s*,?){2,}\]", "<array omitted>", line)
        lines.append(re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", line))
    if accuracy:
        lines.append("accuracy: " + json.dumps(accuracy_projection(accuracy), allow_nan=False, sort_keys=True))
    encoded = "\n".join(lines).encode("utf-8")
    return dict(
        stage=stage,
        text=encoded[-FAILURE_LOG_BYTES:].decode("utf-8", "ignore"),
        truncated=len(encoded) > FAILURE_LOG_BYTES or len(str(text or "")) > 131072,
        filtered=True,
        available=bool(lines),
    )


def finite(value):
    if type(value) not in (int, float):
        return False
    return math.isfinite(value) and value >= 0


def kernel_times(case):
    times = case.get("op_times", {}).get("device_kernels", {})
    if not isinstance(times, dict):
        return {}
    result = {}
    for name, value in times.items():
        if isinstance(name, str) and re.fullmatch(r"[\w.<>:, +*()\[\]-]{1,200}", name) and finite(value):
            result[name] = value
    return result


def select_representatives(cases, count=2):
    """Slowest valid case, then a different dtype/shape regime when possible."""
    valid = [c for c in cases if c.get("status") == "success" and finite(c.get("elapsed_us"))]
    valid.sort(key=lambda c: c["elapsed_us"], reverse=True)
    picked, regimes = [], set()
    for case in valid:
        inputs = case.get("inputs", {})
        regime = json.dumps(inputs, sort_keys=True)
        if regime not in regimes:
            picked.append(case["case_id"])
            regimes.add(regime)
        if len(picked) >= count:
            break
    return picked


def accuracy_projection(value):
    if not isinstance(value, dict):
        return {}
    public_fields = (
        "threshold",
        "max_diff",
        "mean_diff",
        "mare",
        "mere",
        "mismatch_count",
        "mismatch_ratio",
        "total_count",
    )
    result = {k: value[k] for k in public_fields if finite(value.get(k))}
    if isinstance(value.get("passed"), bool):
        result["passed"] = value["passed"]
    return result


def runtime_details(reports, case):
    result = {}
    error = str(case.get("error_msg") or "")
    code = re.search(r"error code is (\d{5,6})\b", error)
    if code:
        result["runtime_code"] = int(code[1])
    if "out of memory" in error.lower():
        result["category"] = "out_of_memory"
    root = reports / "device-logs"
    for path in sorted(root.rglob("*.log"))[:16]:
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            continue
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 524288))
            text = stream.read(524288).decode("utf-8", "replace")
        kernel = re.search(r"fault kernel_name=([A-Za-z0-9_.$]{1,200})\b", text)
        if kernel:
            result["kernel"] = kernel[1]
        detail = re.search(r"errcode:\((\d+)\) errorStr: ([^\r\n]{1,240}?)\s+subErrType: (0x[0-9a-fA-F]+)", text)
        if detail:
            result.update(core_error=int(detail[1]), message=detail[2].strip(), sub_error=detail[3])
        selected = failure_log(text, "runtime")
        if selected["available"]:
            result["log"] = (result.get("log", "") + "\n" + selected["text"])[-FAILURE_LOG_BYTES:]
    return result


def device_initialization_failure(execution):
    output = "\n".join(str(execution.get(key) or "") for key in ("stdout", "stderr"))
    for signature in (
        "TsdOpen failed",
        "rtSetDevice execution failed",
        "Failed to start the device",
    ):
        if signature in output:
            return dict(category="device_initialization", message=signature)
    return None


def summarize(reports, operator, case_id, group="timing", steps=None):
    reports = Path(reports)
    candidates, correctness = [], []
    for path in reports.rglob("*_eval_*.json"):
        try:
            report = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        is_correctness = report.get("result_stage") == "correctness"
        rank = {"final": 3, "performance": 2}.get(report.get("result_stage"), 1)
        for op in report.get("operators", []):
            if op.get("rel_path") == operator:
                for case in op.get("cases", []):
                    if case.get("case_id") != case_id:
                        continue
                    if is_correctness:
                        correctness.append((path.stat().st_mtime_ns, case))
                    else:
                        candidates.append((bool(kernel_times(case)), rank, path.stat().st_mtime_ns, case))
    if not candidates and not correctness:
        return dict(available=False, reason="no_selected_case_report", case_id=case_id)
    case = max(candidates, key=lambda row: row[:3])[3] if candidates else {}
    checked = max(correctness, key=lambda row: row[0])[1] if correctness else case
    times = kernel_times(case)
    accuracy = checked.get("accuracy") or {}
    numeric = accuracy_projection(
        dict(accuracy.get("metadata") or {}, **{k: accuracy[k] for k in ("passed", "threshold") if k in accuracy})
    )
    result = dict(
        available=bool(times),
        case_id=case_id,
        metric_group=group,
        kernels=[dict(name=k, median_us=v) for k, v in times.items()],
        timing_semantics=(
            "Per-kernel median of summed launches per measurement iteration; overlapping kernels are not wall time"
        ),
        scope="kernel boundaries; no intra-kernel source-line attribution",
        counters=[],
    )
    result["case_accuracy"] = numeric
    if numeric.get("passed") is not True and checked.get("status") in {
        "failed",
        "error",
        "timeout",
    }:
        result["runtime_diagnostics"] = runtime_details(reports, checked)
    if numeric.get("passed") is False or checked.get("status") in {"failed", "error", "timeout"}:
        stage = "correctness" if numeric.get("passed") is False else "runtime"
        result["failure_log"] = failure_log(
            str(checked.get("error_msg") or "") + "\n" + result.get("runtime_diagnostics", {}).get("log", ""),
            stage,
            accuracy=numeric,
        )
    if finite(case.get("elapsed_us")):
        result["elapsed_us"] = case["elapsed_us"]
    result["steps"] = [
        dict(
            label=label,
            kernels=names,
            available=all(name in times for name in names),
            summed_kernel_us=sum(times[n] for n in names) if all(n in times for n in names) else None,
        )
        for label, names in (steps or {}).items()
    ]
    if group != "timing" and times:
        values = {}
        # Both torch_npu and msprof exports; never parse trace tensor/argument payloads.
        files = list(reports.rglob("kernel_details.csv")) + list(reports.rglob("op_summary_*.csv"))
        for path in sorted(files)[:64]:
            with path.open(encoding="utf-8-sig", errors="replace", newline="") as stream:
                for index, row in enumerate(csv.DictReader(stream)):
                    if index >= 100000:
                        break
                    name = row.get("Name") or row.get("Op Name")
                    if name not in times:
                        continue
                    for key, raw in row.items():
                        # Only performance counters, not IDs/addresses/shape or custom text.
                        if not key or len(key) > 100 or not re.search(COUNTER, key, re.I):
                            continue
                        try:
                            value = float(str(raw).strip().rstrip("%"))
                        except ValueError:
                            continue
                        if finite(value):
                            values.setdefault((name, key), []).append(value)
        result["counters"] = [
            dict(kernel=n, metric=k, median=statistics.median(v)) for (n, k), v in sorted(values.items())
        ][:128]
        result["counters_available"] = bool(result["counters"])
        if not result["counters"]:
            result["counter_reason"] = "requested group unsupported or no matching counter columns exported"
    return result


def public_measurement(value, request, case_id):
    """Revalidate verifier output at the platform boundary; never forward raw JSON."""
    if not isinstance(value, dict) or value.get("case_id") != case_id:
        return dict(available=False, reason="probe_identity_mismatch", case_id=case_id)
    times = kernel_times(
        dict(
            op_times=dict(
                device_kernels={
                    r.get("name"): r.get("median_us") for r in value.get("kernels", [])[:64] if isinstance(r, dict)
                }
            )
        )
    )
    counters = []
    for row in value.get("counters", [])[:128]:
        if not isinstance(row, dict):
            continue
        key = row.get("metric")
        if row.get("kernel") not in times or not isinstance(key, str) or len(key) > 100:
            continue
        if re.fullmatch(r"[\w ()%/.,:-]+", key) and re.search(COUNTER, key, re.I) and finite(row.get("median")):
            counters.append({k: row[k] for k in ("kernel", "metric", "median")})
    result = dict(
        available=bool(times),
        case_id=case_id,
        metric_group=request["metric_group"],
        kernels=[dict(name=k, median_us=v) for k, v in times.items()],
        counters=counters,
        counters_available=bool(counters),
        steps=[
            dict(
                label=label,
                kernels=names,
                available=all(n in times for n in names),
                summed_kernel_us=sum(times[n] for n in names) if all(n in times for n in names) else None,
            )
            for label, names in request.get("steps", {}).items()
        ],
        timing_semantics=(
            "Per-kernel median of summed launches per measurement iteration; overlapping kernels are not wall time"
        ),
        scope="kernel boundaries; no intra-kernel source-line attribution",
    )
    if finite(value.get("elapsed_us")):
        result["elapsed_us"] = value["elapsed_us"]
    result["pipeline_times"] = [
        dict(kernel=r["kernel"], pipeline=r["metric"], busy_time_us=r["median"])
        for r in counters
        if re.search(r"(?:mte[123]|vec|scalar|cube|aiv|aic)_time\(us\)", r["metric"], re.I)
    ]
    if not times:
        result["reason"] = (
            "no_selected_case_report"
            if value.get("reason") == "no_selected_case_report"
            else "no_selected_case_kernel_timing"
        )
    accuracy = accuracy_projection(value.get("case_accuracy"))
    passed = accuracy.get("passed")
    result["correctness_status"] = "passed" if passed is True else "failed" if passed is False else "unknown"
    result["case_accuracy"] = accuracy
    detail = value.get("runtime_diagnostics")
    if isinstance(detail, dict):
        diagnostics = {k: detail[k] for k in ("runtime_code", "core_error") if type(detail.get(k)) is int}
        for k, pattern in (
            ("kernel", r"[A-Za-z0-9_.$]{1,200}"),
            ("sub_error", r"0x[0-9a-fA-F]{1,12}"),
            ("category", r"out_of_memory"),
        ):
            if isinstance(detail.get(k), str) and re.fullmatch(pattern, detail[k]):
                diagnostics[k] = detail[k]
        if isinstance(detail.get("message"), str):
            diagnostics["message"] = (
                re.sub(r"(?:[A-Za-z]:)?[/\\][^\s'\"]+", "<path>", detail["message"].splitlines()[0][:240])
                if detail["message"]
                else ""
            )
        if diagnostics:
            result["runtime_diagnostics"] = diagnostics
            result.update(correctness_status="failed", reason="probe_runtime_failed")
    if passed is False and "runtime_diagnostics" not in result:
        result["reason"] = "probe_accuracy_failed"
    if result["correctness_status"] == "failed" or value.get("failure_log"):
        log = value.get("failure_log", {})
        log = log if isinstance(log, dict) else {}
        stage = "runtime" if result.get("runtime_diagnostics") or log.get("stage") == "runtime" else "correctness"
        if stage == "runtime" and log.get("available") is True:
            result.update(correctness_status="failed", reason="probe_runtime_failed")
        result["failure_log"] = failure_log(log.get("text", ""), stage, accuracy=accuracy)
        result["failure_log"]["truncated"] |= log.get("truncated") is True
    if not counters and request["metric_group"] != "timing":
        result["counter_reason"] = "unsupported_or_missing_counter_columns"
    return result


def _main():
    import sys

    request = json.loads(Path(sys.argv[2]).read_text())
    value = summarize(
        sys.argv[1],
        request["operator"],
        request["case_id"],
        request["metric_group"],
        request.get("steps"),
    )
    Path(sys.argv[3]).write_text(json.dumps(value, allow_nan=False))


if __name__ == "__main__":
    _main()
