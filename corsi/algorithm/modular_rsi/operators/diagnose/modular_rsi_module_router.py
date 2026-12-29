# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone ModularRSI module router ReadOperator (path ranking + LLM finding routing)."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from corsi.algorithm.modular_rsi import prompt_templates
from corsi.algorithm.modular_rsi.operators.diagnose._common import (
    ROUTING_TAG_RE,
    effective_max_attempts,
    invoke_text,
    normalize_attempts_config,
    parse_json_object,
)
from corsi.algorithm.modular_rsi.state import validate_routing_payload
from corsi.contracts.models import DiagnosisReport, OperatorContext
from corsi.orchestration.search.queries import failed_scratch_for_parent


def _matches_any(path: str, globs: tuple[str, ...]) -> bool:
    for pattern in globs:
        if fnmatch.fnmatch(path, pattern):
            return True
    return False


class ModularRSIModuleRouter:
    """Prioritize module paths deterministically or route a diagnostic finding via LLM."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    implementation_dependencies = (prompt_templates,)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        return normalize_attempts_config(config)

    def __init__(
        self,
        *,
        max_paths: int = 2,
        allowed_globs: tuple[str, ...] = (),
        max_attempts: int = 3,
    ) -> None:
        self.max_paths = max(1, int(max_paths))
        self.allowed_globs = tuple(allowed_globs)
        self.max_attempts = max(1, int(max_attempts))

    def run(self, request: object, ctx: OperatorContext) -> tuple[str, ...] | DiagnosisReport:
        """Route a finding via LLM when ``finding`` is present, else rank target module paths."""
        req = request if isinstance(request, Mapping) else {}
        if "finding" in req and req.get("finding") is not None:
            return self._route_finding(req, ctx)
        return self._rank_paths(req, ctx)

    def _rank_paths(self, req: Mapping[str, Any], ctx: OperatorContext) -> tuple[str, ...]:
        parent_view = req.get("parent_view")
        if parent_view is None:
            return ()
        all_paths = tuple(sorted(parent_view.files))
        globs = tuple(req.get("allowed_globs") or self.allowed_globs)
        if globs:
            all_paths = tuple(path for path in all_paths if _matches_any(path, globs))
        if not all_paths:
            return ()
        fail_counts: dict[str, int] = dict.fromkeys(all_paths, 0)
        if ctx.state is not None:
            failed = failed_scratch_for_parent(ctx.state, parent_view.snapshot_id, limit=12)
            for rec in failed:
                for path in rec.focus_paths:
                    if path in fail_counts:
                        fail_counts[path] += 1
        ranked = sorted(all_paths, key=lambda path: (fail_counts.get(path, 0), path))
        return tuple(ranked[: self.max_paths])

    def _route_finding(self, req: Mapping[str, Any], ctx: OperatorContext) -> DiagnosisReport:
        parent = req["parent"]
        parent_id = parent.snapshot_id
        module = str(req.get("module") or "harness")
        finding = dict(req.get("finding") or {})
        active_files = [str(p) for p in (req.get("active_files") or ())]
        max_attempts = effective_max_attempts(req.get("analyzer_max_attempts"), ctx, self.max_attempts)
        lens = prompt_templates.module_lens(module)
        files_md = "\n".join(f"- `{p}`" for p in active_files) if active_files else "- (none)"
        user_msg = prompt_templates.ROUTING_USER_TEMPLATE.format(
            module=module,
            finding_json=json.dumps(finding, indent=2, ensure_ascii=False)[:6000],
            active_files_list=files_md,
            boundary=lens.get("boundary", ""),
        )

        validated: dict[str, Any] | None = None
        last_error = "unparseable routing reply"
        for idx in range(max(1, max_attempts)):
            prompt = user_msg if idx == 0 else (
                user_msg + f"\n\n[FORMAT REMINDER] Prior routing failed validation ({last_error}). "
                "Return ONLY one valid <routing> JSON block."
            )
            call_name = "route" if idx == 0 else f"route-retry-{idx}"
            reply = invoke_text(ctx, call_name, prompt_templates.ROUTING_SYSTEM_PROMPT, prompt)
            raw = parse_json_object(reply, ROUTING_TAG_RE)
            try:
                decision = validate_routing_payload(raw, active_files=active_files)
            except ValueError as exc:
                last_error = str(exc)
                continue
            validated = {
                "lane": decision.lane,
                "action": decision.action,
                "target_file": decision.target_file,
                "behavioral_delta": decision.behavioral_delta,
                "causal_hypothesis": decision.causal_hypothesis,
                "rationale": decision.rationale,
                "other_module": decision.other_module,
                "dismissals": decision.dismissals,
            }
            break

        summary = (
            f"Routed finding to {validated.get('lane')}/{validated.get('action')}"
            if validated is not None
            else f"Routing invalid: {last_error}"
        )
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "route", "valid": validated is not None, "routing": validated, "error": last_error},
                ensure_ascii=False,
            ),
        )
