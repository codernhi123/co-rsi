# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Turn selected-parent Train evidence into a component diagnosis."""

import json
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from corsi.algorithm.model_harness_rsi.component_strategy import _Config
from corsi.algorithm.model_harness_rsi.operators.diagnose.prompt_templates import (
    DISAGREEMENT_DIAGNOSIS_PRIORITY,
    REVERSE_PRUNING_DIRECTIVE_FORMAT,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.orchestration.operator.diagnose.prompt_templates import NATIVE_COMPONENT_REFERENCES_FORMAT
from corsi.orchestration.operator.diagnose.structured_rca_diagnoser import StructuredRCADiagnoser
from corsi.orchestration.operator.shared.evidence import bounded_evidence
from corsi.orchestration.worker_capability import WorkerText


class _ComponentText(WorkerText):
    def __init__(
        self,
        ctx,
        diagnosis_components=None,
        patch_envelope=False,
        coevolution_directive: str = "",
    ):
        super().__init__(ctx)
        self.diagnosis_components = diagnosis_components
        self.patch_envelope = patch_envelope
        self.coevolution_directive = coevolution_directive

    async def invoke(self, *, messages, system_prompt_suffix="", effective_input_artifact=None):
        if self.diagnosis_components is not None or self.coevolution_directive:
            messages = deepcopy(messages)
            if self.coevolution_directive:
                messages[0]["content"] += "\n" + self.coevolution_directive + "\n"
            if self.diagnosis_components is not None:
                messages[0]["content"] += NATIVE_COMPONENT_REFERENCES_FORMAT.format(
                    component_names=json.dumps(sorted(self.diagnosis_components)),
                )
        response = await super().invoke(
            messages=messages,
            system_prompt_suffix=system_prompt_suffix,
            effective_input_artifact=effective_input_artifact,
        )
        content = response.content
        if self.diagnosis_components is not None or self.patch_envelope:
            stripped = content.strip()
            if stripped.startswith(("```json\n", "```\n")) and stripped.endswith("\n```"):
                from corsi.orchestration.operator.optimize.skill_patch import document

                content = json.dumps(document(stripped), ensure_ascii=False)
                self.ctx.record(
                    "patch-envelope" if self.patch_envelope else "diagnosis-envelope",
                    dict(kind="complete_json_fence"),
                )
        return SimpleNamespace(content=content)


def _context(ctx, diagnosis_components=None, patch_envelope=False, coevolution_directive=""):
    if ctx.llm is None or ctx.record is None:
        raise ValueError("Component evolution requires bound model and artifact capabilities")
    # A can consume sanitized attempt history. This scene deliberately supplies
    # only current Train evidence, without Gate-derived attempt feedback.
    return SimpleNamespace(
        llm=_ComponentText(ctx, diagnosis_components, patch_envelope, coevolution_directive),
        record=ctx.record,
        config=ctx.config,
        state=None,
    )


def _load_no_jev_train_baseline(path_str: str | None) -> set[str]:
    if not path_str:
        return set()
    p = Path(str(path_str))
    if not p.is_file():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return set()
    if isinstance(data, dict):
        if isinstance(data.get("solved_ids"), list):
            return {str(x) for x in data["solved_ids"]}
        if isinstance(data.get("tasks"), dict):
            return {
                str(tid)
                for tid, info in data["tasks"].items()
                if isinstance(info, dict) and float(info.get("exact_match", 0.0)) >= 0.5
            }
    return set()


def _summarize_compact_trace(trace: list) -> tuple[list[str], dict]:
    lines: list[str] = []
    hook_actions = {
        "before_tool:allow": 0,
        "before_tool:skip": 0,
        "after_tool:sufficient": 0,
        "after_tool:need_more_hops": 0,
        "before_final:accept": 0,
        "before_final:continue": 0,
    }
    for step in trace or ():
        if not isinstance(step, dict):
            continue
        rec = step.get("record") if step.get("type") == "runtime_event" else step
        if not isinstance(rec, dict):
            continue
        kind = rec.get("kind") or rec.get("event")
        if kind == "tool_call" or step.get("type") == "tool_call":
            args = rec.get("args") or step.get("args") or {}
            cmd = str(args.get("command") or "")[:140] if isinstance(args, dict) else ""
            res = str(rec.get("result") or step.get("result") or "")[:180].replace("\n", " ")
            lines.append(f"tool: `{cmd}` -> {res}")
        elif kind == "jev_gate_decision":
            hook = str(rec.get("hook") or "before_final")
            action = str(rec.get("action") or "")
            conf = float(rec.get("confidence", 0.0) or 0.0)
            key = f"{hook}:{action}"
            if key in hook_actions:
                hook_actions[key] += 1
            lines.append(f"jev({hook}): {action} (p={conf:.2f})")
    return lines, hook_actions


def _train(
    rollout,
    limit,
    *,
    compact_trace: bool = False,
    no_jev_solved_ids: set[str] | None = None,
    handoff: dict | None = None,
):
    remaining = limit
    no_jev_set = no_jev_solved_ids or set()

    def bounded(value):
        nonlocal remaining
        if not isinstance(value, str):
            return value
        text = value[:remaining]
        remaining -= len(text)
        return text if len(text) == len(value) else text + "\n[Train evidence truncated]"

    items = []
    disagreement_tasks: list[str] = []
    near_miss_tasks: list[dict] = []
    turns_list: list[int] = []
    tokens_list: list[int] = []
    total_hook_actions = {
        "before_tool:allow": 0,
        "before_tool:skip": 0,
        "after_tool:sufficient": 0,
        "after_tool:need_more_hops": 0,
        "before_final:accept": 0,
        "before_final:continue": 0,
    }

    for item in rollout["items"]:
        tid = str(item["task_id"])
        scores = deepcopy(item["scores"])
        em = float(scores.get("exact_match", scores.get("correct", 0.0)) or 0.0)
        f1 = float(scores.get("f1", 0.0) or 0.0)
        is_disagreement = bool(tid in no_jev_set and em < 0.5)
        if is_disagreement:
            disagreement_tasks.append(tid)

        outputs = []
        for call in item.get("calls", []):
            result = call.get("result") or call.get("failure_facts", {})
            output = result.get("output", {}) if isinstance(result, dict) else {}
            if call.get("stage") == "execute" and isinstance(output, dict):
                usage = output.get("usage") or {}
                if isinstance(usage.get("llm_calls"), (int, float)):
                    turns_list.append(int(usage["llm_calls"]))
                if isinstance(usage.get("total_tokens"), (int, float)):
                    tokens_list.append(int(usage["total_tokens"]))
                if em < 0.5 and f1 >= 0.45:
                    near_miss_tasks.append(
                        dict(
                            task_id=tid,
                            f1=round(f1, 3),
                            turns=usage.get("llm_calls"),
                            answer=str(output.get("answer") or "")[:160],
                        )
                    )
                evidence = {key: bounded(output.get(key)) for key in ("task_prompt", "answer", "error")}
                if compact_trace:
                    evidence["turns"] = usage.get("llm_calls")
                    evidence["tokens"] = usage.get("total_tokens")
                    evidence["disagreement_vs_no_jev"] = is_disagreement
                    if output.get("trace"):
                        trace_lines, hook_counts = _summarize_compact_trace(output["trace"])
                        for k, v in hook_counts.items():
                            total_hook_actions[k] += v
                        evidence["trace_summary"] = bounded("\n".join(trace_lines))
                elif output.get("trace"):
                    evidence["trace"] = bounded(json.dumps(output["trace"], ensure_ascii=False))
                outputs.append(evidence)
        # Reserve text space for every task before inspecting a potentially huge
        # trace. Metadata and scores remain exact, as in the original projection.
        task_budget = limit // max(1, len(rollout["items"]))
        for output in outputs:
            remaining = task_budget // max(1, len(outputs))
            keys = list(output)
            for index, key in enumerate(keys):
                value = output[key]
                if value is None:
                    continue
                share = remaining // max(1, len(keys) - index)
                if key == "trace":
                    text = bounded_evidence(value, max(1, share), marker="[Train evidence truncated]")
                    output[key] = text
                elif isinstance(value, str):
                    text = value[:share]
                    output[key] = text if text == value else text + "\n[Train evidence truncated]"
                else:
                    text = json.dumps(value, ensure_ascii=False)
                remaining -= min(remaining, len(text))
        items.append(
            dict(
                task_id=tid,
                status=item["status"],
                scores=scores,
                outputs=outputs,
            )
        )

    payload = dict(split="train", snapshot_id=rollout["snapshot_id"], items=items)
    if compact_trace or no_jev_set or handoff:
        payload["train_diagnostics_summary"] = dict(
            disagreement_vs_no_jev=sorted(disagreement_tasks),
            near_miss_format_tasks=near_miss_tasks[:12],
            mean_turns=round(sum(turns_list) / len(turns_list), 2) if turns_list else 0.0,
            mean_tokens=round(sum(tokens_list) / len(tokens_list), 1) if tokens_list else 0.0,
            jev_hook_actions=total_hook_actions,
            coevolution_handoff=dict(handoff or {}),
        )
    return payload


def _build_coevolution_directive(*, handoff: dict | None, has_disagreement: bool) -> str:
    parts: list[str] = []
    if has_disagreement:
        parts.append(DISAGREEMENT_DIAGNOSIS_PRIORITY)
    if handoff and handoff.get("m_to_h_pruning_active"):
        parts.append(
            REVERSE_PRUNING_DIRECTIVE_FORMAT.format(model_promoted_total=handoff.get("model_promoted_total", 1)),
        )
    return "\n".join(parts)


class ComponentDiagnose(_Config, DiagnoseOperator):
    implementation_dependencies = (bounded_evidence,)

    def run(self, request, ctx):
        parent = request.parent
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        handoff = getattr(request, "coevolution_handoff", None)
        return self.diagnose(parent, report, ctx, coevolution_handoff=handoff)

    def diagnose(self, parent, rollout, ctx, *, coevolution_handoff=None):
        if rollout["split"] != "train" or rollout["snapshot_id"] != parent.snapshot_id:
            raise ValueError("Component diagnosis requires selected-parent Train evidence")
        mapping = self.mapping(parent.files)
        ctx.record("component-map", dict(parent=parent.snapshot_id, components=mapping))
        no_jev_set = _load_no_jev_train_baseline(self.policy.get("no_jev_baseline_path"))
        handoff = dict(coevolution_handoff) if isinstance(coevolution_handoff, Mapping) else None
        train_payload = _train(
            rollout,
            self.policy["max_evidence_chars"],
            compact_trace=bool(self.policy.get("compact_trace_evidence", False)),
            no_jev_solved_ids=no_jev_set,
            handoff=handoff,
        )
        summary_block = train_payload.get("train_diagnostics_summary") or {}
        directive = _build_coevolution_directive(
            handoff=handoff,
            has_disagreement=bool(
                summary_block.get("disagreement_vs_no_jev") or summary_block.get("near_miss_format_tasks")
            ),
        )
        return StructuredRCADiagnoser(mapping).diagnose(
            parent, train_payload, _context(ctx, mapping, coevolution_directive=directive)
        )
