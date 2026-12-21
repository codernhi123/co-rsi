# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler EvoDAG state, task selection policies, matched-valid acceptance, and static verification."""

from __future__ import annotations

import difflib
import json
import math
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

_TEXT_VERIFICATION_SUFFIXES = frozenset({".py", ".json", ".md", ".toml", ".yaml", ".yml", ".txt"})
_ANTI_CHEAT_MIN_ID_LEN = 4


@dataclass(frozen=True)
class MatchedComparison:
    """Outcome of comparing parent vs child on the same training mini-batch."""

    before_score: float
    after_score: float
    compared_case_ids: tuple[str, ...]
    before_case_scores: dict[str, float]
    after_case_scores: dict[str, float]
    case_outcomes: dict[str, str]
    accepted: bool
    reason: str


@dataclass(frozen=True)
class StaticVerificationResult:
    """Result of AutoSaddler pre-evaluation static patch verification."""

    accepted: bool
    check: str
    summary: str
    changed_paths: tuple[str, ...]


def _epoch_order(case_ids: tuple[str, ...], *, seed: int, epoch: int) -> tuple[str, ...]:
    order = list(case_ids)
    random.Random(f"{seed}:{epoch}").shuffle(order)
    return tuple(order)


def select_minibatch(
    train_case_ids: Sequence[str],
    *,
    policy: str,
    batch_size: int,
    seed: int,
    iteration: int,
) -> tuple[tuple[str, ...], dict[str, Any]]:
    """Select one deterministic training mini-batch matching AutoSaddler V2 task-selection policies."""
    unique_ids = tuple(dict.fromkeys(train_case_ids))
    if not unique_ids:
        raise ValueError("Cannot select mini-batch from empty training cases")
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    if iteration < 0:
        raise ValueError("iteration must be nonnegative")

    target_size = min(batch_size, len(unique_ids))
    if policy == "fixed":
        start = (iteration * batch_size) % len(unique_ids)
        selected = tuple(unique_ids[(start + offset) % len(unique_ids)] for offset in range(target_size))
        return selected, {"policy": "fixed", "iteration": iteration, "start": start}

    if policy != "epoch_shuffled":
        raise ValueError(f"Unknown task_selection policy: {policy!r}")

    epoch = 0
    remaining = list(_epoch_order(unique_ids, seed=seed, epoch=epoch))
    selected_batch: tuple[str, ...] = ()
    selected_epoch = 0
    selected_segments: list[dict[str, Any]] = []
    for current_iter in range(iteration + 1):
        batch: list[str] = []
        batch_epoch = epoch
        segments: dict[int, list[str]] = {}
        while len(batch) < target_size:
            if not remaining:
                epoch += 1
                remaining = list(_epoch_order(unique_ids, seed=seed, epoch=epoch))
            idx = next(i for i, cid in enumerate(remaining) if cid not in batch)
            cid = remaining.pop(idx)
            batch.append(cid)
            segments.setdefault(epoch, []).append(cid)
        if current_iter == iteration:
            selected_batch = tuple(batch)
            selected_epoch = batch_epoch
            selected_segments = [
                {"epoch": seg_epoch, "case_ids": seg_ids}
                for seg_epoch, seg_ids in sorted(segments.items())
            ]
    return selected_batch, {
        "policy": "epoch_shuffled",
        "iteration": iteration,
        "seed": seed,
        "epoch": selected_epoch,
        "epoch_segments": selected_segments,
    }


def resolve_patch_phase(
    iteration: int,
    *,
    num_train: int,
    batch_size: int,
    capability_phase_iterations: int | None,
    capability_phase_epochs: int,
) -> tuple[str, int]:
    """Resolve current Phased Patch Scheduling stage ('capability' vs 'steering') and transition k."""
    if capability_phase_iterations is not None:
        transition_k = max(0, int(capability_phase_iterations))
    else:
        steps_per_epoch = max(1, math.ceil(max(1, num_train) / max(1, batch_size)))
        transition_k = max(0, int(capability_phase_epochs)) * steps_per_epoch
    phase = "capability" if (iteration + 1) <= transition_k else "steering"
    return phase, transition_k


