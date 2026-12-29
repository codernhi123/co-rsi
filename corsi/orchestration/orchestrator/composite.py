"""Composite multi-stage orchestrator for cross-layer (Artifact / Harness / Model) co-evolution.

Supports two execution forms:
1. Lightweight alternating schedule (`phase_schedule: ["harness", "model"]`) for single-operator-set
   phase tagging (backward-compatible).
2. Hierarchical Stage Sub-Loops (`stages` + `mode: "sequence" | "dag"`) with stage-isolated
   `ScopeGuard` narrowing (Invariant I-1), snapshot handoff (Invariant I-2), and namespaced
   durable recovery (Invariant I-3) via `ScopedRuntime`.
"""

from __future__ import annotations

import ast
import copy
import json
import re
from collections.abc import Mapping
from types import MappingProxyType

from corsi.contracts.models import (
    AttemptStatus,
    AttemptSummary,
    DiagnoseInput,
    FilterInput,
    GateInput,
    RolloutInput,
    SelectInput,
    Stage,
)
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import ExecutionFailed, encode
from corsi.kernel.recipe import _patterns, validate_operator_binding
from corsi.orchestration.assembly import (
    load,
    validate_orchestrator_ref_mapping,
)
from corsi.orchestration.context import OrchestrationContext
from corsi.orchestration.runtime import ScopedRuntime
from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.scope_guard import (
    ScopeConfigurationError,
    narrow_scope_spec,
    validate_subscope_containment,
)
from corsi.substrate.storage.snapshot_store import ScopeViolation

_STAGE_ALIASES = {"mutate": "optimize", "guardrail": "filter"}

_TOOL_ERROR_MARKERS = (
    "command not found",
    "No such file or directory",
    '"exit_code": 1',
    '"exit_code": 2',
    '"exit_code": 127',
)
_STAGE_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_ALLOWED_STAGE_OPS = frozenset(stage.value for stage in Stage)
ALLOWED_TRANSITION_METRICS = frozenset(
    {
        "completed",
        "always",
        "stall_rounds",
        "stage_attempts",
        "stage_promoted_count",
        "model_promoted",
        "harness_promoted",
        "artifact_promoted",
        "filter_reject_count",
        "filter_reject_rate",
        "gate_reject_count",
        "gate_reject_rate",
        "jev_ece",
        "timr_rate",
        "mean_tokens_ratio",
        "disagreement_over_gating",
        "calibration_drift",
        "tool_error_or_miss",
        "format_near_miss",
        "outer_round",
    }
)


def _validate_when_node(node: ast.AST, path: str) -> None:
    if isinstance(node, ast.Expression):
        _validate_when_node(node.body, path)
        return
    if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
        for child in node.values:
            _validate_when_node(child, path)
        return
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.UAdd, ast.USub)):
        _validate_when_node(node.operand, path)
        return
    if isinstance(node, ast.Compare):
        allowed_cmp = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
        if any(not isinstance(op, allowed_cmp) for op in node.ops):
            raise ConfigurationError(path, "Unsupported comparison operator in transition rule")
        _validate_when_node(node.left, path)
        for comp in node.comparators:
            _validate_when_node(comp, path)
        return
    if isinstance(node, ast.Name):
        if node.id in ("true", "false"):
            return
        if node.id not in ALLOWED_TRANSITION_METRICS:
            raise ConfigurationError(
                path, f"Unknown transition metric {node.id!r}; allowed: {sorted(ALLOWED_TRANSITION_METRICS)}"
            )
        return
    if isinstance(node, ast.Constant) and isinstance(node.value, (bool, int, float, str)):
        return
    raise ConfigurationError(path, f"Unsupported syntax in transition condition: {type(node).__name__}")


def validate_when_expr(expr: str, path: str = "when") -> str:
    raw = text(expr, path).strip()
    if not raw:
        raise ConfigurationError(path, "Transition condition must be non-empty")
    # Normalize lowercase YAML-like boolean literals for ergonomics.
    normalized = re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", raw))
    try:
        tree = ast.parse(normalized, mode="eval")
    except SyntaxError as exc:
        raise ConfigurationError(path, f"Invalid transition condition syntax: {exc.msg}") from None
    _validate_when_node(tree, path)
    return raw


