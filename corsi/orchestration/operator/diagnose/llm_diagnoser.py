# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Produce validated, evidence-linked observations and root-cause hypotheses."""

import json
from dataclasses import fields as dataclass_fields

from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.prompt_templates import (
    DIAGNOSIS_GUIDANCE,
    DIAGNOSIS_PROMPT_FORMAT,
    DIAGNOSIS_REQUEST,
)
from corsi.orchestration.operator.diagnose.prompt_templates import HISTORY_PROMPT as HISTORY_PROMPT
from corsi.orchestration.operator.diagnose.worker_prompt import invoke
from corsi.orchestration.operator.optimize.direct_llm_patch import _pairs
from corsi.substrate.configuration import ConfigurationError, fields, integer


def _prompt_template(finding_type):
    names = [field.name for field in dataclass_fields(finding_type)]
    generic = finding_type is DiagnosticFinding
    return DIAGNOSIS_PROMPT_FORMAT.format(
        request=DIAGNOSIS_REQUEST,
        finding_fields=", ".join(names[:-1]) + " and\n" + names[-1],
        uncertainty_field="the last\nfield" if generic else "insufficient_evidence",
        reference_fields=(
            "The three\nplural reference fields" if generic else "The task_ids, paths and components fields"
        ),
    )


PROMPT_TEMPLATE = _prompt_template(DiagnosticFinding)


def _query_state_history(state, request, *, max_chars: int = 12000) -> dict:
    """Answer bounded LLM history queries strictly from role-cropped RunState."""
    if not isinstance(request, dict):
        return {"error": "history query must be a JSON object"}
    kind = str(request.get("kind") or "")
    if kind == "candidates":
        limit = int(request.get("limit", 12))
        rows = [
            {
                "snapshot_id": rec.snapshot_id,
                "tier": rec.tier,
                "outcome": rec.outcome,
                "parents": list(rec.parents),
                "intent": rec.intent,
                "train_metrics": dict(rec.train_metrics),
            }
            for rec in state.records(limit=limit)
        ]
        payload: dict = {"kind": kind, "candidates": rows}
    elif kind == "files":
        snap_id = str(request.get("snapshot_id") or "")
        view = state.view(snap_id)
        payload = {"kind": kind, "snapshot_id": snap_id, "paths": sorted(view.files)}
    elif kind == "diff":
        snap_id = str(request.get("snapshot_id") or "")
        against = request.get("against")
        diff = state.diff(snap_id, against=str(against) if against else None)
        payload = {"kind": kind, "snapshot_id": snap_id, "patch": diff.patch}
    elif kind in ("train_evaluations", "train_rollouts"):
        limit = int(request.get("limit", 10))
        snap_id = request.get("snapshot_id")
        rows = list(state.train_evaluations(snapshot_id=str(snap_id) if snap_id else None, limit=limit))
        payload = {"kind": kind, "evaluations": rows}
    elif kind == "execution_artifacts":
        eval_id = str(request.get("evaluation_id") or "")
        task_id = str(request.get("task_id") or "")
        rep = int(request.get("repetition", 0))
        payload = {"kind": kind, "artifacts": dict(state.artifacts(eval_id, task_id, repetition=rep))}
    elif kind == "insights":
        limit = int(request.get("limit", 12))
        rows = [
            {"kind": i.kind, "summary": i.summary, "evidence_ids": list(i.evidence_ids)}
            for i in state.insights(limit=limit)
        ]
        payload = {"kind": kind, "insights": rows}
    else:
        payload = {"kind": kind, "error": f"Unsupported state history query kind: {kind!r}"}
    encoded = json.dumps(payload, ensure_ascii=False)
    if len(encoded) > max_chars:
        return {"kind": kind, "truncated": True, "preview": encoded[: max(0, max_chars - 64)]}
    return payload


def parse_diagnosis(content, parent, rollout, components, *, finding_type=DiagnosticFinding):
    try:
        value = json.loads(content, object_pairs_hook=_pairs)
        if not isinstance(value, dict) or set(value) != {"summary", "findings"}:
            raise ValueError("Expected summary and findings")
        if (
            not isinstance(value["summary"], str)
            or not value["summary"].strip()
            or not isinstance(value["findings"], list)
        ):
            raise ValueError("Invalid summary or findings")
        findings = []
        allowed = dict(
            task_ids={i["task_id"] for i in rollout["items"]},
            paths=set(parent.files),
            components=set(components),
        )
        finding_fields = {field.name for field in dataclass_fields(finding_type)}
        for item in value["findings"]:
            if not isinstance(item, dict) or set(item) != finding_fields:
                raise ValueError("Invalid finding fields")
            for key in ("observation", "hypothesis", "insufficient_evidence"):
                if not isinstance(item[key], str) or (key != "insufficient_evidence" and not item[key].strip()):
                    raise ValueError(f"Invalid {key}")
            for key, permitted in allowed.items():
                refs = item[key]
                if not isinstance(refs, list) or any(not isinstance(v, str) for v in refs):
                    raise ValueError(f"Invalid {key} references")
                unique_refs = set(refs)
                if len(refs) != len(unique_refs) or not unique_refs <= permitted:
                    raise ValueError(f"Invalid {key} references")
            findings.append(finding_type(**{k: tuple(v) if k in allowed else v for k, v in item.items()}))
        return DiagnosisReport(parent.snapshot_id, value["summary"], tuple(findings))
    except (ValueError, TypeError, KeyError) as exc:
        raise InvalidOperatorOutput(f"Invalid structured diagnosis: {exc}") from exc