def extract_metric_value(report: Mapping[str, Any], metric: str) -> float | None:
    """Extract scalar primary metric from a CO-RSI EvalReport."""
    metrics = report.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    raw = metrics.get(metric)
    if isinstance(raw, Mapping):
        for key in ("mean", "value", "score"):
            val = raw.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
                return float(val)
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
        return float(raw)
    return None


def _item_observations(report: Mapping[str, Any], metric: str) -> dict[tuple[str, int], tuple[bool, float | None]]:
    """Map (task_id, repetition) -> (is_valid, score) from a CO-RSI EvalReport."""
    obs: dict[tuple[str, int], tuple[bool, float | None]] = {}
    items = report.get("items") or ()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        task_id = str(item.get("task_id") or "")
        if not task_id:
            continue
        rep = int(item.get("repetition", 0))
        status = str(item.get("status") or "")
        is_failure_scored = bool(item.get("failure_scored"))
        scores = item.get("scores") or {}
        raw_val = scores.get(metric) if isinstance(scores, Mapping) else None
        is_valid = status == "graded" and not is_failure_scored and isinstance(raw_val, (int, float))
        val = float(raw_val) if is_valid and math.isfinite(float(raw_val)) else None
        if val is None:
            is_valid = False
        obs[(task_id, rep)] = (is_valid, val)
    return obs


def all_cases_passing(
    report: Mapping[str, Any],
    *,
    metric: str,
    direction: str,
    pass_threshold: float,
) -> bool:
    """Return True when every evaluated observation is valid and passes pass_threshold."""
    obs = _item_observations(report, metric)
    if not obs:
        return False
    for is_valid, score in obs.values():
        if not is_valid or score is None:
            return False
        if direction == "minimize":
            if score > pass_threshold:
                return False
        elif score < pass_threshold:
            return False
    return True


def _case_is_pass(score: float, *, direction: str, pass_threshold: float) -> bool:
    if direction == "minimize":
        return score <= pass_threshold
    return score >= pass_threshold


def compare_matched_valid(
    parent_report: Mapping[str, Any],
    child_report: Mapping[str, Any],
    *,
    metric: str,
    direction: str,
    pass_threshold: float,
) -> MatchedComparison:
    """Compare matched valid (task_id, repetition) pairs strictly, matching V2 MatchedValidStrictImprovement."""
    parent_obs = _item_observations(parent_report, metric)
    child_obs = _item_observations(child_report, metric)
    matched: list[tuple[tuple[str, int], float, float]] = []
    for key in sorted(parent_obs.keys() & child_obs.keys()):
        p_valid, p_score = parent_obs.get(key, (False, None))
        c_valid, c_score = child_obs.get(key, (False, None))
        both_valid = p_valid and c_valid
        both_scored = p_score is not None and c_score is not None
        if both_valid and both_scored:
            matched.append((key, p_score, c_score))

    if not matched:
        return MatchedComparison(
            before_score=0.0,
            after_score=0.0,
            compared_case_ids=(),
            before_case_scores={},
            after_case_scores={},
            case_outcomes={},
            accepted=False,
            reason="no matched valid observations",
        )

    before_mean = sum(p for _, p, _ in matched) / len(matched)
    after_mean = sum(c for _, _, c in matched) / len(matched)
    compared_ids = tuple(dict.fromkeys(key[0] for key, _, _ in matched))

    before_by_case: dict[str, list[float]] = {}
    after_by_case: dict[str, list[float]] = {}
    for (task_id, _rep), p_score, c_score in matched:
        before_by_case.setdefault(task_id, []).append(p_score)
        after_by_case.setdefault(task_id, []).append(c_score)

    before_case_scores = {cid: sum(vals) / len(vals) for cid, vals in sorted(before_by_case.items())}
    after_case_scores = {cid: sum(vals) / len(vals) for cid, vals in sorted(after_by_case.items())}
    case_outcomes: dict[str, str] = {}
    for cid in compared_ids:
        b_pass = _case_is_pass(before_case_scores.get(cid, 0.0), direction=direction, pass_threshold=pass_threshold)
        a_pass = _case_is_pass(after_case_scores.get(cid, 0.0), direction=direction, pass_threshold=pass_threshold)
        if not b_pass and a_pass:
            case_outcomes[cid] = "fixed"
        elif b_pass and not a_pass:
            case_outcomes[cid] = "regressed"
        elif b_pass and a_pass:
            case_outcomes[cid] = "still_passing"
        else:
            case_outcomes[cid] = "still_failing"

    if direction == "minimize":
        accepted = after_mean < before_mean
    else:
        accepted = after_mean > before_mean

    reason = (
        f"strict matched-valid improvement ({before_mean:.4f} -> {after_mean:.4f})"
        if accepted
        else f"no strict matched-valid improvement ({before_mean:.4f} -> {after_mean:.4f})"
    )
    return MatchedComparison(
        before_score=before_mean,
        after_score=after_mean,
        compared_case_ids=compared_ids,
        before_case_scores=before_case_scores,
        after_case_scores=after_case_scores,
        case_outcomes=case_outcomes,
        accepted=accepted,
        reason=reason,
    )