def eval_when_expr(expr: str, metrics: Mapping[str, object]) -> bool:
    normalized = re.sub(r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", expr.strip()))
    tree = ast.parse(normalized, mode="eval")

    def _eval(node: ast.AST):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id == "true":
                return True
            if node.id == "false":
                return False
            return metrics[node.id]
        if isinstance(node, ast.UnaryOp):
            val = _eval(node.operand)
            if isinstance(node.op, ast.Not):
                return not bool(val)
            if isinstance(node.op, ast.USub):
                return -val
            if isinstance(node.op, ast.UAdd):
                return +val
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                return all(bool(_eval(v)) for v in node.values)
            if isinstance(node.op, ast.Or):
                return any(bool(_eval(v)) for v in node.values)
        if isinstance(node, ast.Compare):
            left = _eval(node.left)
            for op, comp_node in zip(node.ops, node.comparators, strict=True):
                right = _eval(comp_node)
                ok = (
                    left == right
                    if isinstance(op, ast.Eq)
                    else left != right
                    if isinstance(op, ast.NotEq)
                    else left < right
                    if isinstance(op, ast.Lt)
                    else left <= right
                    if isinstance(op, ast.LtE)
                    else left > right
                    if isinstance(op, ast.Gt)
                    else left >= right
                )
                if not ok:
                    return False
                left = right
            return True
        raise ValueError(f"Unsupported AST node: {type(node).__name__}")

    return bool(_eval(tree))


def _extract_stage_diagnostics(
    scoped: ScopedRuntime,
    baseline_report: dict,
    *,
    filter_reject_rate: float = 0.0,
) -> dict[str, float]:
    jev_ece = 0.0
    timr_rate = 0.0
    mean_tokens_ratio = 1.0
    disagreement_over_gating = 0.0
    calibration_drift = 0.0
    tool_error_or_miss = 0.0
    format_near_miss = 0.0

    report = scoped.last_rollout_report
    if isinstance(report, Mapping):
        rmetrics = report.get("metrics") or {}
        if isinstance(rmetrics, Mapping):
            if isinstance(rmetrics.get("ece"), (int, float)):
                jev_ece = float(rmetrics["ece"])
            elif isinstance(rmetrics.get("jev_ece"), (int, float)):
                jev_ece = float(rmetrics["jev_ece"])
            if isinstance(rmetrics.get("timr_rate"), (int, float)):
                timr_rate = float(rmetrics["timr_rate"])
            elif isinstance(rmetrics.get("interface_valid"), (int, float)):
                timr_rate = max(0.0, 1.0 - float(rmetrics["interface_valid"]))
            base_tokens = (baseline_report.get("metrics") or {}).get("tokens")
            cur_tokens = rmetrics.get("tokens")
            if isinstance(base_tokens, (int, float)) and base_tokens > 0 and isinstance(cur_tokens, (int, float)):
                mean_tokens_ratio = float(cur_tokens) / float(base_tokens)

        items = list(report.get("items") or ())
        if items:
            disagree_cnt = 0
            tool_err_cnt = 0
            near_miss_cnt = 0
            prob_samples: list[tuple[float, float]] = []
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                scores = item.get("scores") or {}
                em = float(
                    scores.get(
                        "exact_match",
                        scores.get("correct", scores.get("hard_accuracy", 0.0)),
                    )
                    or 0.0
                )
                f1 = float(scores.get("f1", em) or 0.0)
                failed = item.get("status") != "graded" or em < 0.5
                has_jev_override = False
                has_tool_call = False
                has_tool_error = False
                answer_text = ""

                for call in item.get("calls") or ():
                    if not isinstance(call, Mapping) or call.get("stage") != "execute":
                        continue
                    out = (call.get("result") or {}).get("output")
                    if not isinstance(out, Mapping):
                        continue
                    answer_text = str(out.get("answer") or "")
                    for step in out.get("trace") or ():
                        if not isinstance(step, Mapping):
                            continue
                        rec = step.get("record") if step.get("type") == "runtime_event" else step
                        if not isinstance(rec, Mapping):
                            continue
                        kind = rec.get("kind") or rec.get("event")
                        if kind == "jev_gate_decision":
                            pred = int(rec.get("predicted_index", 0) or 0)
                            if pred == 1:
                                has_jev_override = True
                            probs = rec.get("probs")
                            if isinstance(probs, (list, tuple)) and probs:
                                try:
                                    prob_samples.append((float(probs[0]), 1.0 if em >= 0.5 else 0.0))
                                except (TypeError, ValueError):
                                    pass
                        elif kind == "tool_call" or step.get("type") == "tool_call":
                            has_tool_call = True
                            res_s = str(rec.get("result") or step.get("result") or "")
                            if '"skipped_by_jev": true' not in res_s and any(
                                marker in res_s for marker in _TOOL_ERROR_MARKERS
                            ):
                                has_tool_error = True

                if failed:
                    if has_jev_override:
                        disagree_cnt += 1
                    if has_tool_error or not has_tool_call:
                        tool_err_cnt += 1
                    if f1 >= 0.40 or (answer_text.strip() and "<answer>" not in answer_text):
                        near_miss_cnt += 1

            n_items = float(len(items))
            disagreement_over_gating = disagree_cnt / n_items
            tool_error_or_miss = tool_err_cnt / n_items
            format_near_miss = near_miss_cnt / n_items
            if jev_ece == 0.0 and prob_samples:
                mean_p0 = sum(p for p, _ in prob_samples) / len(prob_samples)
                mean_y = sum(y for _, y in prob_samples) / len(prob_samples)
                jev_ece = abs(mean_p0 - mean_y)

    diag = scoped.last_diagnosis
    summary_text = getattr(diag, "summary", None)
    if isinstance(summary_text, str) and summary_text.strip().startswith("{"):
        try:
            parsed = json.loads(summary_text)
            if isinstance(parsed, Mapping):
                if isinstance(parsed.get("jev_ece"), (int, float)):
                    jev_ece = float(parsed["jev_ece"])
                elif isinstance(parsed.get("ece"), (int, float)):
                    jev_ece = float(parsed["ece"])
                if isinstance(parsed.get("timr_rate"), (int, float)):
                    timr_rate = float(parsed["timr_rate"])
        except ValueError:
            pass

    plan_text = getattr(diag, "plan", None)
    if isinstance(plan_text, str) and plan_text.strip().startswith("{"):
        try:
            plan_obj = json.loads(plan_text)
            if isinstance(plan_obj, Mapping):
                d_cnt = plan_obj.get("disagreement_count")
                n_report = len((report or {}).get("items") or ()) if isinstance(report, Mapping) else 0
                if isinstance(d_cnt, (int, float)) and n_report > 0:
                    disagreement_over_gating = max(disagreement_over_gating, min(1.0, float(d_cnt) / float(n_report)))
        except ValueError:
            pass

    calibration_drift = min(1.0, max(0.0, jev_ece + 0.5 * float(filter_reject_rate)))
    return dict(
        jev_ece=round(jev_ece, 6),
        timr_rate=round(timr_rate, 6),
        mean_tokens_ratio=round(mean_tokens_ratio, 6),
        disagreement_over_gating=round(disagreement_over_gating, 6),
        calibration_drift=round(calibration_drift, 6),
        tool_error_or_miss=round(tool_error_or_miss, 6),
        format_near_miss=round(format_near_miss, 6),
    )


class AdaptiveStageRouter:
    """Objective bottleneck-driven router with hysteresis, cooldown, and starvation guards."""

    def __init__(
        self,
        *,
        cooldown_steps: int = 1,
        hysteresis_margin: float = 0.08,
        min_model_visits: int = 1,
    ) -> None:
        self.cooldown_steps = int(cooldown_steps)
        self.hysteresis_margin = float(hysteresis_margin)
        self.min_model_visits = int(min_model_visits)

    @staticmethod
    def compute_phase_demands(metrics: Mapping[str, object]) -> tuple[float, float]:
        disagree = float(metrics.get("disagreement_over_gating", 0.0) or 0.0)
        calib = float(metrics.get("calibration_drift", 0.0) or 0.0)
        tok_ratio = float(metrics.get("mean_tokens_ratio", 1.0) or 1.0)
        tool_err = float(metrics.get("tool_error_or_miss", 0.0) or 0.0)
        fmt_miss = float(metrics.get("format_near_miss", 0.0) or 0.0)
        timr = float(metrics.get("timr_rate", 0.0) or 0.0)

        model_demand = 0.50 * disagree + 0.35 * calib + 0.15 * max(0.0, min(1.0, tok_ratio - 1.0))
        harness_demand = 0.45 * tool_err + 0.35 * fmt_miss + 0.20 * min(1.0, timr * 5.0)
        return round(model_demand, 6), round(harness_demand, 6)

    def select_next_stage(
        self,
        *,
        current_stage_id: str,
        stages: list[dict],
        step_metrics: Mapping[str, object],
        history_steps: list[dict],
        model_promoted_total: int,
        step_index: int,
    ) -> tuple[str, dict]:
        if len(stages) <= 1:
            return current_stage_id, dict(reason="single_stage", model_demand=0.0, harness_demand=0.0)

        stage_by_id = {s["id"]: s for s in stages}
        cur_phase = str((stage_by_id.get(current_stage_id) or {})["phase"])
        model_stages = [s for s in stages if s["phase"] == "model"]
        harness_stages = [s for s in stages if s["phase"] == "harness"]

        model_demand, harness_demand = self.compute_phase_demands(step_metrics)
        promoted_now = int(step_metrics.get("stage_promoted_count", 0) or 0) > 0
        tok_ratio = float(step_metrics.get("mean_tokens_ratio", 1.0) or 1.0)

        # Compute steps spent in current stage since last switch, plus recent stall counts.
        last_switch_step = 0
        for idx in range(len(history_steps) - 1, 0, -1):
            if history_steps[idx]["stage_id"] != history_steps[idx - 1]["stage_id"]:
                last_switch_step = idx
                break
        steps_in_stage = step_index - last_switch_step + 1

        stalls_by_stage: dict[str, int] = {s["id"]: 0 for s in stages}
        visits_by_phase: dict[str, int] = {"harness": 0, "model": 0}
        for rec in history_steps:
            sid = rec["stage_id"]
            ph = str(rec.get("phase") or (stage_by_id.get(sid) or {})["phase"])
            visits_by_phase[ph] = visits_by_phase.get(ph, 0) + 1
            if int((rec.get("metrics") or {}).get("stage_promoted_count", 0) or 0) == 0:
                stalls_by_stage[sid] = stalls_by_stage.get(sid, 0) + 1
            else:
                stalls_by_stage[sid] = 0

        def _pick_stage(candidates: list[dict]) -> str:
            if not candidates:
                return current_stage_id
            others = [s for s in candidates if s["id"] != current_stage_id] or candidates
            return min(others, key=lambda s: stalls_by_stage.get(s["id"], 0))["id"]

        target_stage = current_stage_id
        reason = "stay_default"

        if cur_phase == "harness":
            if promoted_now:
                model_visit_deficit = model_stages and visits_by_phase.get("model", 0) < self.min_model_visits
                if (
                    model_visit_deficit
                    and model_demand > harness_demand + self.hysteresis_margin
                    and steps_in_stage >= self.cooldown_steps
                ):
                    target_stage = _pick_stage(model_stages)
                    reason = "switch_to_model_bottleneck_dominant"
                elif (
                    model_stages
                    and steps_in_stage >= max(2, self.cooldown_steps + 1)
                    and model_demand + self.hysteresis_margin >= harness_demand
                ):
                    target_stage = _pick_stage(model_stages)
                    reason = "switch_to_model_after_harness_streak"
                else:
                    target_stage = current_stage_id
                    reason = "ride_harness_promotion_streak"
            else:
                switch_to_model = False
                if model_stages:
                    switch_to_model = (
                        model_demand >= harness_demand - self.hysteresis_margin
                        or visits_by_phase.get("model", 0) < self.min_model_visits
                        or stalls_by_stage.get(current_stage_id, 0) >= 1
                    )
                if switch_to_model:
                    target_stage = _pick_stage(model_stages)
                    reason = "switch_to_model_on_harness_stall"
                else:
                    target_stage = _pick_stage(harness_stages)
                    reason = "retry_harness_dominant_bottleneck"
        else:
            # cur_phase == "model"
            if promoted_now:
                pruning_due = False
                if harness_stages:
                    pruning_due = harness_demand + 0.05 >= model_demand or tok_ratio > 0.85 or model_promoted_total > 0
                if pruning_due:
                    target_stage = _pick_stage(harness_stages)
                    reason = "m_to_h_pruning_handoff"
                else:
                    target_stage = current_stage_id
                    reason = "ride_model_promotion_streak"
            else:
                if harness_stages:
                    target_stage = _pick_stage(harness_stages)
                    reason = "switch_to_harness_on_model_stall"
                else:
                    target_stage = _pick_stage(model_stages)
                    reason = "retry_model_single_phase"

        # Cooldown hysteresis anti-ping-pong guard when current stage just promoted (never blocks M->H pruning).
        promoted_switch = target_stage != current_stage_id and promoted_now and reason != "m_to_h_pruning_handoff"
        if (
            promoted_switch
            and steps_in_stage < self.cooldown_steps
            and abs(model_demand - harness_demand) <= 2.0 * self.hysteresis_margin
        ):
            target_stage = current_stage_id
            reason = f"cooldown_hold({steps_in_stage}<{self.cooldown_steps})"

        return target_stage, dict(
            selected_stage_id=target_stage,
            reason=reason,
            model_demand=model_demand,
            harness_demand=harness_demand,
            disagreement_over_gating=float(step_metrics.get("disagreement_over_gating", 0.0) or 0.0),
            calibration_drift=float(step_metrics.get("calibration_drift", 0.0) or 0.0),
            tool_error_or_miss=float(step_metrics.get("tool_error_or_miss", 0.0) or 0.0),
            format_near_miss=float(step_metrics.get("format_near_miss", 0.0) or 0.0),
            steps_in_stage=steps_in_stage,
        )


class CompositeOrchestrator:
    """Executes either multi-stage sub-loops (`sequence` / `dag`) or simple phase alternation."""

    def run(self, ctx):
        baseline = ctx.runtime.evaluate("baseline", ctx.root, "val")
        if not baseline["complete"]:
            return ctx.runtime.finish(ctx.runtime.stop_reason() or "baseline_failed", [])
        if ctx.config.get("stages"):
            return self._run_stages(ctx, baseline)
        return self._run_legacy_schedule(ctx)

    def _run_legacy_schedule(self, ctx):
        runtime = ctx.runtime
        schedule = list(ctx.config.get("phase_schedule") or ["harness", "model"])
        versions = [ctx.root]
        history = []

        for index in range(runtime.max_attempts):
            attempt = f"attempt-{index}"
            phase = schedule[index % len(schedule)]
            event = runtime.terminal(attempt)
            if event is None:
                if not runtime.started(attempt):
                    stop = runtime.stop_reason()
                    if stop:
                        return runtime.finish(stop, versions)
                runtime.start(attempt)
                try:
                    self._attempt(runtime, attempt, phase, versions, history)
                except BudgetExhausted as exc:
                    return runtime.finish(str(exc), versions)
                except (
                    ExecutionFailed,
                    InvalidOperatorOutput,
                    InvalidEvaluationResult,
                    ScopeViolation,
                    TimeoutError,
                ) as exc:
                    runtime.fail(attempt, str(exc))
                event = runtime.terminal(attempt)
            runtime.record_experience(event)
            if event["status"] == "promoted":
                versions.append(event["candidate"]["snapshot_id"])
            history.append(
                AttemptSummary(
                    attempt,
                    event.get("parent", {}).get("snapshot_id"),
                    event.get("candidate", {}).get("snapshot_id"),
                    AttemptStatus(event["status"]),
                    event["status"],
                    Stage(event["stage"]) if "stage" in event else None,
                )
            )
        return runtime.finish(runtime.stop_reason() or "attempt_limit", versions)

    def _run_stages(self, ctx, baseline_report: dict):
        runtime = ctx.runtime
        mode = ctx.config["mode"]
        outer_rounds = ctx.config["outer_rounds"]
        stages = list(ctx.config["stages"])
        stage_by_id = {s["id"]: s for s in stages}
        stage_order = {s["id"]: idx for idx, s in enumerate(stages)}
        transitions = list(ctx.config.get("transitions") or ())

        versions = [ctx.root]
        current_root = ctx.root
        global_attempt = 0
        step_index = 0
        model_promoted_total = 0
        harness_promoted_total = 0
        artifact_promoted_total = 0
        last_model_metrics: dict[str, object] = {}
        last_artifact_metrics: dict[str, object] = {}
        last_harness_metrics: dict[str, object] = {}

        def _build_handoff(phase: str) -> dict | None:
            if model_promoted_total == 0 and harness_promoted_total == 0 and artifact_promoted_total == 0:
                return None
            return dict(
                model_promoted_total=model_promoted_total,
                harness_promoted_total=harness_promoted_total,
                artifact_promoted_total=artifact_promoted_total,
                m_to_h_pruning_active=bool(phase == "harness" and model_promoted_total > 0),
                a_to_h_guidance_active=bool(phase == "harness" and artifact_promoted_total > 0),
                h_to_a_guidance_active=bool(phase == "artifact" and harness_promoted_total > 0),
                last_model_metrics=dict(last_model_metrics),
                last_artifact_metrics=dict(last_artifact_metrics),
                last_harness_metrics=dict(last_harness_metrics),
            )

        def _update_handoff(step_done: dict) -> None:
            nonlocal model_promoted_total, harness_promoted_total, artifact_promoted_total
            nonlocal last_model_metrics, last_artifact_metrics, last_harness_metrics
            m = step_done.get("metrics") or {}
            promoted_in_step = int(m.get("stage_promoted_count", 0) or 0)
            phase = step_done.get("phase")
            if phase == "model" and promoted_in_step > 0:
                model_promoted_total += promoted_in_step
                last_model_metrics = dict(
                    mean_tokens_ratio=m.get("mean_tokens_ratio", 1.0),
                    jev_ece=m.get("jev_ece", 0.0),
                    timr_rate=m.get("timr_rate", 0.0),
                )
            elif phase == "artifact" and promoted_in_step > 0:
                artifact_promoted_total += promoted_in_step
                last_artifact_metrics = dict(
                    stage_attempts=int(m.get("stage_attempts", 0) or 0),
                    stage_promoted_count=promoted_in_step,
                    stall_rounds=int(m.get("stall_rounds", 0) or 0),
                    filter_reject_rate=float(m.get("filter_reject_rate", 0.0) or 0.0),
                    gate_reject_rate=float(m.get("gate_reject_rate", 0.0) or 0.0),
                    handoff_root=step_done.get("handoff_root"),
                )
            elif phase == "harness" and promoted_in_step > 0:
                harness_promoted_total += promoted_in_step
                last_harness_metrics = dict(
                    stage_attempts=int(m.get("stage_attempts", 0) or 0),
                    stage_promoted_count=promoted_in_step,
                    handoff_root=step_done.get("handoff_root"),
                )

        if mode == "sequence":
            for cycle_idx in range(outer_rounds):
                for stage_cfg in stages:
                    if global_attempt >= runtime.max_attempts or runtime.stop_reason():
                        return runtime.finish(runtime.stop_reason() or "attempt_limit", versions)
                    step_done = self._execute_stage_step(
                        runtime=runtime,
                        step_index=step_index,
                        cycle_idx=cycle_idx,
                        stage_cfg=stage_cfg,
                        stage_root=current_root,
                        base_attempt=global_attempt,
                        initial_run_root=ctx.root,
                        baseline_report=baseline_report,
                        transitions=(),
                        stage_order=stage_order,
                        stages=stages,
                        coevolution_handoff=_build_handoff(stage_cfg["phase"]),
                    )
                    _update_handoff(step_done)
                    for vid in step_done["stage_versions"]:
                        if vid not in versions:
                            versions.append(vid)
                    current_root = step_done["handoff_root"]
                    global_attempt = step_done["next_base_attempt"]
                    step_index += 1
                    if step_done.get("global_stop"):
                        return runtime.finish(step_done["global_stop"], versions)
            return runtime.finish(runtime.stop_reason() or "attempt_limit", versions)

        # mode == "dag" or mode == "agent_router": conditional / adaptive stage routing with bounded hops.
        cycle_idx = 0
        current_stage_id = stages[0]["id"]
        max_hops = max(outer_rounds * len(stages) * 4, runtime.max_attempts + 1)
        router_cfg = ctx.config.get("router") or {}
        adaptive_router = (
            AdaptiveStageRouter(
                cooldown_steps=int(router_cfg.get("cooldown_steps", 1)),
                hysteresis_margin=float(router_cfg.get("hysteresis_margin", 0.08)),
                min_model_visits=int(router_cfg.get("min_model_visits", 1)),
            )
            if mode == "agent_router"
            else None
        )
        history_steps: list[dict] = []

        while cycle_idx < outer_rounds and step_index < max_hops:
            if global_attempt >= runtime.max_attempts or runtime.stop_reason():
                return runtime.finish(runtime.stop_reason() or "attempt_limit", versions)

            saved_plan = runtime.load_record(f"composite:step:{step_index}:plan")
            if saved_plan is not None:
                cycle_idx = saved_plan["cycle"]
                current_stage_id = saved_plan["stage_id"]
                current_root = saved_plan["stage_root"]
                global_attempt = saved_plan["base_attempt"]

            stage_cfg = stage_by_id.get(current_stage_id)
            if stage_cfg is None:
                raise KeyError(current_stage_id)
            step_done = self._execute_stage_step(
                runtime=runtime,
                step_index=step_index,
                cycle_idx=cycle_idx,
                stage_cfg=stage_cfg,
                stage_root=current_root,
                base_attempt=global_attempt,
                initial_run_root=ctx.root,
                baseline_report=baseline_report,
                transitions=transitions,
                stage_order=stage_order,
                stages=stages,
                coevolution_handoff=_build_handoff(stage_cfg["phase"]),
                adaptive_router=adaptive_router,
                history_steps=history_steps,
                model_promoted_total=model_promoted_total,
            )
            _update_handoff(step_done)
            history_steps.append(step_done)
            for vid in step_done["stage_versions"]:
                if vid not in versions:
                    versions.append(vid)
            current_root = step_done["handoff_root"]
            global_attempt = step_done["next_base_attempt"]
            step_index += 1

            if step_done.get("global_stop"):
                return runtime.finish(step_done["global_stop"], versions)
            next_stage_id = step_done["next_stage_id"]
            if next_stage_id == "__end__":
                break
            if mode == "agent_router":
                if len(stages) == 1 or (
                    next_stage_id != current_stage_id
                    and stage_order.get(next_stage_id, 0) <= stage_order.get(current_stage_id, 0)
                ):
                    cycle_idx += 1
            elif stage_order.get(next_stage_id, 0) <= stage_order.get(current_stage_id, 0):
                cycle_idx += 1
            current_stage_id = next_stage_id

        return runtime.finish(runtime.stop_reason() or "attempt_limit", versions)

    @staticmethod
    def _execute_stage_step(
        *,
        runtime,
        step_index: int,
        cycle_idx: int,
        stage_cfg: dict,
        stage_root: str,
        base_attempt: int,
        initial_run_root: str,
        baseline_report: dict,
        transitions: list[dict] | tuple[dict, ...],
        stage_order: dict[str, int],
        stages: list[dict],
        coevolution_handoff: dict | None = None,
        adaptive_router: AdaptiveStageRouter | None = None,
        history_steps: list[dict] | None = None,
        model_promoted_total: int = 0,
    ) -> dict:
        plan_key = f"composite:step:{step_index}:plan"
        done_key = f"composite:step:{step_index}:done"

        saved_done = runtime.load_record(done_key)
        if saved_done is not None:
            for q_att in saved_done.get("qualified_attempts", ()):
                ev = runtime.terminal(q_att)
                if ev is not None:
                    runtime.record_experience(ev)
            return saved_done

        plan = runtime.load_record(plan_key)
        if plan is None:
            plan = runtime.record(
                plan_key,
                dict(
                    step_index=step_index,
                    cycle=cycle_idx,
                    stage_id=stage_cfg["id"],
                    phase=stage_cfg["phase"],
                    stage_root=stage_root,
                    base_attempt=base_attempt,
                ),
            )

        stage_id = stage_cfg["id"]
        role_map = {op_stage: f"stage.{stage_id}.{op_stage}" for op_stage in stage_cfg.get("operators", {})}
        stage_scope_spec = None
        if stage_cfg.get("scope") is not None:
            parent_paths = tuple(runtime.snapshot(stage_root).files.keys())
            stage_scope_spec = narrow_scope_spec(
                runtime.scope_spec,
                stage_cfg["scope"],
                snapshot_paths=parent_paths,
            )

        remaining = max(0, runtime.max_attempts - base_attempt)
        scoped = ScopedRuntime(
            runtime,
            stage_id=stage_id,
            cycle_index=cycle_idx,
            phase=stage_cfg["phase"],
            base_attempt=base_attempt,
            stage_max_attempts=stage_cfg["loop"]["max_attempts"],
            global_remaining_attempts=remaining,
            early_stop_stall=stage_cfg["loop"]["early_stop_stall"],
            role_map=role_map,
            scope_spec=stage_scope_spec,
            initial_run_root=initial_run_root,
            coevolution_handoff=coevolution_handoff,
            step_index=step_index,
        )

        sub_entry = load(stage_cfg["sub_orchestrator"])
        sub_orch = sub_entry.orchestrator_cls()
        sub_ctx = OrchestrationContext(
            MappingProxyType(copy.deepcopy(stage_cfg["sub_config"])),
            scoped.operators,
            scoped,
            stage_root,
        )
        sub_result = sub_orch.run(sub_ctx)
        global_stop = runtime.stop_reason()
        stage_versions = list(sub_result.get("versions") or [stage_root])
        if stage_cfg.get("handoff_policy") == "latest_promoted" and len(stage_versions) > 1:
            handoff_root = stage_versions[-1]
        else:
            handoff_root = sub_result.get("selected_version") or stage_root

        attempts_run = max(1, scoped.executed_attempts)
        filter_reject_rate = scoped.filter_reject_count / attempts_run
        diag_metrics = _extract_stage_diagnostics(scoped, baseline_report, filter_reject_rate=filter_reject_rate)
        eval_metrics = dict(
            completed=global_stop is None,
            always=True,
            stall_rounds=scoped.stall_rounds,
            stage_attempts=scoped.executed_attempts,
            stage_promoted_count=scoped.promoted_count,
            model_promoted=bool(scoped.promoted_count > 0 and stage_cfg["phase"] == "model"),
            harness_promoted=bool(scoped.promoted_count > 0 and stage_cfg["phase"] == "harness"),
            artifact_promoted=bool(scoped.promoted_count > 0 and stage_cfg["phase"] == "artifact"),
            filter_reject_count=scoped.filter_reject_count,
            filter_reject_rate=filter_reject_rate,
            gate_reject_count=scoped.gate_reject_count,
            gate_reject_rate=scoped.gate_reject_count / attempts_run,
            outer_round=cycle_idx,
            **diag_metrics,
        )

        router_decision: dict | None = None
        if adaptive_router is not None:
            prior = list(history_steps or ())
            preview = dict(
                step_index=step_index,
                cycle=cycle_idx,
                stage_id=stage_id,
                phase=stage_cfg["phase"],
                metrics=eval_metrics,
            )
            next_stage_id, router_decision = adaptive_router.select_next_stage(
                current_stage_id=stage_id,
                stages=stages,
                step_metrics=eval_metrics,
                history_steps=prior + [preview],
                model_promoted_total=model_promoted_total
                + (scoped.promoted_count if stage_cfg["phase"] == "model" else 0),
                step_index=step_index,
            )
        else:
            next_stage_id = None
            for edge in transitions:
                if edge["from"] == stage_id and eval_when_expr(edge["when"], eval_metrics):
                    next_stage_id = edge["to"]
                    break
            if next_stage_id is None:
                cur_pos = stage_order[stage_id]
                next_stage_id = stages[(cur_pos + 1) % len(stages)]["id"]

        done_record = dict(
            step_index=step_index,
            cycle=cycle_idx,
            stage_id=stage_id,
            phase=stage_cfg["phase"],
            stage_root=stage_root,
            handoff_root=handoff_root,
            stage_versions=stage_versions,
            next_base_attempt=base_attempt + scoped.executed_attempts,
            qualified_attempts=list(scoped.qualified_attempts),
            metrics=eval_metrics,
            router_decision=router_decision,
            next_stage_id=next_stage_id,
            global_stop=global_stop,
        )
        return runtime.record(done_key, done_record)

    @staticmethod
    def _attempt(runtime, attempt: str, phase: str, versions: list[str], history: list) -> None:
        base_ctx = runtime.context(attempt)
        ctx = base_ctx
        phase_extra = {"composite_phase": phase}
        choice = runtime.compute(
            f"{attempt}:select",
            runtime.operator_spec("select"),
            request=SelectInput(
                versions=tuple(runtime.versions(versions)),
                history=tuple(history),
            ),
            slot="select",
            role="select",
            config_override=phase_extra,
        )
        parent = choice.parent_id
        rollout_in = runtime.rollout_input(attempt, parent, ctx)
        plan = runtime.compute(
            f"{attempt}:rollout",
            runtime.operator_spec("rollout"),
            request=RolloutInput(
                parent_id=parent,
                tasks=rollout_in["tasks"],
                cached_results=rollout_in["cached"],
            ),
            slot="rollout",
            role="rollout",
            config_override=phase_extra,
        )
        report = runtime.rollout(f"{attempt}:train", parent, plan=plan, attempt=attempt).report
        parent_view = runtime.view(parent)
        diagnosis = runtime.compute(
            f"{attempt}:diagnose",
            runtime.operator_spec("diagnose"),
            request=DiagnoseInput(parent=parent_view, rollout=report),
            slot="diagnose",
            role="diagnose",
            config_override=phase_extra,
        )
        cand_snap, receipt = runtime.edit(
            f"{attempt}:optimize",
            parent,
            runtime.operator_spec("optimize"),
            request=diagnosis,
            origin_parent_id=parent,
            slot="optimize",
            config_override=phase_extra,
        )
        candidate = cand_snap.snapshot_id if cand_snap.snapshot_id != parent else None
        tool_artifacts = tuple(getattr(receipt, "tool_artifacts", ()) or ())
        if candidate is None and not tool_artifacts:
            runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
            return
        if candidate is not None:
            diff = runtime.state.diff(candidate, against=parent)
            mutation = {"snapshot_id": candidate, "diff": encode(diff.files)}
            runtime.record_candidate(attempt, parent, mutation, report)
            cand_view = runtime.view(candidate)
            filter_diff = diff
        else:
            cand_view = parent_view
            filter_diff = ()
        check = runtime.compute(
            f"{attempt}:filter",
            runtime.operator_spec("filter"),
            request=FilterInput(
                parent=parent_view,
                candidate=cand_view,
                diff=filter_diff,
                rollout=report,
                tool_artifacts=tuple(tool_artifacts or ()),
            ),
            target_snapshot_id=candidate,
            slot="filter",
            role="filter",
            config_override=phase_extra,
        )
        if not check.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
            return
        child_report, parent_report = runtime.gate_reports(attempt, parent, candidate)
        decision = runtime.compute(
            f"{attempt}:gate",
            runtime.operator_spec("gate"),
            request=GateInput(
                candidate_val=child_report,
                parent_val=parent_report,
            ),
            target_snapshot_id=candidate,
            slot="gate",
            role="gate",
            config_override=phase_extra,
        )
        runtime.conclude_gate(
            attempt,
            parent,
            candidate,
            decision,
            (parent_report, child_report),
            accept=decision.accepted,
        )


Orchestrator = CompositeOrchestrator


def _normalize_stage_scope(raw_scope, path_prefix: str) -> dict:
    if not isinstance(raw_scope, Mapping):
        raise ConfigurationError(path_prefix, "Expected a scope mapping")
    sc = fields(dict(raw_scope), dict(readonly=[], no_access=[]), ("editable",))
    editable = _patterns(sc["editable"], f"{path_prefix}.editable")
    if not editable:
        raise ConfigurationError(f"{path_prefix}.editable", "Stage editable Scope must be non-empty")
    readonly = _patterns(sc["readonly"], f"{path_prefix}.readonly")
    no_access = _patterns(sc["no_access"], f"{path_prefix}.no_access")
    return dict(editable=editable, readonly=readonly, no_access=no_access)


def _normalize_stage(raw_stage, idx: int, seen_ids: set[str], *, base_dir=None) -> dict:
    prefix = f"stages[{idx}]"
    if not isinstance(raw_stage, Mapping):
        raise ConfigurationError(prefix, "Expected a stage mapping")
    st = fields(
        dict(raw_stage),
        dict(
            phase=None,
            sub_orchestrator="default",
            sub_config={},
            loop={},
            scope=None,
            operators={},
            handoff_policy=None,
        ),
        ("id",),
    )
    stage_id = text(st["id"], f"{prefix}.id")
    if not _STAGE_ID_RE.fullmatch(stage_id):
        raise ConfigurationError(f"{prefix}.id", "Stage id must match ^[A-Za-z0-9_]{1,64}$")
    if stage_id in seen_ids:
        raise ConfigurationError(f"{prefix}.id", f"Duplicate stage id: {stage_id!r}")
    seen_ids.add(stage_id)

    phase = st["phase"]
    if phase is None:
        lower_id = stage_id.lower()
        if "model" in lower_id:
            phase = "model"
        elif "artifact" in lower_id:
            phase = "artifact"
        else:
            phase = "harness"
    else:
        phase = text(phase, f"{prefix}.phase")

    raw_sub = st["sub_orchestrator"]
    if isinstance(raw_sub, Mapping):
        sub_orch = validate_orchestrator_ref_mapping(raw_sub, path=f"{prefix}.sub_orchestrator")
    else:
        sub_orch = text(raw_sub, f"{prefix}.sub_orchestrator")
    if sub_orch in ("composite", "evaluation"):
        raise ConfigurationError(
            f"{prefix}.sub_orchestrator",
            f"Orchestrator {sub_orch!r} cannot be used as a composite sub_orchestrator",
        )
    sub_entry = load(sub_orch, base_dir=base_dir)
    if not isinstance(st["sub_config"], Mapping):
        raise ConfigurationError(f"{prefix}.sub_config", "Expected a mapping")
    try:
        sub_cfg = sub_entry.normalize_config(dict(st["sub_config"]), base_dir=base_dir)
    except ConfigurationError as exc:
        sub_path = f"{prefix}.sub_config" + (f".{exc.path}" if exc.path else "")
        raise ConfigurationError(sub_path, exc.reason) from None

    if not isinstance(st["loop"], Mapping):
        raise ConfigurationError(f"{prefix}.loop", "Expected a mapping")
    loop_cfg = fields(dict(st["loop"]), dict(max_attempts=1, early_stop_stall=None))
    integer(loop_cfg["max_attempts"], f"{prefix}.loop.max_attempts", 1)
    if loop_cfg["early_stop_stall"] is not None:
        integer(loop_cfg["early_stop_stall"], f"{prefix}.loop.early_stop_stall", 1)

    scope_cfg = None if st["scope"] is None else _normalize_stage_scope(st["scope"], f"{prefix}.scope")

    if not isinstance(st["operators"], Mapping):
        raise ConfigurationError(f"{prefix}.operators", "Expected a mapping")
    raw_ops = {}
    for op_stage, op_val in st["operators"].items():
        canonical_stage = _STAGE_ALIASES.get(op_stage, op_stage)
        if canonical_stage in raw_ops:
            raise ConfigurationError(
                f"{prefix}.operators.{canonical_stage}",
                f"Conflicting stage aliases: {op_stage}, {canonical_stage}",
            )
        raw_ops[canonical_stage] = op_val
    norm_ops = {}
    for op_stage, op_val in raw_ops.items():
        if op_stage not in _ALLOWED_STAGE_OPS:
            raise ConfigurationError(
                f"{prefix}.operators.{op_stage}",
                f"Expected stage operator in {sorted(_ALLOWED_STAGE_OPS)}",
            )
        try:
            norm_ops[op_stage] = validate_operator_binding(op_val, stage=op_stage)
        except ConfigurationError as exc:
            op_path = f"{prefix}.operators.{op_stage}" + (f".{exc.path}" if exc.path else "")
            raise ConfigurationError(op_path, exc.reason) from None

    handoff_policy = st["handoff_policy"]
    if handoff_policy is not None:
        handoff_policy = text(handoff_policy, f"{prefix}.handoff_policy")
        if handoff_policy not in ("best_val", "latest_promoted"):
            raise ConfigurationError(
                f"{prefix}.handoff_policy",
                "Expected 'best_val' or 'latest_promoted'",
            )

    normalized_stage = dict(
        id=stage_id,
        phase=phase,
        sub_orchestrator=sub_orch,
        sub_config=sub_cfg,
        loop=loop_cfg,
        scope=scope_cfg,
        operators=norm_ops,
    )
    if handoff_policy == "latest_promoted":
        normalized_stage["handoff_policy"] = handoff_policy
    return normalized_stage


def normalize_config(config, *, base_dir=None):
    if not isinstance(config, Mapping):
        raise ConfigurationError("", "Expected a mapping")
    if "stages" not in config or config["stages"] is None:
        cfg = fields(
            dict(config),
            dict(
                phase_schedule=["harness", "model"],
                harness_steps=1,
                model_steps=1,
            ),
        )
        integer(cfg["harness_steps"], "harness_steps", 1)
        integer(cfg["model_steps"], "model_steps", 1)
        sched = cfg["phase_schedule"]
        if not isinstance(sched, list) or not sched or any(p not in ("harness", "model", "artifact") for p in sched):
            raise ConfigurationError(
                "phase_schedule", "Expected nonempty list containing 'harness', 'model', and/or 'artifact'"
            )
        return cfg

    cfg = fields(
        dict(config),
        dict(
            mode="sequence",
            outer_rounds=1,
            transitions=[],
            router={},
        ),
        ("stages",),
    )
    mode = text(cfg["mode"], "mode")
    if mode not in ("sequence", "dag", "agent_router"):
        raise ConfigurationError("mode", "Expected 'sequence', 'dag', or 'agent_router'")
    integer(cfg["outer_rounds"], "outer_rounds", 1)

    if not isinstance(cfg["router"], Mapping):
        raise ConfigurationError("router", "Expected a mapping")
    raw_router = fields(
        dict(cfg["router"]),
        dict(cooldown_steps=1, hysteresis_margin=0.08, min_model_visits=1),
    )
    integer(raw_router["cooldown_steps"], "router.cooldown_steps", 0)
    number(raw_router["hysteresis_margin"], "router.hysteresis_margin", inclusive=True)
    if float(raw_router["hysteresis_margin"]) < 0.0:
        raise ConfigurationError("router.hysteresis_margin", "Must be non-negative")
    integer(raw_router["min_model_visits"], "router.min_model_visits", 0)

    raw_stages = cfg["stages"]
    if not isinstance(raw_stages, list) or not raw_stages:
        raise ConfigurationError("stages", "Expected a non-empty list of stages")
    seen_ids: set[str] = set()
    stages = [_normalize_stage(item, i, seen_ids, base_dir=base_dir) for i, item in enumerate(raw_stages)]
    if mode == "agent_router":
        unsupported = [stage["id"] for stage in stages if stage["phase"] not in ("harness", "model")]
        if unsupported:
            raise ConfigurationError(
                "stages",
                f"mode='agent_router' only supports 'harness' and 'model' phases; unsupported stages: {unsupported}",
            )

    raw_transitions = cfg["transitions"]
    if not isinstance(raw_transitions, list):
        raise ConfigurationError("transitions", "Expected a list of transition rules")
    if mode in ("sequence", "agent_router") and raw_transitions:
        raise ConfigurationError("transitions", "transitions are only supported when mode is 'dag'")
    transitions = []
    for idx, edge in enumerate(raw_transitions):
        ep = f"transitions[{idx}]"
        if not isinstance(edge, Mapping):
            raise ConfigurationError(ep, "Expected a mapping with 'from', 'to', 'when'")
        norm_edge = fields(dict(edge), dict(when="completed"), ("from", "to"))
        src = text(norm_edge["from"], f"{ep}.from")
        dst = text(norm_edge["to"], f"{ep}.to")
        if src not in seen_ids:
            raise ConfigurationError(f"{ep}.from", f"Unknown source stage {src!r}")
        if dst != "__end__" and dst not in seen_ids:
            raise ConfigurationError(f"{ep}.to", f"Unknown target stage {dst!r}")
        when_expr = validate_when_expr(norm_edge["when"], f"{ep}.when")
        transitions.append(dict(**{"from": src, "to": dst, "when": when_expr}))

    return dict(
        mode=mode,
        outer_rounds=cfg["outer_rounds"],
        stages=stages,
        transitions=transitions,
        router=dict(
            cooldown_steps=int(raw_router["cooldown_steps"]),
            hysteresis_margin=float(raw_router["hysteresis_margin"]),
            min_model_visits=int(raw_router["min_model_visits"]),
        ),
    )


def validate_scope(config: dict, root_scope: Mapping) -> None:
    """Validate Invariant I-1 (`stage.scope.editable <= root.scope.editable`) at recipe load time."""
    if not config.get("stages"):
        return
    norm_root = dict(root_scope)
    if not isinstance(norm_root.get("editable"), list):
        return
    try:
        root_dict = dict(
            editable=_patterns(norm_root.get("editable", []), "scope.editable"),
            readonly=_patterns(norm_root.get("readonly", []), "scope.readonly")
            if isinstance(norm_root.get("readonly", []), list)
            else [],
            no_access=_patterns(norm_root.get("no_access", []), "scope.no_access")
            if isinstance(norm_root.get("no_access", []), list)
            else [],
        )
    except ConfigurationError:
        # Root scope syntax error will be reported by normalize_components on `scope.*`.
        return

    for idx, stage in enumerate(config["stages"]):
        if stage.get("scope") is None:
            continue
        try:
            validate_subscope_containment(
                stage["scope"],
                root_dict,
                stage_id=stage["id"],
            )
        except ScopeConfigurationError as exc:
            raise ConfigurationError(
                f"orchestrator.config.stages[{idx}].scope.editable",
                str(exc),
            ) from None


def extract_stage_operators(config: dict) -> tuple[dict[str, dict], dict[str, str]]:
    extra_ops: dict[str, dict] = {}
    extra_kinds: dict[str, str] = {}
    for idx, stage in enumerate(config.get("stages") or ()):
        stage_id = stage["id"]
        stage_ops = stage.get("operators") or {}
        for op_stage, spec in stage_ops.items():
            role_key = f"stage.{stage_id}.{op_stage}"
            extra_ops[role_key] = copy.deepcopy(spec)
            extra_kinds[role_key] = op_stage
        sub_orch = stage.get("sub_orchestrator")
        if isinstance(sub_orch, Mapping) and "module" in sub_orch:
            sub_entry = load(sub_orch)
            for op_stage, binding in (getattr(sub_entry, "fixed_operators", None) or {}).items():
                if op_stage in stage_ops:
                    raise ConfigurationError(
                        f"orchestrator.config.stages[{idx}].operators.{op_stage}",
                        f"Operator slot {op_stage!r} is fixed by external sub_orchestrator",
                    )
                role_key = f"stage.{stage_id}.{op_stage}"
                extra_ops[role_key] = copy.deepcopy(binding)
                extra_kinds[role_key] = op_stage
    return extra_ops, extra_kinds


def sync_resolved_stage_operators(config: dict, resolved_operators: Mapping[str, dict]) -> dict:
    if not config.get("stages"):
        return config
    updated = copy.deepcopy(config)
    for stage in updated["stages"]:
        stage_id = stage["id"]
        for op_stage in list(stage.get("operators") or ()):
            role_key = f"stage.{stage_id}.{op_stage}"
            if role_key in resolved_operators:
                stage["operators"][op_stage] = copy.deepcopy(resolved_operators[role_key])
    return updated


def prepare(config, *, operators=None, implementation=None, **requirements):
    norm = normalize_config(config)
    if not norm.get("stages"):
        return norm, {}, True
    identity = dict(
        mode=norm["mode"],
        outer_rounds=norm["outer_rounds"],
        stages=[
            dict(
                id=s["id"],
                phase=s["phase"],
                sub_orchestrator=s["sub_orchestrator"],
                loop=s["loop"],
                scope=s["scope"],
            )
            for s in norm["stages"]
        ],
        transitions=norm["transitions"],
        router=norm.get("router", {}),
    )
    return norm, {"composite": identity}, True
