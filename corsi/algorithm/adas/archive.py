# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Archive representation, bootstrap CI statistics, and Train metric extraction for ADAS."""

from __future__ import annotations

import json
import math
import random
from typing import Any


def normalized_score(score: float, direction: str) -> float:
    """Return higher-is-better score for uniform sorting across maximize/minimize metrics."""
    return float(score) if direction == "maximize" else -float(score)


def primary_metric_value(report: dict[str, Any], metric: str) -> float:
    """Extract numeric aggregate value for the declared primary metric."""
    metrics = report.get("metrics") or {}
    raw = metrics.get(metric)
    if isinstance(raw, dict):
        for key in ("mean", "value", "score"):
            candidate = raw.get(key)
            if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                return float(candidate)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    raise ValueError(f"Missing numeric primary metric {metric!r} in evaluation report")


def metric_direction(report: dict[str, Any], metric: str) -> str:
    """Return 'maximize' or 'minimize' for the declared primary metric."""
    conditions = report.get("conditions") or {}
    declared = conditions.get("metrics") or {}
    spec = declared.get(metric)
    if isinstance(spec, dict) and spec.get("direction") in ("maximize", "minimize"):
        return str(spec["direction"])
    return "maximize"


def _percentile(sorted_values: list[float], fraction: float) -> float:
    """Linear-interpolated percentile matching standard numpy percentile semantics."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_values[0]
    pos = fraction * (n - 1)
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return sorted_values[low]
    weight = pos - low
    return sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight


def bootstrap_confidence_interval(
    scores: list[float],
    *,
    num_samples: int = 2000,
    confidence_level: float = 0.95,
    seed: int = 42,
) -> dict[str, Any]:
    """Compute deterministic bootstrap confidence interval and median matching ADAS fitness display."""
    cleaned = [float(value) for value in scores if isinstance(value, (int, float)) and math.isfinite(float(value))]
    pct_label = int(round(confidence_level * 100))
    if not cleaned:
        return dict(
            fitness=f"{pct_label}% Bootstrap Confidence Interval: (0.0%, 0.0%), Median: 0.0%",
            median=0.0,
            ci_lower=0.0,
            ci_upper=0.0,
        )

    rng = random.Random(seed)
    count = len(cleaned)
    means: list[float] = []
    for _ in range(num_samples):
        total = 0.0
        for _ in range(count):
            total += cleaned[rng.randrange(count)]
        means.append(total / count)
    means.sort()

    lower_q = (1.0 - confidence_level) / 2.0
    upper_q = 1.0 - lower_q
    ci_lower = _percentile(means, lower_q)
    ci_upper = _percentile(means, upper_q)
    median = _percentile(means, 0.5)

    unit_scale = all(0.0 <= value <= 1.0 for value in cleaned)
    if unit_scale:
        fitness = (
            f"{pct_label}% Bootstrap Confidence Interval: "
            f"({ci_lower * 100:.1f}%, {ci_upper * 100:.1f}%), Median: {median * 100:.1f}%"
        )
    else:
        fitness = (
            f"{pct_label}% Bootstrap Confidence Interval: "
            f"({ci_lower:.4f}, {ci_upper:.4f}), Median: {median:.4f}"
        )
    return dict(
        fitness=fitness,
        median=median,
        ci_lower=ci_lower,
        ci_upper=ci_upper,
    )


def _extract_result_output(result: dict[str, Any]) -> str:
    """Extract non-empty answer or artifact output text from one Target execute result."""
    answer = result.get("answer")
    if isinstance(answer, str) and answer.strip():
        return answer.strip()
    scoring_input = result.get("scoring_input")
    if isinstance(scoring_input, dict):
        scored_answer = scoring_input.get("answer")
        if isinstance(scored_answer, str) and scored_answer.strip():
            return scored_answer.strip()
        if scoring_input.get("result_artifacts"):
            return json.dumps(scoring_input["result_artifacts"], ensure_ascii=False)
    out = result.get("output")
    if isinstance(out, str) and out.strip():
        return out.strip()
    if isinstance(out, dict):
        if "answer" in out:
            nested_answer = out.get("answer")
            if isinstance(nested_answer, str) and nested_answer.strip():
                return nested_answer.strip()
            if out.get("result_artifacts"):
                return json.dumps(out["result_artifacts"], ensure_ascii=False)
            return ""
        if out.get("result_artifacts"):
            return json.dumps(out["result_artifacts"], ensure_ascii=False)
        if out:
            return json.dumps(out, ensure_ascii=False)
    elif out is not None:
        return json.dumps(out, ensure_ascii=False)
    if result.get("result_artifacts"):
        return json.dumps(result["result_artifacts"], ensure_ascii=False)
    payload = result.get("payload")
    if isinstance(payload, str) and payload.strip():
        return payload.strip()
    if isinstance(payload, (dict, list)) and payload:
        return json.dumps(payload, ensure_ascii=False)
    return ""


def _extract_call_error(call: dict[str, Any]) -> str:
    result = call.get("result")
    if isinstance(result, dict):
        err = result.get("error")
        if err:
            return str(err).strip()
    failure_facts = call.get("failure_facts")
    if isinstance(failure_facts, dict):
        err = failure_facts.get("error") or failure_facts.get("reason")
        if err:
            return str(err).strip()
    if call.get("error"):
        return str(call.get("error")).strip()
    return ""


def _extract_item_output_and_error(item: dict[str, Any]) -> tuple[str, str]:
    """Extract non-empty answer text and sanitized execution error message from one Train item."""
    output_text = ""
    error_text = ""
    calls = [call for call in (item.get("calls") or ()) if isinstance(call, dict)]
    if calls:
        execute_calls = [call for call in calls if call.get("stage") == "execute"]
        search_calls = execute_calls if execute_calls else calls
        for call in reversed(search_calls):
            result = call.get("result")
            if isinstance(result, dict):
                output_text = _extract_result_output(result)
                if output_text:
                    break
        allow_grade_errors = item.get("failed_stage") != "grade"
        error_calls = calls if allow_grade_errors else execute_calls
        for call in reversed(error_calls):
            error_text = _extract_call_error(call)
            if error_text:
                break
    elif item.get("output"):
        output_text = str(item.get("output")).strip()
    elif item.get("answer"):
        output_text = str(item.get("answer")).strip()

    if not error_text:
        status = str(item.get("status") or "")
        if status and status != "graded":
            public_fb = item.get("public_feedback")
            if isinstance(public_fb, dict):
                fb_err = public_fb.get("error") or public_fb.get("reason")
                error_text = str(fb_err) if fb_err else f"task status={status}"
            elif public_fb:
                error_text = str(public_fb)
            else:
                error_text = f"task status={status}"
    return output_text.strip(), error_text.strip()


def extract_train_metrics(
    report: dict[str, Any],
    metric: str,
    direction: str,
    *,
    bootstrap_samples: int = 2000,
    bootstrap_confidence: float = 0.95,
    seed: int = 42,
) -> dict[str, Any]:
    """Extract aggregate score, per-task scores, failure counts, and Bootstrap CI from a Train report."""
    score = primary_metric_value(report, metric)
    items = list(report.get("items") or ())
    per_task_scores: list[float] = []
    graded_count = 0
    failed_count = 0
    non_empty_count = 0
    error_samples: list[str] = []

    conditions = report.get("conditions") or {}
    failure_scores = conditions.get("failure_scores") or {}
    fallback_fail = failure_scores.get(metric)
    if not isinstance(fallback_fail, (int, float)) or isinstance(fallback_fail, bool):
        fallback_fail = 0.0 if direction == "maximize" else None

    for item in items:
        if not isinstance(item, dict):
            continue
        task_id = str(item.get("task_id") or "")
        status = str(item.get("status") or "")
        scores = item.get("scores") or {}
        val = scores.get(metric)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            per_task_scores.append(float(val))
        elif status != "graded" and fallback_fail is not None:
            per_task_scores.append(float(fallback_fail))
        if status == "graded":
            graded_count += 1
        else:
            failed_count += 1
        output_text, error_text = _extract_item_output_and_error(item)
        if output_text:
            non_empty_count += 1
        if error_text and len(error_samples) < 5:
            snippet = error_text[:400] + ("..." if len(error_text) > 400 else "")
            error_samples.append(f"[{task_id or 'task'}] {snippet}")

    boot = bootstrap_confidence_interval(
        per_task_scores or [score],
        num_samples=bootstrap_samples,
        confidence_level=bootstrap_confidence,
        seed=seed,
    )
    total_count = len(items)
    failure_rate = (failed_count / total_count) if total_count > 0 else 0.0
    return dict(
        score=score,
        direction=direction,
        fitness=boot["fitness"],
        median=boot["median"],
        ci_lower=boot["ci_lower"],
        ci_upper=boot["ci_upper"],
        per_task_scores=per_task_scores,
        total_count=total_count,
        graded_count=graded_count,
        failed_count=failed_count,
        failure_rate=failure_rate,
        non_empty_count=non_empty_count,
        error_samples=error_samples,
    )


def snapshot_editable_files(
    runtime: Any,
    snapshot_id: str,
    editable_paths: tuple[str, ...],
    *,
    max_chars_per_file: int = 20000,
) -> dict[str, str]:
    """Capture UTF-8 text of editable files from a recorded snapshot for archive display."""
    view = runtime.view(snapshot_id)
    captured: dict[str, str] = {}
    for path in sorted(editable_paths):
        raw = view.files.get(path)
        if raw is None:
            continue
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        if len(content) > max_chars_per_file:
            content = content[:max_chars_per_file] + "\n... [truncated]"
        captured[path] = content
    return captured


def clean_archive_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Return the clean ADAS archive view (stripping transient reflection/debug_thought keys)."""
    result = dict(
        generation=entry.get("generation"),
        name=entry.get("name", ""),
        thought=entry.get("thought", ""),
        fitness=entry.get("fitness", ""),
    )
    files = entry.get("files")
    if isinstance(files, dict):
        if len(files) == 1:
            only_path, only_content = next(iter(files.items()))
            result["file"] = only_path
            result["code"] = only_content
        else:
            result["files"] = files
    return result