def _hook_config_error(value: Any) -> str | None:
    """Validate AutoSaddler PreToolUse hook.json schema."""
    if not isinstance(value, dict):
        return "hook configuration must be a JSON object"
    hooks = value.get("hooks")
    if not isinstance(hooks, dict):
        return "hooks must be an object"
    groups = hooks.get("PreToolUse")
    if not isinstance(groups, list):
        return "hooks.PreToolUse must be a list"
    for g_idx, group in enumerate(groups):
        if not isinstance(group, dict):
            return f"PreToolUse group {g_idx} must be an object"
        matcher = group.get("matcher")
        if not isinstance(matcher, str) or not matcher:
            return f"PreToolUse group {g_idx} matcher must be a nonempty string"
        try:
            re.compile(matcher)
        except re.error as exc:
            return f"PreToolUse group {g_idx} matcher is invalid regex: {exc}"
        handlers = group.get("hooks")
        if not isinstance(handlers, list) or not handlers:
            return f"PreToolUse group {g_idx} hooks must be a nonempty list"
        for h_idx, handler in enumerate(handlers):
            label = f"PreToolUse group {g_idx} handler {h_idx}"
            if not isinstance(handler, dict):
                return f"{label} must be an object"
            h_type = handler.get("type")
            if h_type not in {"prompt", "agent", "reminder"}:
                return f"{label} type must be prompt, agent, or reminder"
            text_key = "reminder" if h_type == "reminder" else "prompt"
            text_val = handler.get(text_key)
            if not isinstance(text_val, str) or not text_val.strip():
                return f"{label} {text_key} must be a nonempty string"
    return None


def _raw_bytes(entry: Any) -> bytes:
    if isinstance(entry, bytes):
        return entry
    content = getattr(entry, "content", None)
    if isinstance(content, bytes):
        return content
    return bytes(entry)


def compute_diff_summary(
    parent_files: Mapping[str, Any],
    child_files: Mapping[str, Any],
    *,
    max_diff_chars: int = 4000,
) -> tuple[tuple[str, ...], str, int, int]:
    """Return (changed_paths, unified_diff_text, added_lines, removed_lines)."""
    changed: list[str] = []
    chunks: list[str] = []
    added = 0
    removed = 0
    all_paths = sorted(set(parent_files) | set(child_files))
    for path in all_paths:
        old_entry = parent_files.get(path)
        new_entry = child_files.get(path)
        old_raw = _raw_bytes(old_entry) if old_entry is not None else None
        new_raw = _raw_bytes(new_entry) if new_entry is not None else None
        if old_raw == new_raw:
            continue
        changed.append(path)
        old_text = old_raw.decode("utf-8", errors="replace") if old_raw is not None else ""
        new_text = new_raw.decode("utf-8", errors="replace") if new_raw is not None else ""
        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
        )
        for line in diff_lines:
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
        if diff_lines:
            chunks.append("".join(diff_lines))
    combined = "\n".join(chunks).strip()
    if len(combined) > max_diff_chars:
        combined = combined[:max_diff_chars] + "\n...[diff truncated]"
    return tuple(changed), combined, added, removed


