# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Orthogonal six-stage orchestrator driving RunState and primitive APIs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from corsi.contracts.models import (
    DiagnoseInput,
    FilterInput,
    GateInput,
    ParentSelection,
    RolloutInput,
    SelectInput,
)
from corsi.orchestration.search.queries import failed_scratch_for_parent
from corsi.substrate.metering.llm_meter import BudgetExhausted


class OrthogonalSixStageOrchestrator:
    """Drive Select/Rollout/Diagnose/Optimize/Filter/Gate via orthogonal primitives.

    Supports optional ``module_router``, ``distiller`` (``writes_insights=True``),
    and ``merge_planner`` extended readonly operator slots, plus single or list
    ``filter`` pipelines with ``abort_proposal`` early stopping.
    """

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.config = dict(config or {})

    @staticmethod
    def _attempt_inner_repair(
        rt: Any,
        ops: Mapping[str, Any],
        *,
        step: int,
        parent_id: str,
        task: Any,
        batch: Any,
        sub_scope: Any,
        max_repairs: int,
        smoke_k: int,
        smoke_floor: float | None,
        direction: str = "maximize",
    ) -> tuple[Any | None, bool]:
        cand = None
        smoke_ids = batch.hardest_task_ids(smoke_k, direction=direction) if smoke_k > 0 else ()
        for repair_idx in range(max_repairs):
            base_id = parent_id if cand is None else cand.snapshot_id
            cand, _ = rt.edit(
                f"s{step}:opt{repair_idx}",
                base_id,
                ops.get("optimize"),
                request=task,
                origin_parent_id=parent_id,
                scope_override=sub_scope,
            )
            if cand.snapshot_id in (base_id, parent_id):
                return None, False
            filter_op = ops.get("filter")
            if filter_op is not None:
                flt_req = FilterInput(
                    parent=rt.state.view(parent_id),
                    candidate=rt.state.view(cand.snapshot_id),
                    diff=rt.state.diff(cand.snapshot_id, against=parent_id),
                    intent=getattr(task, "instruction", ""),
                    rollout=batch,
                )
                f_dec = rt.compute(
                    f"s{step}:flt{repair_idx}",
                    filter_op,
                    request=flt_req,
                    target_snapshot_id=cand.snapshot_id,
                    slot="filter",
                )
                if f_dec.action == "abort_proposal":
                    return cand, False
                if not f_dec.accepted:
                    if hasattr(task, "with_feedback"):
                        task = task.with_feedback(f_dec.reason)
                    continue
            if smoke_floor is not None and smoke_ids:
                probe = rt.rollout(f"s{step}:smoke{repair_idx}", cand.snapshot_id, task_ids=smoke_ids)
                probe_score = probe.primary_score()
                below_floor = probe_score < smoke_floor if direction == "maximize" else probe_score > smoke_floor
                if below_floor:
                    if hasattr(task, "with_feedback"):
                        task = task.with_feedback(probe.select_evidence(max_traces=2, direction=direction))
                    continue
            return cand, True
        return cand, False

    @staticmethod
    def _maybe_distill(rt: Any, ops: Mapping[str, Any], step: int, parent_id: str) -> None:
        if hasattr(rt, "stop_reason") and rt.stop_reason():
            return
        distiller = ops.get("distiller")
        if distiller is None:
            return
        recent_failed = failed_scratch_for_parent(rt.state, parent_id, limit=6)
        if not recent_failed:
            return
        rt.compute(
            f"s{step}:distill",
            distiller,
            request={"parent_id": parent_id, "scratch_records": recent_failed},
            slot="distiller",
            role="distiller",
        )

    @staticmethod
    def _evaluate_and_retain(
        rt: Any,
        ops: Mapping[str, Any],
        *,
        step: int,
        cand_id: str,
        parents: Sequence[str],
    ) -> bool:
        cand_report = rt.evaluate(f"s{step}:val", cand_id, "val")
        if isinstance(cand_report, Mapping) and not cand_report.get("complete", True):
            stop = rt.stop_reason() if hasattr(rt, "stop_reason") else None
            if stop:
                raise BudgetExhausted(stop)
            return False
        cand_val = rt.state.val_score(cand_id)
        primary_parent = parents[0]
        parent_val = rt.state.val_score(primary_parent)
        parent_report = None
        if parent_val is None:
            parent_report = rt.evaluate(f"s{step}:pval", primary_parent, "val")
            if isinstance(parent_report, Mapping) and not parent_report.get("complete", True):
                stop = rt.stop_reason() if hasattr(rt, "stop_reason") else None
                if stop:
                    raise BudgetExhausted(stop)
                return False
            parent_val = rt.state.val_score(primary_parent)
        gate_req = GateInput(
            candidate_val=cand_val if cand_val is not None else cand_report,
            parent_val=parent_val if parent_val is not None else (parent_report or {}),
        )
        g_dec = rt.compute(
            f"s{step}:gate",
            ops.get("gate"),
            request=gate_req,
            target_snapshot_id=cand_id,
            slot="gate",
        )
        if g_dec.accepted:
            ev_id = cand_val.evaluation_id if cand_val is not None else f"s{step}:val"
            rt.retain(
                f"s{step}:retain",
                cand_id,
                parents=tuple(parents),
                evidence_ids=(ev_id,),
                reason=g_dec.reason,
            )
            return True
        return False

    def run(
        self,
        rt: Any,
        root_id: str | None = None,
        ops: Mapping[str, Any] | None = None,
        *,
        config: Mapping[str, Any] | None = None,
    ) -> dict:
        """Execute the configured orthogonal six-stage evolution loop.

        Accepts either ``run(rt, root_id, ops, config=...)`` for direct Python
        composition or ``run(ctx)`` when invoked via ``OrchestratorBinding``.
        """
        is_ctx_call = root_id is None and ops is None
        if is_ctx_call and hasattr(rt, "runtime") and hasattr(rt, "root"):
            ctx = rt
            rt = ctx.runtime
            root_id = ctx.root
            if hasattr(rt, "resolve_operators"):
                ops = rt.resolve_operators()
            else:
                ctx_ops = getattr(ctx, "operators", None)
                if isinstance(ctx_ops, Mapping):
                    ops = ctx_ops
                elif ctx_ops is not None:
                    ops = {
                        name: getattr(ctx_ops, name)
                        for name in ("select", "rollout", "diagnose", "optimize", "filter", "gate")
                        if hasattr(ctx_ops, name)
                    }
                else:
                    ops = {}
            config = {**dict(getattr(ctx, "config", None) or {}), **dict(config or {})}
        if root_id is None or ops is None:
            raise ValueError("OrthogonalSixStageOrchestrator.run requires (rt, root_id, ops) or OrchestrationContext")
        cfg = {**self.config, **(config or {})}
        raw_max_steps = cfg.get("max_steps")
        max_steps = int(raw_max_steps) if raw_max_steps is not None else int(getattr(rt, "max_attempts", 1))
        if is_ctx_call and getattr(rt, "max_attempts", None) is not None:
            max_steps = min(max_steps, int(rt.max_attempts))
        max_repairs = int(cfg.get("max_repairs", 1))
        smoke_k = int(cfg.get("smoke_k", 0))
        smoke_floor = cfg.get("smoke_floor")
        top_k = int(cfg.get("final_top_k", 5))
        configured_train_ids = tuple(cfg.get("train_task_ids", ()) or ())
        train_task_ids = (
            configured_train_ids
            if configured_train_ids
            else (rt.train_task_ids() if hasattr(rt, "train_task_ids") else ())
        )
        stop_reason = "attempt_limit"
        retained_ids: list[str] = [root_id]

        if hasattr(rt.state, "register_root"):
            rt.state.register_root(root_id)

        baseline = None
        if rt.state.val_score(root_id) is None:
            try:
                baseline = rt.evaluate("baseline", root_id, "val")
            except BudgetExhausted as exc:
                reason = str(exc) or "budget_exhausted"
                if is_ctx_call and hasattr(rt, "finish_selected"):
                    return rt.finish_selected(reason, [root_id], root_id)
                if is_ctx_call and hasattr(rt, "finish"):
                    return rt.finish(reason, [])
                return {"selected_snapshot_id": root_id, "reason": reason, "complete": False}
            if isinstance(baseline, Mapping) and not baseline.get("complete", True):
                reason = (rt.stop_reason() if hasattr(rt, "stop_reason") else None) or "baseline_failed"
                if is_ctx_call and hasattr(rt, "finish"):
                    return rt.finish(reason, [])
                return {"selected_snapshot_id": root_id, "reason": reason, "complete": False}
        cfg_dir = cfg.get("direction")
        direction = str(cfg_dir) if cfg_dir in ("maximize", "minimize") else ""
        if not direction and isinstance(baseline, Mapping):
            cond = baseline.get("conditions") or {}
            primary_key = cfg.get("primary_metric") or cond.get("primary_metric")
            metric_info = (cond.get("metrics") or {}).get(primary_key) if primary_key else None
            if isinstance(metric_info, Mapping) and metric_info.get("direction") in ("maximize", "minimize"):
                direction = str(metric_info["direction"])
        if not direction and hasattr(rt, "optimization_direction"):
            direction = str(rt.optimization_direction())
        if direction not in ("maximize", "minimize"):
            direction = "maximize"

        for step in range(max_steps):
            stop = rt.stop_reason() if hasattr(rt, "stop_reason") else None
            if stop:
                stop_reason = stop
                break
            try:
                sel = rt.compute(
                    f"s{step}:sel",
                    ops.get("select"),
                    request=SelectInput(step=step, allow_pair=ops.get("merge_planner") is not None),
                    slot="select",
                )
                if (
                    isinstance(sel, ParentSelection)
                    and len(sel.parent_ids) == 2
                    and ops.get("merge_planner") is not None
                ):
                    p1, p2 = sel.parent_ids
                    merge_task = rt.compute(
                        f"s{step}:mplan",
                        ops.get("merge_planner"),
                        request={"parent_view": rt.state.view(p1), "diff": rt.state.diff(p2, against=p1)},
                        slot="merge_planner",
                        role="merge_planner",
                    )
                    merged, _ = rt.edit(
                        f"s{step}:mopt",
                        p1,
                        ops.get("optimize"),
                        request=merge_task,
                        origin_parent_id=p1,
                    )
                    if merged.snapshot_id in (p1, p2):
                        if hasattr(rt, "observe_step"):
                            rt.observe_step(retained=False)
                        continue
                    flt_op = ops.get("filter")
                    if flt_op is not None:
                        f_dec = rt.compute(
                            f"s{step}:mflt",
                            flt_op,
                            request=FilterInput(
                                parent=rt.state.view(p1),
                                candidate=rt.state.view(merged.snapshot_id),
                                diff=rt.state.diff(merged.snapshot_id, against=p1),
                                intent=getattr(merge_task, "instruction", ""),
                            ),
                            target_snapshot_id=merged.snapshot_id,
                            slot="filter",
                        )
                        if not f_dec.accepted:
                            if hasattr(rt, "observe_step"):
                                rt.observe_step(retained=False)
                            continue
                    m_retained = self._evaluate_and_retain(
                        rt, ops, step=step, cand_id=merged.snapshot_id, parents=(p1, p2)
                    )
                    if m_retained:
                        retained_ids.append(merged.snapshot_id)
                    if hasattr(rt, "observe_step"):
                        rt.observe_step(retained=m_retained)
                    continue

                parent_id = (
                    sel
                    if isinstance(sel, str)
                    else (sel.parent_id if hasattr(sel, "parent_id") else sel.parent_ids[0])
                )
                plan = rt.compute(
                    f"s{step}:plan",
                    ops.get("rollout"),
                    request=RolloutInput(parent_id=parent_id, task_ids=train_task_ids),
                    slot="rollout",
                )
                batch = rt.rollout(f"s{step}:roll", parent_id, plan=plan)

                sub_scope = None
                focus_paths: tuple[str, ...] = ()
                router = ops.get("module_router")
                if router is not None:
                    routed = rt.compute(
                        f"s{step}:route",
                        router,
                        request={"parent_view": rt.state.view(parent_id), "batch": batch},
                        slot="module_router",
                        role="module_router",
                    )
                    if hasattr(routed, "editable_globs"):
                        sub_scope = routed
                        focus_paths = tuple(routed.editable_globs or ())
                    elif isinstance(routed, (tuple, list)):
                        focus_paths = tuple(str(path) for path in routed)

                diag = rt.compute(
                    f"s{step}:diag",
                    ops.get("diagnose"),
                    request=DiagnoseInput(
                        parent=rt.state.view(parent_id),
                        rollout=batch,
                        focus_paths=focus_paths,
                    ),
                    slot="diagnose",
                )
                task = getattr(diag, "task", diag)

                cand, passed_inner = self._attempt_inner_repair(
                    rt,
                    ops,
                    step=step,
                    parent_id=parent_id,
                    task=task,
                    batch=batch,
                    sub_scope=sub_scope,
                    max_repairs=max_repairs,
                    smoke_k=smoke_k,
                    smoke_floor=smoke_floor,
                    direction=direction,
                )
                if not passed_inner or cand is None:
                    self._maybe_distill(rt, ops, step, parent_id)
                    if hasattr(rt, "observe_step"):
                        rt.observe_step(retained=False)
                    continue

                retained = self._evaluate_and_retain(rt, ops, step=step, cand_id=cand.snapshot_id, parents=(parent_id,))
                if retained:
                    retained_ids.append(cand.snapshot_id)
                else:
                    self._maybe_distill(rt, ops, step, parent_id)
                if hasattr(rt, "observe_step"):
                    rt.observe_step(retained=retained)
            except BudgetExhausted as exc:
                stop_reason = str(exc) or "budget_exhausted"
                break

        candidates = rt.state.top_retained_ids(
            top_k,
            primary_metric=cfg.get("primary_metric"),
            direction=direction,
        )
        try:
            final = rt.select_final_on_val("final:val", root=root_id, candidates=candidates, direction=direction)
        except BudgetExhausted as exc:
            stop_reason = str(exc) or "budget_exhausted"
            final = {"selected_snapshot_id": root_id, "evaluation_id": ""}
        if is_ctx_call and hasattr(rt, "finish_selected"):
            state_retained = tuple(rec.snapshot_id for rec in rt.state.records(tiers=("retained",)))
            output_versions = [
                sid
                for sid in dict.fromkeys((root_id, *state_retained, *retained_ids, *candidates))
                if sid == root_id or rt.state.record(sid).tier == "retained"
            ]
            selected_id = final["selected_snapshot_id"]
            if selected_id not in output_versions:
                output_versions.append(selected_id)
            eval_id = (
                final.get("evaluation_id")
                or ("baseline" if selected_id == root_id and baseline is not None else "")
            )
            return rt.finish_selected(
                stop_reason,
                output_versions,
                selected_id,
                selected_evaluation=eval_id or None,
            )
        return final


