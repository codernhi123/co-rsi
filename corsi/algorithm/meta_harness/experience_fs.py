# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Experience filesystem builder and materializer for Meta-Harness.

Stores every evaluated candidate's public source code, aggregate and per-task
Train scores, cost/token metrics, and raw public Train execution traces.
Strictly excludes Validation per-task traces and any Test information.
"""

import json
import re
from pathlib import Path

from corsi.algorithm.meta_harness.pareto import build_frontier_document
from corsi.algorithm.meta_harness.prompt_templates import POST_EVAL_REPORT_TEMPLATE
from corsi.kernel.evaluation.evaluator import operator_feedback


def _safe_name(name):
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(name)).strip("._")
    return cleaned or "candidate"


def extract_candidate_evaluation(runtime, report, *, max_traces=16, max_trace_chars=4000):
    """Extract public Train score, cost/context metric, per-task scores, and raw traces."""
    metric = runtime.config["primary_metric"]
    direction = report["conditions"]["metrics"][metric]["direction"]
    score = float(report["metrics"][metric])
    feedback = operator_feedback(report)
    items = feedback.get("items", ())

    per_task = {}
    traces = []
    non_empty_count = 0
    total_tokens = 0
    token_samples = 0

    for item in items:
        task_id = str(item.get("task_id", "unknown"))
        task_score = float(item.get("scores", {}).get(metric, 0.0))
        per_task[task_id] = round(task_score, 6)

        calls_summary = []
        item_has_output = False
        item_tokens = 0
        for call in item.get("calls", ()):
            result = call.get("result") or {}
            output = result.get("output")
            usage = result.get("usage") or call.get("usage") or {}
            if isinstance(usage, dict):
                prompt_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
                comp_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
                tot_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))
                item_tokens += max(0, tot_tok)
            if isinstance(output, dict):
                answer = str(output.get("answer") or "").strip()
                if answer or output.get("result_artifacts"):
                    item_has_output = True
                raw_text = json.dumps(output, ensure_ascii=False)
            else:
                raw_text = str(output) if output is not None else ""
                if raw_text.strip():
                    item_has_output = True
            calls_summary.append(
                dict(
                    stage=str(call.get("stage", "")),
                    status=str(call.get("status", "")),
                    output_excerpt=raw_text[:max_trace_chars],
                )
            )
        if item_has_output:
            non_empty_count += 1
        if item_tokens > 0:
            total_tokens += item_tokens
            token_samples += 1

        public_fb = item.get("public_feedback")
        fb_text = (
            json.dumps(public_fb, ensure_ascii=False)
            if isinstance(public_fb, (dict, list))
            else str(public_fb or "")
        )
        traces.append(
            dict(
                task_id=task_id,
                status=str(item.get("status", "")),
                score=round(task_score, 6),
                tokens=item_tokens,
                public_feedback=fb_text[:max_trace_chars],
                calls=calls_summary,
            )
        )

    # Sort traces so failing / lowest-scoring tasks appear first, keeping up to max_traces
    reverse_sort = direction == "minimize"
    traces.sort(key=lambda row: (row["score"], row["task_id"]), reverse=reverse_sort)
    avg_cost = (total_tokens / token_samples) if token_samples > 0 else 0.0
    if avg_cost == 0.0:
        usage = report.get("usage") or {}
        if isinstance(usage, dict):
            tot = float(usage.get("total_tokens") or usage.get("prompt_tokens") or 0.0)
            avg_cost = tot / max(1, len(items)) if tot > 0 else 0.0

    return dict(
        score=score,
        direction=direction,
        avg_cost=round(avg_cost, 4),
        submitted=len(items),
        non_empty_count=non_empty_count,
        per_task=per_task,
        traces=traces[:max_traces],
    )


def snapshot_text_files(runtime, snapshot_id, *, max_file_bytes=65536):
    """Read visible UTF-8 source files from a snapshot."""
    view = runtime.view(snapshot_id)
    result = {}
    for path in sorted(view.files):
        raw = view.files[path]
        try:
            text = raw[:max_file_bytes].decode("utf-8")
        except UnicodeDecodeError:
            continue
        result[path] = text
    return result


def build_post_eval_report(iteration, *, best_before, best_after, outcomes, takeaway=""):
    """Format a concise <= 30-line post-eval report for an iteration."""
    lines = []
    valid_count = 0
    for row in outcomes:
        status = row.get("status", "unknown")
        if status == "evaluated":
            valid_count += 1
            lines.append(
                f"  - {row['name']}: score={row.get('score', 0.0):.4f}, "
                f"avg_cost={row.get('avg_cost', 0.0):.1f}, axis={row.get('axis', '?')} | "
                f"{str(row.get('hypothesis', ''))[:120]}"
            )
        else:
            lines.append(
                f"  - {row['name']}: {status} ({str(row.get('reason', ''))[:100]})"
            )
    candidate_lines = "\n".join(lines) if lines else "  - (no candidates)"
    return POST_EVAL_REPORT_TEMPLATE.format(
        iteration=iteration,
        best_before=f"{best_before:.4f}" if best_before is not None else "n/a",
        best_after=f"{best_after:.4f}" if best_after is not None else "n/a",
        candidate_count=len(outcomes),
        valid_count=valid_count,
        candidate_lines=candidate_lines,
        takeaway=takeaway or "Inspect per-task score shifts and traces to isolate causal mechanisms.",
    )


def build_experience_payload(
    runtime,
    archive,
    summary_rows,
    reports,
    *,
    direction="maximize",
    pareto_mode="accuracy_cost",
    info_mode="full",
):
    """Assemble serializable experience filesystem payload from committed run state."""
    frontier = build_frontier_document(archive, direction=direction, mode=pareto_mode)
    candidates = []
    for entry in archive:
        source_files = snapshot_text_files(runtime, entry["snapshot_id"])
        item = dict(
            name=entry["name"],
            snapshot_id=entry["snapshot_id"],
            parent_id=entry.get("parent_id"),
            iteration=entry.get("iteration", 0),
            score=entry["score"],
            avg_cost=entry.get("avg_cost", 0.0),
            hypothesis=entry.get("hypothesis", ""),
            axis=entry.get("axis", "baseline"),
            changes=entry.get("changes", ""),
            components=list(entry.get("components", ())),
            per_task=dict(entry.get("per_task", {})),
            source_files=source_files,
        )
        if info_mode == "full":
            item["traces"] = list(entry.get("traces", ()))
        elif info_mode == "scores_plus_summary":
            item["trace_summary"] = entry.get("trace_summary") or _summarize_traces(entry.get("traces", ()))
        candidates.append(item)

    return dict(
        info_mode=info_mode,
        direction=direction,
        pareto_mode=pareto_mode,
        frontier=frontier,
        evolution_summary=list(summary_rows),
        reports=dict(reports),
        candidates=candidates,
    )


def _summarize_traces(traces):
    """Compact summary used only when proposer_info_mode == 'scores_plus_summary'."""
    if not traces:
        return "No execution traces recorded."
    lines = []
    for row in traces[:8]:
        status = row.get("status", "")
        score = row.get("score", 0.0)
        fb = str(row.get("public_feedback", "")).strip().replace("\n", " ")[:160]
        lines.append(f"task={row.get('task_id')} score={score:.4f} status={status} feedback={fb}")
    return "\n".join(lines)


def materialize_experience_dir(base_dir, payload):
    """Write the experience payload as a read-only directory tree on disk.

    Used by MetaHarnessAgenticProposer so coding agents can freely browse
    prior candidate source code, scores, and execution traces via grep/cat/Read.
    """
    exp_dir = Path(base_dir) / "experience"
    exp_dir.mkdir(parents=True, exist_ok=True)

    summary_lines = [json.dumps(row, ensure_ascii=False) for row in payload.get("evolution_summary", ())]
    summary_path = exp_dir / "evolution_summary.jsonl"
    summary_path.write_text("\n".join(summary_lines) + ("\n" if summary_lines else ""), encoding="utf-8")

    frontier_path = exp_dir / "frontier.json"
    frontier_path.write_text(json.dumps(payload.get("frontier", {}), ensure_ascii=False, indent=2), encoding="utf-8")

    reports = payload.get("reports") or {}
    if reports:
        reports_dir = exp_dir / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        for key, text in sorted(reports.items()):
            report_path = reports_dir / f"{_safe_name(key)}.md"
            report_path.write_text(str(text), encoding="utf-8")

    candidates_dir = exp_dir / "candidates"
    candidates_dir.mkdir(parents=True, exist_ok=True)
    for cand in payload.get("candidates", ()):
        cdir = candidates_dir / _safe_name(cand["name"])
        cdir.mkdir(parents=True, exist_ok=True)
        meta = {
            k: v
            for k, v in cand.items()
            if k not in ("source_files", "traces")
        }
        (cdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        src_dir = cdir / "source"
        src_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in (cand.get("source_files") or {}).items():
            target = src_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")

        traces = cand.get("traces")
        if traces is not None:
            traces_dir = cdir / "traces"
            traces_dir.mkdir(parents=True, exist_ok=True)
            for idx, trace in enumerate(traces):
                tname = f"{idx:03d}_{_safe_name(trace.get('task_id', 'task'))}.json"
                (traces_dir / tname).write_text(
                    json.dumps(trace, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

    return exp_dir


def render_experience_for_prompt(payload, *, max_chars=30000):
    """Render experience filesystem into a bounded structured prompt bundle.

    Used by non-agentic MetaHarnessDiagnose when no filesystem-browsing
    coding agent is configured. Preserves frontier, summary, source diffs,
    and highest-signal failure traces within max_chars.
    """
    sections = []
    frontier = payload.get("frontier") or {}
    sections.append(
        "### frontier.json\n" + json.dumps(frontier, ensure_ascii=False, indent=2)
    )

    summary_rows = payload.get("evolution_summary") or []
    if summary_rows:
        summary_text = "\n".join(json.dumps(row, ensure_ascii=False) for row in summary_rows[-25:])
        sections.append(f"### evolution_summary.jsonl (last {min(len(summary_rows), 25)} rows)\n{summary_text}")

    reports = payload.get("reports") or {}
    if reports:
        latest_keys = sorted(reports.keys())[-3:]
        rep_text = "\n\n".join(str(reports[k]) for k in latest_keys)
        sections.append(f"### recent post-eval reports\n{rep_text}")

    info_mode = payload.get("info_mode", "full")
    candidates = payload.get("candidates") or []
    cand_blocks = []
    for cand in candidates[-8:]:
        header = (
            f"#### Candidate: {cand['name']} (iter={cand.get('iteration', 0)}, "
            f"score={cand['score']:.4f}, avg_cost={cand.get('avg_cost', 0.0):.1f}, "
            f"axis={cand.get('axis', '?')})\n"
            f"hypothesis: {cand.get('hypothesis', '')}\n"
            f"changes: {cand.get('changes', '')}\n"
        )
        src_preview = []
        for path, content in sorted((cand.get("source_files") or {}).items()):
            src_preview.append(f"--- source/{path} ---\n{content[:1800]}")
        block = header + "\n".join(src_preview)
        if info_mode == "full":
            traces = cand.get("traces") or []
            trace_lines = []
            for tr in traces[:6]:
                trace_lines.append(
                    f"[task={tr.get('task_id')} score={tr.get('score')} status={tr.get('status')}] "
                    f"feedback={tr.get('public_feedback', '')[:400]} "
                    f"calls={json.dumps(tr.get('calls', []), ensure_ascii=False)[:600]}"
                )
            if trace_lines:
                block += "\n--- traces (worst-first) ---\n" + "\n".join(trace_lines)
        elif info_mode == "scores_plus_summary":
            block += "\n--- trace_summary ---\n" + str(cand.get("trace_summary", ""))
        cand_blocks.append(block)

    if cand_blocks:
        sections.append("### candidates/\n" + "\n\n".join(cand_blocks))

    combined = "\n\n".join(sections)
    if len(combined) > max_chars:
        combined = combined[: max_chars - 32] + "\n... [truncated to max_evidence_chars]"
    return combined