def verify_candidate_patch(
    parent_files: Mapping[str, Any],
    child_files: Mapping[str, Any],
    *,
    patch_phase: str,
    train_case_ids: Sequence[str],
    verify_python_syntax: bool = True,
    verify_json_and_hooks: bool = True,
    enforce_steering_scope: bool = False,
    steering_forbidden_extensions: Sequence[str] = (".py",),
    anti_cheating: bool = True,
) -> StaticVerificationResult:
    """Run AutoSaddler static checks on changed files before evaluation."""
    changed_paths, _, _, _ = compute_diff_summary(parent_files, child_files, max_diff_chars=256)
    if not changed_paths:
        return StaticVerificationResult(False, "empty_diff", "Mutation produced no file changes", ())

    forbidden_exts = {ext.lower() for ext in steering_forbidden_extensions}
    if enforce_steering_scope and patch_phase == "steering":
        violating = [p for p in changed_paths if PurePosixPath(p).suffix.lower() in forbidden_exts]
        if violating:
            return StaticVerificationResult(
                False,
                "steering_scope",
                f"Steering-phase mutation modified forbidden executable files: {violating}",
                changed_paths,
            )

    checkable_ids = tuple(cid for cid in train_case_ids if len(cid) >= _ANTI_CHEAT_MIN_ID_LEN)

    for rel_path in changed_paths:
        entry = child_files.get(rel_path)
        if entry is None:
            continue
        raw = _raw_bytes(entry)
        suffix = PurePosixPath(rel_path).suffix.lower()
        name = PurePosixPath(rel_path).name

        if verify_python_syntax and suffix == ".py":
            try:
                compile(raw, rel_path, "exec")
            except (SyntaxError, ValueError, TypeError) as exc:
                return StaticVerificationResult(False, "python_compile", f"{rel_path}: {exc}", changed_paths)

        if verify_json_and_hooks and suffix == ".json":
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return StaticVerificationResult(False, "json_syntax", f"{rel_path}: {exc}", changed_paths)
            if name == "hook.json":
                hook_err = _hook_config_error(parsed)
                if hook_err is not None:
                    return StaticVerificationResult(False, "hook_config", f"{rel_path}: {hook_err}", changed_paths)

        if anti_cheating and suffix in _TEXT_VERIFICATION_SUFFIXES and checkable_ids:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            parent_entry = parent_files.get(rel_path)
            parent_text = _raw_bytes(parent_entry).decode("utf-8", errors="ignore") if parent_entry is not None else ""
            for case_id in checkable_ids:
                if case_id in text and case_id not in parent_text:
                    return StaticVerificationResult(
                        False,
                        "anti_cheating",
                        f"Candidate introduced configured training case identifier {case_id!r} in {rel_path}",
                        changed_paths,
                    )

    return StaticVerificationResult(True, "all", "All AutoSaddler static checks passed", changed_paths)


