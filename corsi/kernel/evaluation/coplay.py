# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Benchmark-agnostic co-play attribution filtering, prerequisite DAG, and trajectory diagnostics.

Separates `hard_check_results` (quarantinable correctness proxies, auto-masked on `official_pass == 1`)
from `mechanism_check_results` (non-quarantinable generalization guards), and provides side-effect-free
`OnlineMetaCalibrator`, `filter_train_attribution`, and `diagnose_trajectory` for `Diagnose` operators.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

INFRA_ERROR_SIGNATURES = (
    "connection refused",
    "econnrefused",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "429 too many requests",
    "rate limit",
    "no space left on device",
    "docker daemon",
    "oci runtime create failed",
    "read-only file system",
)


def apply_prerequisite_dag(
    raw_results: Mapping[str, int | bool],
    dependencies: Mapping[str, Sequence[str]],
) -> dict[str, int]:
    """Prerequisite DAG lock over check outcomes (`ToolSandbox` / `PaperBench`)."""
    memo: dict[str, int] = {}
    visiting: set[str] = set()

    def _eval(node: str) -> int:
        cached = memo.get(node)
        if cached is not None:
            return cached
        if node in visiting:
            raise ValueError(f"Cycle detected in check prerequisite DAG at {node!r}")
        visiting.add(node)
        own = int(
            bool(raw_results.get(node, 0))
            and all(dep in raw_results and _eval(dep) == 1 for dep in dependencies.get(node, ()))
        )
        visiting.remove(node)
        memo[node] = own
        return own

    return {name: _eval(name) for name in raw_results}


@dataclass(frozen=True)
class SkillExtractionHint:
    """A self-healed tool error (`fail -> modified args -> success`) worth distilling into `SKILL.md`."""

    tool_name: str
    failed_step: int
    recovered_step: int
    error_excerpt: str
    recovery_summary: str


@dataclass(frozen=True)
class TrajectoryDiagnosis:
    """Process & error diagnosis for one rollout (`TrajectoryDoctor`)."""

    is_env_fault: bool
    env_fault_reason: str
    total_steps: int
    tool_error_steps: int
    recovered_errors: tuple[SkillExtractionHint, ...]
    thrashing_loops: int
    zero_progress_steps: int
    state_oscillations: int
    successful_tool_steps: int

    @property
    def waste_burden(self) -> int:
        """Non-productive step burden used ONLY as a tie-breaker when deliverable scores tie."""
        return self.thrashing_loops * 3 + self.state_oscillations * 2 + self.zero_progress_steps


def _is_event_error(ev: Mapping[str, Any]) -> bool:
    return bool(ev.get("is_error") or ev.get("error")) or ev.get("exit_code", 0) not in (0, None)


def _extract_request_pairs(ev: Mapping[str, Any], default_tool: str, default_args: str) -> list[tuple[str, str]]:
    calls = ev.get("tool_calls")
    pairs: list[tuple[str, str]] = []
    if isinstance(calls, Sequence) and not isinstance(calls, (str, bytes)):
        for call in calls:
            if not isinstance(call, Mapping):
                continue
            fn_val = call.get("function")
            fn_map = fn_val if isinstance(fn_val, Mapping) else {}
            name = str(call.get("name") or fn_map.get("name") or "").strip()
            raw_args = call.get("arguments") if "arguments" in call else fn_map.get("arguments")
            arg_str = (
                json.dumps(raw_args, sort_keys=True)
                if isinstance(raw_args, Mapping)
                else str(raw_args if raw_args is not None else "")
            )
            if name:
                pairs.append((name, arg_str))
    if not pairs and default_tool != "unknown":
        pairs.append((default_tool, default_args))
    return pairs


def _pop_matching_request(pending: list[tuple[str, str]], tool: str, args_sig: str) -> tuple[str, str]:
    if not pending:
        return tool, args_sig
    for pos, (req_tool, req_args) in enumerate(pending):
        if tool in ("unknown", req_tool):
            pending.pop(pos)
            resolved_tool = req_tool if tool == "unknown" else tool
            return resolved_tool, args_sig or req_args
    return tool, args_sig