class LLMDiagnoser(DiagnoseOperator):
    """Structured diagnosis template; subclasses supply method instructions."""

    method_instructions = ""
    finding_type = DiagnosticFinding
    example_fields = None
    guidance = DIAGNOSIS_GUIDANCE
    retry_safe = True
    required_capabilities = ("model",)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        if isinstance(config, dict) and "modules" in config and "components" in config:
            raise ConfigurationError("modules", "Use either modules or components, not both")
        has_modules = isinstance(config, dict) and "modules" in config
        required = ("modules",) if has_modules else ("components",)
        result = fields(
            config,
            dict(history_enabled=False, history_max_queries=8, history_max_chars=12000),
            required,
        )
        cls(**result)
        return result

    def __init__(
        self,
        modules=None,
        history_enabled=False,
        history_max_queries=8,
        history_max_chars=12000,
        *,
        components=None,
    ):
        from corsi.orchestration.operator.optimize.targeted_component_mutator import validate_components

        if modules is not None and components is not None:
            raise ConfigurationError("modules", "Use either modules or components, not both")
        selected = modules if modules is not None else components
        self.modules = self.components = validate_components(selected)
        if not isinstance(history_enabled, bool):
            raise ConfigurationError("history_enabled", "Expected a boolean")
        for key, value, maximum in (
            ("history_max_queries", history_max_queries, 32),
            ("history_max_chars", history_max_chars, 32000),
        ):
            integer(value, key, 1)
            if value > maximum:
                raise ConfigurationError(key, f"Must be <= {maximum}")
        self.history_enabled = history_enabled
        self.history_max_queries = history_max_queries
        self.history_max_chars = history_max_chars

    @staticmethod
    def prepare_input(parent, rollout, ctx):
        return {}

    def prompt(self):
        template = _prompt_template(self.finding_type)
        if not self.method_instructions:
            return template
        return template + "\n## Method strategy\n" + self.method_instructions

    @staticmethod
    def finalize(result, data):
        return result

    @staticmethod
    def correct_invalid_diagnosis(ctx, data, error):
        """Optionally request one replacement for a completed but invalid diagnosis."""
        return None

    def _validate_diagnosis(self, content, parent, rollout, ctx, data, name):
        try:
            result = parse_diagnosis(
                content, parent, rollout, self.components, finding_type=self.finding_type
            )
            return self.finalize(result, data)
        except InvalidOperatorOutput as exc:
            ctx.record(f"{name}-error", dict(kind=type(exc).__name__, reason=str(exc)))
            raise

    def diagnose(self, parent, rollout, ctx):
        extra = self.prepare_input(parent, rollout, ctx)
        files = {path: content.decode("utf-8", errors="replace") for path, content in parent.files.items()}
        data = dict(files=files, rollout=rollout, components=self.components)
        data.update(extra)
        if self.history_enabled:
            if ctx.state is None:
                raise ValueError("RunState capability is required when history_enabled")
            data.setdefault("history_results", [])
            insights = [
                {"kind": i.kind, "summary": i.summary, "evidence_ids": list(i.evidence_ids)}
                for i in ctx.state.insights()
            ]
            data.update(experiences=insights, history_max_chars=self.history_max_chars)
            remaining = self.history_max_queries - len(data["history_results"])
            for turn in range(self.history_max_queries + 1):
                data["history_queries_remaining"] = remaining
                content = invoke(
                    ctx,
                    f"diagnosis-{turn}",
                    self.prompt() + HISTORY_PROMPT,
                    data,
                    finding_type=self.finding_type,
                    example_fields=self.example_fields,
                    guidance=self.guidance,
                )
                try:
                    response = json.loads(content, object_pairs_hook=_pairs)
                except (ValueError, TypeError):
                    break  # The existing final-output validator reports the failure.
                if not isinstance(response, dict) or "history_queries" not in response:
                    break
                requests = response["history_queries"]
                valid_batch = isinstance(requests, list) and 0 < len(requests) <= remaining
                if set(response) != {"history_queries"} or not valid_batch:
                    raise InvalidOperatorOutput("Invalid history query batch or exhausted history budget")
                for request in requests:
                    result = _query_state_history(ctx.state, request, max_chars=self.history_max_chars)
                    row = dict(request=request, response=result)
                    data["history_results"].append(row)
                    ctx.record(f"diagnosis-history-{self.history_max_queries - remaining}", row)
                    remaining -= 1
        else:
            content = invoke(
                ctx,
                "diagnosis",
                self.prompt(),
                data,
                finding_type=self.finding_type,
                example_fields=self.example_fields,
                guidance=self.guidance,
            )
        try:
            return self._validate_diagnosis(content, parent, rollout, ctx, data, "diagnosis")
        except InvalidOperatorOutput as exc:
            replacement = self.correct_invalid_diagnosis(ctx, data, exc)
            if replacement is None:
                raise
        return self._validate_diagnosis(replacement, parent, rollout, ctx, data, "diagnosis-correction")