def create_initial_state(
    *,
    seed_snapshot_id: str,
    seed_dev_score: float | None,
    seed_dev_eval_id: str | None,
) -> dict[str, Any]:
    """Initialize a fresh serializable EvoDAG state rooted at C0."""
    seed_node = {
        "candidate_id": "C0",
        "snapshot_id": seed_snapshot_id,
        "attempt_id": None,
        "parent_ids": [],
        "created_iteration": 0,
        "kind": "seed",
        "status": "accepted",
        "changed_units": [],
        "diff_text": "",
        "added_lines": 0,
        "removed_lines": 0,
        "patch_phase": None,
        "intent": "Initial base harness seed",
        "diagnosis": "",
        "expected_effect": "",
        "patch_category": "",
        "patch_subtype": "",
        "train_before_score": None,
        "train_after_score": None,
        "dev_score": seed_dev_score,
        "dev_eval_id": seed_dev_eval_id,
    }
    eval_ids = [seed_dev_eval_id] if seed_dev_eval_id else []
    return {
        "seed_snapshot_id": seed_snapshot_id,
        "candidates": {"C0": seed_node},
        "accepted_candidate_ids": ["C0"],
        "iterations": [],
        "lessons": [],
        "pending_reflections": [],
        "eval_ids": eval_ids,
        "attempted_rollouts": 0,
        "next_candidate_index": 1,
        "completed_iterations": 0,
        "last_resulting_cid": "C0",
    }


def allocate_candidate_id(state: dict[str, Any]) -> str:
    idx = int(state.get("next_candidate_index", 1))
    state["next_candidate_index"] = idx + 1
    return f"C{idx}"


def component_source_options(state: Mapping[str, Any]) -> dict[str, list[str]]:
    """Map changed unit path -> ordered list of accepted candidate IDs that modified that unit."""
    options: dict[str, list[str]] = {}
    candidates = state.get("candidates") or {}
    for cid in state.get("accepted_candidate_ids") or ():
        node = candidates.get(cid)
        if not isinstance(node, Mapping):
            continue
        for unit in node.get("changed_units") or ():
            bucket = options.setdefault(str(unit), [])
            if cid not in bucket:
                bucket.append(cid)
    return options


def select_best_candidate(state: Mapping[str, Any], *, direction: str = "maximize") -> dict[str, Any]:
    """Select the highest-ranked accepted candidate by mean dev score (ties favor later accepted)."""
    candidates = state.get("candidates") or {}
    accepted_ids = list(state.get("accepted_candidate_ids") or ())
    evaluated: list[tuple[int, dict[str, Any]]] = []
    for idx, cid in enumerate(accepted_ids):
        node = candidates.get(cid)
        if not isinstance(node, Mapping):
            continue
        dev_score = node.get("dev_score")
        dev_eval_id = node.get("dev_eval_id")
        if isinstance(dev_score, (int, float)) and not isinstance(dev_score, bool) and dev_eval_id:
            evaluated.append((idx, dict(node)))
    if not evaluated:
        last_cid = str(state.get("last_resulting_cid") or "")
        last_node = candidates.get(last_cid)
        if last_cid in accepted_ids and isinstance(last_node, Mapping):
            return dict(last_node)
        for cid in reversed(accepted_ids):
            node = candidates.get(cid)
            if isinstance(node, Mapping):
                return dict(node)
        seed = candidates.get("C0")
        if isinstance(seed, Mapping):
            return dict(seed)
        raise ValueError("EvoDAG contains no selectable candidate")

    def _rank_key(item: tuple[int, dict[str, Any]]) -> tuple[float, int]:
        idx, node = item
        score = float(node.get("dev_score", 0.0))
        return (-score if direction == "minimize" else score, idx)

    _, winner = max(evaluated, key=_rank_key)
    return winner