def _shrink_archive_entry(entry: dict[str, Any], max_chars: int) -> str:
    """Return a valid JSON string for one archive entry shrunk to fit within max_chars."""
    item = dict(entry)
    dumped = json.dumps(item, ensure_ascii=False)
    if len(dumped) <= max_chars:
        return dumped
    suffix = "... [truncated]"
    if isinstance(item.get("code"), str):
        base = dict(item, code="")
        avail = max(0, max_chars - len(json.dumps(base, ensure_ascii=False)) - len(suffix) - 8)
        item["code"] = (item["code"][:avail] + suffix) if avail > 0 else suffix
        dumped = json.dumps(item, ensure_ascii=False)
        if len(dumped) <= max_chars:
            return dumped
    if isinstance(item.get("files"), dict):
        shrunk_files: dict[str, str] = {}
        paths = sorted(item["files"])
        per_file = max(0, (max_chars - 240) // max(1, len(paths)))
        for path in paths:
            text = str(item["files"].get(path) or "")
            shrunk_files[path] = text if len(text) <= per_file else (text[:per_file] + suffix)
        item["files"] = shrunk_files
        dumped = json.dumps(item, ensure_ascii=False)
        if len(dumped) <= max_chars:
            return dumped
    item.pop("code", None)
    item.pop("files", None)
    dumped = json.dumps(item, ensure_ascii=False)
    if len(dumped) <= max_chars:
        return dumped
    thought = str(item.get("thought") or "")
    item["thought"] = ""
    avail = max(0, max_chars - len(json.dumps(item, ensure_ascii=False)) - len(suffix) - 8)
    item["thought"] = (thought[:avail] + suffix) if avail > 0 else ""
    dumped = json.dumps(item, ensure_ascii=False)
    if len(dumped) <= max_chars:
        return dumped
    minimal = {"generation": item.get("generation"), "name": str(item.get("name") or "")[:64]}
    return json.dumps(minimal, ensure_ascii=False)


def format_archive_for_prompt(archive: list[dict[str, Any]], max_chars: int) -> str:
    """Serialize archive entries into valid JSON array text bounded by max_chars."""
    cleaned = [clean_archive_entry(entry) for entry in archive]
    serialized = [json.dumps(item, ensure_ascii=False) for item in cleaned]
    full_text = "[\n" + ",\n".join(serialized) + "\n]"
    if len(full_text) <= max_chars:
        return full_text
    if len(cleaned) <= 1:
        if not cleaned:
            return "[]"
        inner = _shrink_archive_entry(cleaned[0], max(64, max_chars - 4))
        return f"[\n{inner}\n]"

    # Always keep the initial entry and pack the most recent entries within max_chars,
    # reserving space for the omission marker so the returned JSON remains valid.
    notice_budget = len(json.dumps({"omitted_earlier_generations": len(serialized)}, ensure_ascii=False)) + 2
    first_budget = max(64, max_chars - 6 - notice_budget)
    first_text = (
        serialized[0]
        if len(serialized[0]) <= first_budget
        else _shrink_archive_entry(cleaned[0], first_budget)
    )
    used = len(first_text) + 6 + notice_budget
    recent: list[tuple[int, str]] = []
    for idx in range(len(serialized) - 1, 0, -1):
        piece = serialized[idx]
        piece_len = len(piece) + 2
        if used + piece_len > max_chars:
            if not recent and max_chars - used >= 96:
                shrunk = _shrink_archive_entry(cleaned[idx], max_chars - used - 2)
                if used + len(shrunk) + 2 <= max_chars:
                    recent.append((idx, shrunk))
                    used += len(shrunk) + 2
            break
        recent.append((idx, piece))
        used += piece_len
    recent.reverse()

    omitted = len(serialized) - (1 + len(recent))
    parts = [first_text]
    if omitted > 0:
        parts.append(json.dumps({"omitted_earlier_generations": omitted}, ensure_ascii=False))
    parts.extend(piece for _, piece in recent)
    return "[\n" + ",\n".join(parts) + "\n]"


def select_best_archive_entry(archive: list[dict[str, Any]], direction: str) -> dict[str, Any]:
    """Return the highest-performing archive entry on Train (deterministic tie-break)."""
    if not archive:
        raise ValueError("ADAS archive cannot be empty")
    return sorted(
        archive,
        key=lambda item: (
            -normalized_score(float(item.get("score", 0.0)), direction),
            0 if item.get("generation") == "initial" else int(item.get("generation") or 0),
            str(item.get("snapshot_id") or ""),
        ),
    )[0]


def select_top_archive_candidates(
    archive: list[dict[str, Any]],
    root: str,
    direction: str,
    max_val_candidates: int,
) -> list[str]:
    """Select up to max_val_candidates unique snapshots by Train rank, always retaining root."""
    ranked = sorted(
        archive,
        key=lambda item: (
            -normalized_score(float(item.get("score", 0.0)), direction),
            0 if item.get("generation") == "initial" else int(item.get("generation") or 0),
            str(item.get("snapshot_id") or ""),
        ),
    )
    selected: list[str] = []
    for entry in ranked:
        sid = entry.get("snapshot_id")
        if isinstance(sid, str) and sid and sid not in selected:
            selected.append(sid)
        if len(selected) >= max_val_candidates:
            break
    if root not in selected:
        if len(selected) < max_val_candidates:
            selected.append(root)
        elif selected:
            selected[-1] = root
        else:
            selected = [root]
    return selected
