# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TextGrad textual backpropagation (Diagnose stage): Eval -> Response -> Variable."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from corsi.algorithm.textgrad import prompt_templates
from corsi.algorithm.textgrad.config import DEFAULT_ROLE_DESCRIPTION, PLAN
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, validate_relative_path
from corsi.orchestration.operator.shared.evidence import (
    extract_train_item_evidence,
    format_trace_events,
    sanitize_train_report,
    truncate_head_tail,
)
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import ConfigurationError, fields, integer

_ALLOWED_OBJECT_KINDS = frozenset(("instruction", "text"))


def _normalize_optimization_object(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigurationError("optimization_object", "Expected a mapping")
    parsed = fields(value, {}, ("kind", "paths"))
    kind = parsed.get("kind")
    if kind not in _ALLOWED_OBJECT_KINDS:
        raise ConfigurationError("optimization_object.kind", f"Expected one of {sorted(_ALLOWED_OBJECT_KINDS)}")
    paths = parsed.get("paths")
    if not isinstance(paths, list) or not paths:
        raise ConfigurationError("optimization_object.paths", "Expected a nonempty list of relative paths")
    cleaned: list[str] = []
    for item in paths:
        if not isinstance(item, str) or not item:
            raise ConfigurationError("optimization_object.paths", "Each path must be a nonempty string")
        validate_relative_path(item)
        if item not in cleaned:
            cleaned.append(item)
    return {"kind": kind, "paths": cleaned}


def _decode_snapshot_text(files: Mapping[str, Any], path: str) -> str | None:
    entry = files.get(path)
    if entry is None:
        return None
    raw = entry.content if hasattr(entry, "content") else entry
    if not isinstance(raw, (bytes, bytearray)):
        return None
    if b"\0" in raw:
        return None
    try:
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _render_task_query(task_input: Any, observed_prompt: str, max_chars: int) -> str:
    if observed_prompt.strip():
        return truncate_head_tail(observed_prompt.strip(), max_chars, label="query truncated")
    if isinstance(task_input, str):
        return truncate_head_tail(task_input.strip(), max_chars, label="query truncated")
    if isinstance(task_input, Mapping):
        for key in ("question", "prompt", "query", "instruction", "input", "problem"):
            val = task_input.get(key)
            if isinstance(val, str) and val.strip():
                rest = {k: v for k, v in task_input.items() if k != key and v not in (None, "", [], {})}
                if not rest:
                    return truncate_head_tail(val.strip(), max_chars, label="query truncated")
                body = f"{val.strip()}\n\nAdditional context:\n{json.dumps(rest, ensure_ascii=False, sort_keys=True)}"
                return truncate_head_tail(body, max_chars, label="query truncated")
        dumped = json.dumps(dict(task_input), ensure_ascii=False, sort_keys=True)
        return truncate_head_tail(dumped, max_chars, label="query truncated")
    if task_input is None:
        return "(task query unavailable)"
    return truncate_head_tail(str(task_input), max_chars, label="query truncated")


def _render_eval_output(
    item: Mapping[str, Any],
    evidence: Mapping[str, Any],
    *,
    primary_metric: str,
    max_chars: int,
) -> str:
    status = str(item.get("status") or "unknown")
    scores = item.get("scores") or {}
    parts = [f"status={status}"]
    if isinstance(scores, Mapping) and scores:
        primary_val = scores.get(primary_metric)
        if primary_val is not None:
            parts.append(f"{primary_metric}={primary_val}")
        others = [f"{k}={v}" for k, v in sorted(scores.items()) if k != primary_metric]
        if others:
            parts.append("other_scores={" + ", ".join(others) + "}")
    feedback = evidence.get("feedback")
    if feedback not in (None, "", {}, []):
        fb_text = feedback if isinstance(feedback, str) else json.dumps(feedback, ensure_ascii=False, sort_keys=True)
        parts.append(f"public_feedback={fb_text}")
    error_text = evidence.get("error")
    if isinstance(error_text, str) and error_text.strip():
        parts.append(f"error={error_text.strip()}")
    return truncate_head_tail("\n".join(parts), max_chars, label="eval truncated")


def _is_perfect_score(
    item: Mapping[str, Any],
    *,
    primary_metric: str,
    direction: str,
    threshold: float | None,
) -> bool:
    if item.get("status") != "graded":
        return False
    scores = item.get("scores")
    if not isinstance(scores, Mapping):
        return False
    val = scores.get(primary_metric)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    bound = threshold if threshold is not None else (1.0 if direction == "maximize" else 0.0)
    return float(val) >= float(bound) if direction == "maximize" else float(val) <= float(bound)


def _metric_direction(rollout: Mapping[str, Any], primary_metric: str) -> str:
    conditions = rollout.get("conditions")
    if isinstance(conditions, Mapping):
        metrics = conditions.get("metrics")
        if isinstance(metrics, Mapping):
            meta = metrics.get(primary_metric)
            if isinstance(meta, Mapping) and meta.get("direction") in ("maximize", "minimize"):
                return str(meta.get("direction"))
    return "maximize"


def _invoke_model(ctx, name: str, system_prompt: str, user_prompt: str) -> str:
    if ctx.record is None:
        raise ValueError("Managed model and artifact capabilities are required")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    ctx.record(f"{name}-input", {"messages": messages})
    output, _ = invoke_worker(ctx, f"{name}-response", messages=messages, error_artifact=f"{name}-error")
    return output.strip()


class TextGradBackwardDiagnoser(DiagnoseOperator):
    """Compute per-sample textual gradients (two-hop chain rule or one-hop ablation) and aggregate them."""

    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True
    provided_plan_formats = (PLAN,)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config or {},
            dict(
                modules=None,
                optimization_object=None,
                history_enabled=False,
                max_evidence_chars=None,
            ),
        )
        result["optimization_object"] = _normalize_optimization_object(result.get("optimization_object"))
        if not isinstance(result.get("history_enabled"), bool):
            raise ConfigurationError("history_enabled", "Must be a boolean")
        max_chars = result.get("max_evidence_chars")
        if max_chars is not None:
            integer(max_chars, "max_evidence_chars", 500)
        return result

    def __init__(
        self,
        modules: dict | None = None,
        optimization_object: dict | None = None,
        history_enabled: bool = False,
        max_evidence_chars: int | None = None,
    ):
        self.modules = modules
        self.optimization_object = optimization_object
        self.history_enabled = history_enabled
        self.max_evidence_chars = max_evidence_chars

    def _resolve_target_paths(self, parent, tg_cfg: Mapping[str, Any]) -> list[str]:
        explicit = tg_cfg.get("target_paths")
        if isinstance(explicit, list) and explicit:
            paths = [str(p) for p in explicit if isinstance(p, str) and p]
        elif isinstance(self.optimization_object, Mapping) and self.optimization_object.get("paths"):
            paths = [str(p) for p in self.optimization_object.get("paths") or ()]
        else:
            paths = sorted(parent.files.keys())
        return [p for p in paths if _decode_snapshot_text(parent.files, p) is not None]

    @staticmethod
    def _variable_role(path: str, base_role: str, total_vars: int) -> str:
        if total_vars <= 1:
            return base_role
        return f"{base_role} (file: {path})"

    @staticmethod
    def _reduce_variable_gradients(
        ctx,
        *,
        path_idx: int,
        reduction: str,
        raw_gradients: list[str],
        context_blocks: list[str],
        role_desc: str,
        response_desc: str,
        conversations: list[str],
    ) -> tuple[str, str]:
        if not raw_gradients:
            return "", ""
        raw_joined = "\n\n".join(raw_gradients)
        if reduction == "mean" and len(raw_gradients) > 1:
            reduce_prompt = prompt_templates.build_reduce_mean_prompt(raw_gradients)
            reduced = _invoke_model(
                ctx,
                f"textgrad-reduce-v{path_idx}",
                prompt_templates.REDUCE_MEAN_SYSTEM_PROMPT,
                reduce_prompt,
            )
            combined_conv = "\n".join(conversations)
            ctx_text = prompt_templates.format_gradient_context(
                context=combined_conv,
                response_desc=response_desc,
                variable_desc=role_desc,
                feedback=reduced,
            )
            return ctx_text, reduced
        return "\n".join(context_blocks), raw_joined

    def run(self, request, ctx) -> DiagnosisReport:
        notes = dict(getattr(request, "stage_notes", None) or {})
        train_inputs = dict(getattr(request, "train_inputs", None) or {})
        return self.diagnose(request.parent, request.rollout, ctx, stage_notes=notes, train_inputs=train_inputs)

    def diagnose(self, parent, rollout, ctx, *, stage_notes=None, train_inputs=None):
        raw_inputs = stage_notes if stage_notes is not None else getattr(ctx, "inputs", None)
        tg_cfg = raw_inputs.get("textgrad") if isinstance(raw_inputs, Mapping) else {}
        if not isinstance(tg_cfg, Mapping):
            tg_cfg = {}
        if train_inputs is None:
            train_inputs = raw_inputs.get("train_inputs") if isinstance(raw_inputs, Mapping) else {}
        if not isinstance(train_inputs, Mapping):
            train_inputs = {}

        primary_metric = str(ctx.config.get("primary_metric") or "score")
        backward_hops = int(tg_cfg.get("backward_hops", 2))
        reduction = str(tg_cfg.get("gradient_reduction", "sum"))
        skip_perfect = bool(tg_cfg.get("skip_perfect_samples", False))
        perfect_threshold = tg_cfg.get("perfect_score_threshold")
        in_context_examples = tuple(tg_cfg.get("in_context_examples") or ())
        base_role = str(tg_cfg.get("role_description") or DEFAULT_ROLE_DESCRIPTION)
        cfg_evidence = tg_cfg.get("max_evidence_chars")
        max_evidence = int(self.max_evidence_chars or cfg_evidence or 24000)
        max_trace = int(tg_cfg.get("max_trace_chars", 3000))

        target_paths = self._resolve_target_paths(parent, tg_cfg)
        var_texts = {path: _decode_snapshot_text(parent.files, path) or "" for path in target_paths}
        safe_report = sanitize_train_report(rollout)
        items = [item for item in (safe_report.get("items") or ()) if isinstance(item, Mapping)]
        direction = _metric_direction(safe_report, primary_metric)
        fn_purpose = (
            f"Benchmark scoring function computing metric '{primary_metric}' "
            f"(direction: {direction}) for a task prediction."
        )
        response_desc = "reasoning and prediction from the language model"

        per_var_raw: dict[str, list[str]] = {path: [] for path in target_paths}
        per_var_ctx: dict[str, list[str]] = {path: [] for path in target_paths}
        per_var_conv: dict[str, list[str]] = {path: [] for path in target_paths}
        skipped_count = 0
        item_budget = max(800, max_evidence // max(1, len(items)))

        for idx, item in enumerate(items):
            if skip_perfect and _is_perfect_score(
                item,
                primary_metric=primary_metric,
                direction=direction,
                threshold=perfect_threshold,
            ):
                skipped_count += 1
                continue

            task_id = str(item.get("task_id") or f"task-{idx}")
            evidence = extract_train_item_evidence(item)
            query = _render_task_query(train_inputs.get(task_id), str(evidence.get("task_prompt") or ""), item_budget)
            answer_raw = str(evidence.get("answer") or "(empty response)")
            answer = truncate_head_tail(answer_raw, item_budget, label="answer truncated")
            trace_obj = evidence.get("trace")
            trace_text = format_trace_events(trace_obj, max_trace) if trace_obj else ""
            eval_output = _render_eval_output(item, evidence, primary_metric=primary_metric, max_chars=item_budget)

            response_grad = ""
            if backward_hops == 2:
                hop1_prompt = prompt_templates.build_eval_backward_prompt(
                    function_purpose=fn_purpose,
                    task_query=query,
                    response_value=answer,
                    eval_output=eval_output,
                    response_desc=response_desc,
                    trace_excerpt=trace_text,
                    in_context_examples=in_context_examples,
                )
                response_grad = _invoke_model(
                    ctx,
                    f"textgrad-hop1-t{idx}",
                    prompt_templates.BACKWARD_SYSTEM_PROMPT,
                    hop1_prompt,
                )

            for v_idx, path in enumerate(target_paths):
                var_text = var_texts.get(path, "")
                role_desc = self._variable_role(path, base_role, len(target_paths))
                conversation = prompt_templates.format_conversation(var_text, query, answer)
                if backward_hops == 2:
                    hop2_prompt = prompt_templates.build_chain_backward_prompt(
                        variable_desc=role_desc,
                        variable_value=var_text,
                        conversation=conversation,
                        response_desc=response_desc,
                        response_gradient=response_grad,
                        in_context_examples=in_context_examples,
                    )
                    var_grad = _invoke_model(
                        ctx,
                        f"textgrad-hop2-t{idx}-v{v_idx}",
                        prompt_templates.BACKWARD_SYSTEM_PROMPT,
                        hop2_prompt,
                    )
                else:
                    single_prompt = prompt_templates.build_single_hop_backward_prompt(
                        variable_desc=role_desc,
                        variable_value=var_text,
                        conversation=conversation,
                        eval_output=eval_output,
                        in_context_examples=in_context_examples,
                    )
                    var_grad = _invoke_model(
                        ctx,
                        f"textgrad-hop1-direct-t{idx}-v{v_idx}",
                        prompt_templates.BACKWARD_SYSTEM_PROMPT,
                        single_prompt,
                    )

                if var_grad:
                    raw_list = per_var_raw.get(path)
                    ctx_list = per_var_ctx.get(path)
                    conv_list = per_var_conv.get(path)
                    if raw_list is not None and ctx_list is not None and conv_list is not None:
                        raw_list.append(var_grad)
                        conv_list.append(conversation)
                        ctx_list.append(
                            prompt_templates.format_gradient_context(
                                context=conversation,
                                response_desc=response_desc,
                                variable_desc=role_desc,
                                feedback=var_grad,
                            )
                        )

        variables_plan: dict[str, dict[str, Any]] = {}
        for v_idx, path in enumerate(target_paths):
            role_desc = self._variable_role(path, base_role, len(target_paths))
            raw_list = per_var_raw.get(path) or []
            ctx_list = per_var_ctx.get(path) or []
            conv_list = per_var_conv.get(path) or []
            agg_ctx, raw_text = self._reduce_variable_gradients(
                ctx,
                path_idx=v_idx,
                reduction=reduction,
                raw_gradients=raw_list,
                context_blocks=ctx_list,
                role_desc=role_desc,
                response_desc=response_desc,
                conversations=conv_list,
            )
            variables_plan[path] = {
                "role_description": role_desc,
                "current_text": var_texts.get(path, ""),
                "aggregated_gradient_context": agg_ctx,
                "raw_gradient_text": raw_text,
                "gradient_count": len(raw_list),
            }

        plan = {
            "schema": PLAN,
            "backward_hops": backward_hops,
            "gradient_reduction": reduction,
            "n_tasks": len(items),
            "n_skipped_perfect": skipped_count,
            "variables": variables_plan,
        }
        return DiagnosisReport(parent.snapshot_id, json.dumps(plan, ensure_ascii=False))