def build_history_summary(
    state: Mapping[str, Any],
    current_case_ids: Sequence[str],
    *,
    max_chars: int = 12000,
    max_diff_chars: int = 2000,
) -> str:
    """Render a compact canonical EvoDAG history view (aggregate dev scores only, zero dev/test traces)."""
    candidates = state.get("candidates") or {}
    accepted_set = set(state.get("accepted_candidate_ids") or ())
    current_set = set(current_case_ids)
    lines: list[str] = []

    lines.append("### Accepted & Explored Candidates (EvoDAG)")
    rows: list[tuple[float, str, Mapping[str, Any]]] = []
    for cid, node in candidates.items():
        if not isinstance(node, Mapping):
            continue
        dev = node.get("dev_score")
        sort_val = float(dev) if isinstance(dev, (int, float)) and not isinstance(dev, bool) else float("-inf")
        rows.append((sort_val, str(cid), node))
    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, cid, node in rows:
        dev = node.get("dev_score")
        dev_str = f"{float(dev):.4f}" if isinstance(dev, (int, float)) and not isinstance(dev, bool) else "pending"
        parents = ",".join(node.get("parent_ids") or ()) or "none"
        units = ",".join(node.get("changed_units") or ()) or "none"
        status = "accepted" if cid in accepted_set else str(node.get("status") or "declined")
        phase = node.get("patch_phase") or node.get("kind") or "-"
        intent = str(node.get("intent") or "").strip()[:160]
        lines.append(
            f"- {cid} [{status}] parents=[{parents}] phase={phase} dev={dev_str} "
            f"changed=[{units}] intent={intent}"
        )

    lines.append("\n### DAG Lineage & Edge Diffs")
    for cid in sorted(candidates):
        node = candidates.get(cid)
        if not isinstance(node, Mapping) or not node.get("parent_ids"):
            continue
        parents = ",".join(node.get("parent_ids") or ())
        diff_text = str(node.get("diff_text") or "").strip()
        if len(diff_text) > max_diff_chars:
            diff_text = diff_text[:max_diff_chars] + "\n...[diff truncated]"
        lines.append(
            f"- Edge {parents} -> {cid} (+{node.get('added_lines', 0)}/-{node.get('removed_lines', 0)}, "
            f"status={node.get('status')}, category={node.get('patch_category') or '-'}, "
            f"subtype={node.get('patch_subtype') or '-'})"
        )
        if diff_text:
            lines.append(f"```diff\n{diff_text}\n```")

    iterations = state.get("iterations") or ()
    if iterations:
        lines.append("\n### Prior Iterations Summary")
        for rec in iterations:
            if not isinstance(rec, Mapping):
                continue
            it = rec.get("iteration")
            outcome = rec.get("outcome")
            phase = rec.get("patch_phase")
            b_sc = rec.get("train_before_score")
            a_sc = rec.get("train_after_score")
            dev_sc = rec.get("dev_score")
            b_str = f"{float(b_sc):.4f}" if isinstance(b_sc, (int, float)) else "-"
            a_str = f"{float(a_sc):.4f}" if isinstance(a_sc, (int, float)) else "-"
            d_str = f"{float(dev_sc):.4f}" if isinstance(dev_sc, (int, float)) else "-"
            outcomes_map = rec.get("case_outcomes") or {}
            relevant = [cid for cid in (rec.get("train_case_ids") or ()) if cid in current_set]
            rel_tag = f" relevant_cases={relevant}" if relevant else ""
            ver_fail = rec.get("verification_failure")
            fail_tag = f" verification_failure={ver_fail}" if ver_fail else ""
            lines.append(
                f"- Iter {it} ({phase}): parent={rec.get('working_parent_cid')} child={rec.get('child_cid')} "
                f"train={b_str}->{a_str} dev={d_str} outcome={outcome} case_outcomes={outcomes_map}{rel_tag}{fail_tag}"
            )

    lessons = state.get("lessons") or ()
    if lessons:
        lines.append("\n### Accumulated Reflection Lessons")
        for record in lessons:
            if not isinstance(record, Mapping):
                continue
            src_cid = record.get("candidate_id")
            src_iter = record.get("owning_iteration")
            for lesson in record.get("lessons") or ():
                if not isinstance(lesson, Mapping):
                    continue
                scope = lesson.get("scope", "global")
                attr = lesson.get("attribution", "")
                stmt = lesson.get("statement", "")
                ev = lesson.get("evidence_case_ids") or ()
                attr_tag = f" [{attr}]" if attr else ""
                lines.append(f"- [Iter {src_iter} / {src_cid}] ({scope}{attr_tag}, cases={list(ev)}): {stmt}")

    rendered = "\n".join(lines)
    if len(rendered) > max_chars:
        rendered = rendered[:max_chars] + "\n...[history truncated to max_chars]"
    return rendered