def diagnose_trajectory(
    *,
    status: str,
    events: Sequence[Mapping[str, Any]] = (),
    wall_s: float = 0.0,
    error_message: str = "",
    thrash_threshold: int = 3,
) -> TrajectoryDiagnosis:
    """Classify rollout process quality without punishing legitimate self-check steps."""
    _ = wall_s
    status_low, err_low = (status or "").lower().strip(), (error_message or "").lower()
    total_steps = len(events)
    tool_error_steps = successful_tool_steps = zero_progress_steps = state_oscillations = thrashing_loops = 0
    recovered: list[SkillExtractionHint] = []
    consec_tool: str | None = None
    consec_err_sig: str | None = None
    consec_err_cnt = 0
    pending_failure_by_tool: dict[str, tuple[int, str, str]] = {}
    pending_requests: list[tuple[str, str]] = []
    has_tool_receipts = any(str(ev.get("role") or "").lower().strip() == "tool" for ev in events)
    prev_read_sig: str | None = None
    state_history: list[str] = []

    for idx, ev in enumerate(events):
        role = str(ev.get("role") or "").lower().strip()
        tool = str(ev.get("tool") or ev.get("kind") or "unknown")
        args_sig = str(ev.get("args_hash") or ev.get("args") or ev.get("path") or "")
        is_err = _is_event_error(ev)
        err_txt = str(ev.get("error") or ev.get("stderr") or "")[:200]
        st_hash = ev.get("state_hash")

        is_read = not is_err and role != "assistant"
        is_read_outcome = is_read and tool in ("read", "cat", "view", "screenshot")
        if isinstance(st_hash, str) and st_hash:
            if state_history and st_hash == state_history[-1]:
                zero_progress_steps += 1
            elif len(state_history) >= 2 and st_hash == state_history[-2]:
                state_oscillations += 1
            state_history.append(st_hash)
        elif ev.get("no_change") is True or tool in ("wait", "sleep", "noop"):
            zero_progress_steps += 1
        elif is_read_outcome and args_sig:
            cur_read_sig = f"{tool}:{args_sig}"
            zero_progress_steps += int(cur_read_sig == prev_read_sig)
            prev_read_sig = cur_read_sig
        elif role != "assistant":
            prev_read_sig = None

        if has_tool_receipts:
            if role == "user":
                continue
            if role == "assistant" and not is_err:
                pending_requests.extend(_extract_request_pairs(ev, tool, args_sig))
                continue
            if role == "tool":
                tool, args_sig = _pop_matching_request(pending_requests, tool, args_sig)

        if is_err:
            tool_error_steps += 1
            err_key = f"{args_sig}|{err_txt[:60]}"
            if tool == consec_tool and err_key == consec_err_sig:
                consec_err_cnt += 1
                thrashing_loops += int(consec_err_cnt == thrash_threshold)
            else:
                consec_tool, consec_err_sig, consec_err_cnt = tool, err_key, 1
            pending_failure_by_tool[tool] = (idx, args_sig, err_txt or f"exit_code={ev.get('exit_code')}")
        else:
            successful_tool_steps += 1
            consec_tool = consec_err_sig = None
            consec_err_cnt = 0
            prior = pending_failure_by_tool.pop(tool, None)
            if prior is not None:
                f_step, f_args, f_err = prior
                if idx - f_step <= 4 and args_sig != f_args:
                    recovered.append(
                        SkillExtractionHint(
                            tool_name=tool,
                            failed_step=f_step,
                            recovered_step=idx,
                            error_excerpt=f_err,
                            recovery_summary=f"{tool} failed at step {f_step} ({f_err}) -> self-healed at step {idx}",
                        )
                    )

    agent_stall = thrashing_loops > 0 or (total_steps >= 6 and zero_progress_steps >= total_steps // 2)
    infra_sig = next((sig for sig in INFRA_ERROR_SIGNATURES if sig in err_low or sig in status_low), "")
    if status_low in ("infra_error", "env_error", "adapter_error", "container_error"):
        is_env_fault, env_reason = True, f"status={status}"
    elif infra_sig and not agent_stall:
        is_env_fault, env_reason = True, f"matched_infra_signature:{infra_sig}"
    else:
        is_env_fault, env_reason = False, ""

    return TrajectoryDiagnosis(
        is_env_fault=is_env_fault,
        env_fault_reason=env_reason,
        total_steps=total_steps,
        tool_error_steps=tool_error_steps,
        recovered_errors=tuple(recovered),
        thrashing_loops=thrashing_loops,
        zero_progress_steps=zero_progress_steps,
        state_oscillations=state_oscillations,
        successful_tool_steps=successful_tool_steps,
    )


class OnlineMetaCalibrator:
    """Side-effect-free calibrator quarantining over-strict `hard_check_results` (`official_pass == 1`).

    `lessons_log_path` is strictly read-only during `observe()` so retry-safe Diagnose operators
    never mutate external files concurrently; formal run archives persist lessons via `ctx.record`,
    and offline callers may explicitly export deduplicated lessons via `export_lessons_jsonl()`.
    """

    def __init__(self, *, lessons_log_path: Any = None) -> None:
        self.quarantined_checks: dict[str, set[str]] = {}
        self.quarantine_reasons: dict[str, dict[str, str]] = {}
        self.coverage_gap_tasks: set[str] = set()
        self.lessons_log_path = lessons_log_path
        self.false_kill_lessons: list[dict[str, Any]] = []
        self._loaded_lessons: list[dict[str, Any]] = []
        self._seen_keys: set[tuple[str, str]] = set()
        if lessons_log_path is not None:
            log_path = Path(lessons_log_path)
            if log_path.is_file():
                for raw_line in log_path.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get("task_id") and rec.get("check_id"):
                        tid = str(rec.get("task_id"))
                        cid = str(rec.get("check_id"))
                        key = (tid, cid)
                        if key not in self._seen_keys:
                            self._seen_keys.add(key)
                            self._loaded_lessons.append(rec)

    def observe(
        self,
        task_id: str,
        *,
        official_pass: int | bool | None,
        hard_results: Mapping[str, int | bool],
        receipts: Mapping[str, str] | None = None,
        paradigm_ids: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Record false-kill checks in memory without writing external files."""
        if official_pass is None:
            return {"newly_quarantined": [], "coverage_gap": False}

        q_set = self.quarantined_checks.setdefault(task_id, set())
        q_reasons = self.quarantine_reasons.setdefault(task_id, {})
        receipt_map = receipts or {}

        if bool(official_pass):
            newly: list[str] = []
            for cname, passed in hard_results.items():
                if bool(passed) or cname in q_set:
                    continue
                q_set.add(cname)
                rec = receipt_map.get(cname, "")
                q_reasons[cname] = f"false_kill_on_official_pass:{rec[:120]}"
                newly.append(cname)
                lesson = {
                    "task_id": task_id,
                    "check_id": cname,
                    "receipt": rec[:240],
                    "paradigm_ids": list(paradigm_ids),
                }
                self.false_kill_lessons.append(lesson)
            return {"newly_quarantined": newly, "coverage_gap": False}

        active = [bool(val) for key, val in hard_results.items() if key not in q_set]
        has_gap = bool(active) and all(active)
        if has_gap:
            self.coverage_gap_tasks.add(task_id)
        return {"newly_quarantined": [], "coverage_gap": has_gap}

    def export_lessons_jsonl(self, target_path: str | Path | None = None) -> int:
        """Explicit offline helper writing deduplicated preloaded + observed lessons atomically."""
        dest_raw = self.lessons_log_path if target_path is None else target_path
        if dest_raw is None:
            raise ValueError("target_path or lessons_log_path is required to export lessons")
        dest = Path(dest_raw)
        dest.parent.mkdir(parents=True, exist_ok=True)
        merged: list[dict[str, Any]] = list(self._loaded_lessons)
        seen = set(self._seen_keys)
        for item in self.false_kill_lessons:
            key = (str(item.get("task_id") or ""), str(item.get("check_id") or ""))
            if key not in seen:
                seen.add(key)
                merged.append(item)
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        payload = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in merged)
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(dest)
        return len(merged)

    def filter_active_checks(self, task_id: str, hard_results: Mapping[str, int | bool]) -> dict[str, int]:
        q_set = self.quarantined_checks.get(task_id, set())
        return {key: int(bool(val)) for key, val in hard_results.items() if key not in q_set}


@dataclass(frozen=True)
class CoPlayCandidateEval:
    """Evaluation bundle for one rollout combining optional Official Grader + Self-Supervised signals."""

    task_id: str
    official_pass: int | None
    hard_check_results: Mapping[str, int | bool]
    hard_receipts: Mapping[str, str] = field(default_factory=dict)
    mechanism_check_results: Mapping[str, int | bool] = field(default_factory=dict)
    mechanism_receipts: Mapping[str, str] = field(default_factory=dict)
    check_dependencies: Mapping[str, Sequence[str]] = field(default_factory=dict)
    zero_collateral_passed: bool = True
    soft_rubric_score: float = 0.0
    trajectory: TrajectoryDiagnosis | None = None
    wall_s: float = 0.0


def _effective_hard_map(
    ev: CoPlayCandidateEval,
    calibrator: OnlineMetaCalibrator | None,
    extra_quarantined: set[str] | None = None,
) -> dict[str, int]:
    masked = extra_quarantined or set()
    base = (
        calibrator.filter_active_checks(ev.task_id, ev.hard_check_results)
        if calibrator is not None
        else {key: int(bool(val)) for key, val in ev.hard_check_results.items()}
    )
    filtered = {key: val for key, val in base.items() if key not in masked}
    if ev.check_dependencies:
        active_deps = {
            key: [dep for dep in deps if dep in filtered]
            for key, deps in ev.check_dependencies.items()
            if key in filtered
        }
        filtered = apply_prerequisite_dag(filtered, active_deps)
    return filtered if ev.zero_collateral_passed else dict.fromkeys(filtered, 0)


def filter_train_attribution(
    eval_item: CoPlayCandidateEval,
    *,
    quarantined_check_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Stateless Train-side attribution filter suppressing False-Kills whenever `official_pass == 1`."""
    masked = set(quarantined_check_ids)
    hints = eval_item.trajectory.recovered_errors if eval_item.trajectory else ()
    col_err = (
        {}
        if eval_item.zero_collateral_passed
        else {"zero_collateral_guard": "Modified or deleted protected workspace data"}
    )
    failed_mech = {
        cid: eval_item.mechanism_receipts.get(cid, "mechanism check failed")
        for cid, ok in eval_item.mechanism_check_results.items()
        if not bool(ok)
    }
    if eval_item.official_pass is not None and bool(eval_item.official_pass):
        return {
            "task_id": eval_item.task_id,
            "official_passed": True,
            "active_failed_receipts": col_err,
            "mechanism_improvement_hints": failed_mech,
            "false_kill_checks": [
                cid for cid, ok in eval_item.hard_check_results.items() if not bool(ok) and cid not in masked
            ],
            "skill_hints": hints,
        }

    eff_hard = _effective_hard_map(eval_item, calibrator=None, extra_quarantined=masked)
    active_failures = {
        cid: eval_item.hard_receipts.get(cid, "check failed") for cid, val in eff_hard.items() if val == 0
    } | col_err
    return {
        "task_id": eval_item.task_id,
        "official_passed": False,
        "active_failed_receipts": active_failures,
        "mechanism_improvement_hints": failed_mech,
        "false_kill_checks": [],
        "skill_hints": hints,
    }