Orchestrator = OrthogonalSixStageOrchestrator
ALLOW_EXTENDED_READONLY_ROLES = True


def normalize_config(config):
    """Normalize configuration keys accepted by the orthogonal six-stage orchestrator."""
    from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text

    defaults = dict(
        max_steps=None,
        max_repairs=None,
        smoke_k=None,
        smoke_floor=None,
        final_top_k=None,
        train_task_ids=None,
        primary_metric=None,
        direction=None,
        edit_budget=None,
        max_evidence_chars=None,
        objective=None,
    )
    result = fields(config, defaults)
    if result["direction"] is not None:
        if result["direction"] not in ("maximize", "minimize"):
            raise ConfigurationError("direction", "Expected 'maximize' or 'minimize'")
    else:
        result.pop("direction")
    for int_key in ("max_repairs", "final_top_k", "edit_budget", "max_evidence_chars"):
        if result[int_key] is not None:
            integer(result[int_key], int_key, 1)
        else:
            result.pop(int_key)
    for int_key in ("max_steps", "smoke_k"):
        if result[int_key] is not None:
            integer(result[int_key], int_key, 0)
        else:
            result.pop(int_key)
    if result["smoke_floor"] is not None:
        number(result["smoke_floor"], "smoke_floor", inclusive=True)
    else:
        result.pop("smoke_floor")
    if result["train_task_ids"] is not None:
        if not isinstance(result["train_task_ids"], (list, tuple)) or any(
            not isinstance(tid, str) or not tid.strip() for tid in result["train_task_ids"]
        ):
            raise ValueError("train_task_ids must be a sequence of nonempty strings")
        result["train_task_ids"] = list(result["train_task_ids"])
    else:
        result.pop("train_task_ids")
    for text_key in ("primary_metric", "objective"):
        if result[text_key] is not None:
            text(result[text_key], text_key)
        else:
            result.pop(text_key)
    return result


def prepare(config, **requirements):
    del requirements
    return normalize_config(config), {}, False
