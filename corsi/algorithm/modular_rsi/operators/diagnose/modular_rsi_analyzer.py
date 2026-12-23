# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI Analyzer DiagnoseOperator: contrast, efficiency, routing, clustering, review, merge, integration."""

from __future__ import annotations

import json
import re
from typing import Any

from corsi.algorithm.modular_rsi import prompt_templates
from corsi.algorithm.modular_rsi.state import (
    PARSE_FAILED,
    PARSE_OK,
    PARSE_SALVAGED,
    validate_routing_payload,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer

_CONTRAST_TAG_RE = re.compile(r"<contrast_finding>\s*(.*?)\s*</contrast_finding>", re.DOTALL | re.IGNORECASE)
_ROUTING_TAG_RE = re.compile(r"<routing>\s*(.*?)\s*</routing>", re.DOTALL | re.IGNORECASE)
_REVIEW_TAG_RE = re.compile(r"<review_verdict\b([^>]*)/?>", re.DOTALL | re.IGNORECASE)
_ATTR_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"([^"]*)"')
_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$", re.MULTILINE)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_FIELD_ANCHOR_RE = re.compile(r'(?:^|[{,\n])\s*"([A-Za-z_][A-Za-z0-9_]*)"\s*:', re.MULTILINE)
_FINDING_FIELDS: frozenset[str] = frozenset(
    {
        "task",
        "is_culprit",
        "locked_module",
        "divergence",
        "would_change_outcome",
        "fixable_now",
        "suggested_change",
        "other_module",
        "gap",
    }
)
_ECHO_MARKERS: tuple[str, ...] = ("<true | false>", "<accept | reject>", "<none | proposal | implementation>")


def _is_placeholder_echo(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    lowered = value.strip().lower()
    if not lowered:
        return False
    if lowered in _ECHO_MARKERS:
        return True
    return "|" in lowered and lowered.startswith("<") and lowered.endswith(">")


def _strip_fences(raw: str) -> str:
    return _FENCE_RE.sub("", raw.strip()).strip()


def _extract_tagged_block(text: str, pattern: re.Pattern[str]) -> str | None:
    matches = pattern.findall(text)
    if not matches:
        return None
    return _strip_fences(matches[-1])


def _decode_first_object(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    pos = text.find("{")
    if pos == -1:
        return None
    try:
        obj, _ = decoder.raw_decode(text, pos)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _repair_json_syntax(text: str) -> str:
    """Fix trailing commas and literal newlines inside double-quoted segments."""
    cleaned = _TRAILING_COMMA_RE.sub(r"\1", text.strip())
    out: list[str] = []
    in_string = False
    escaped = False
    for ch in cleaned:
        if in_string:
            if escaped:
                out.append(ch)
                escaped = False
            elif ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == '"':
                out.append(ch)
                in_string = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            else:
                out.append(ch)
        else:
            if ch == '"':
                in_string = True
            out.append(ch)
    return "".join(out)


def _decode_field_fragment(fragment: str) -> Any:
    """Decode one recovered field value fragment via stdlib JSONDecoder with string fallback."""
    piece = fragment.strip().rstrip(",").strip()
    if not piece:
        return ""
    decoder = json.JSONDecoder()
    try:
        val, end_idx = decoder.raw_decode(piece)
    except json.JSONDecodeError:
        val = None
        end_idx = 0
    else:
        tail = piece[end_idx:].strip()
        if not tail or tail in (",", "}", "},"):
            return val

    low = piece.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low == "null":
        return None
    if piece.startswith('"'):
        inner = piece[1:]
        if inner.endswith('"'):
            inner = inner[:-1]
        return inner.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\\\", "\\")
    return piece


def _recover_finding_fields(text: str) -> dict[str, Any] | None:
    """Recover known contrast-finding fields from malformed JSON using schema anchors."""
    anchors = [match for match in _FIELD_ANCHOR_RE.finditer(text) if match.group(1) in _FINDING_FIELDS]
    if not anchors:
        return None
    recovered: dict[str, Any] = {}
    for idx, match in enumerate(anchors):
        field_name = match.group(1)
        if field_name in recovered:
            continue
        val_start = match.end()
        if idx + 1 < len(anchors):
            next_start = anchors[idx + 1].start()
            raw_fragment = text[val_start:next_start]
        else:
            tail = text[val_start:].rstrip()
            if tail.endswith("}"):
                tail = tail[:-1]
            raw_fragment = tail
        recovered[field_name] = _decode_field_fragment(raw_fragment)
    return recovered if isinstance(recovered.get("is_culprit"), bool) else None


def parse_finding_json(raw_text: str) -> tuple[dict[str, Any] | None, str]:
    """Parse <contrast_finding> (or raw JSON) with clean-room syntax repair and field recovery."""
    tagged = _extract_tagged_block(raw_text, _CONTRAST_TAG_RE)
    candidate = tagged if tagged is not None else _strip_fences(raw_text)
    if not candidate:
        return None, PARSE_FAILED

    try:
        parsed = json.loads(candidate)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("is_culprit"), bool):
        return parsed, PARSE_OK

    decoded = _decode_first_object(candidate)
    if isinstance(decoded, dict) and isinstance(decoded.get("is_culprit"), bool):
        return decoded, PARSE_OK

    repaired_obj = _decode_first_object(_repair_json_syntax(candidate))
    if isinstance(repaired_obj, dict) and isinstance(repaired_obj.get("is_culprit"), bool):
        return repaired_obj, PARSE_SALVAGED

    recovered = _recover_finding_fields(candidate)
    if recovered is not None:
        return recovered, PARSE_SALVAGED
    return None, PARSE_FAILED


def _parse_json_object(raw_text: str, tag_re: re.Pattern[str] | None = None) -> dict[str, Any] | None:
    candidate = _extract_tagged_block(raw_text, tag_re) if tag_re is not None else None
    if candidate is None:
        candidate = _strip_fences(raw_text)
    if not candidate:
        return None
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end > start:
        stop = end + 1
        try:
            parsed = json.loads(candidate[start:stop])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return None
    return None


def parse_review_verdict(raw_text: str) -> dict[str, str] | None:
    """Parse and validate a review verdict from either JSON or <review_verdict .../> XML tag."""
    payload = _parse_json_object(raw_text)
    if payload is None:
        match = _REVIEW_TAG_RE.search(raw_text or "")
        if match is not None:
            attrs = dict(_ATTR_RE.findall(match.group(1)))
            if attrs:
                payload = attrs
    if not isinstance(payload, dict):
        return None
    decision = str(payload.get("decision") or "").strip().lower()
    reject_class = str(payload.get("reject_class") or "").strip().lower()
    reason = str(payload.get("reason") or "").strip()
    repair_brief = str(payload.get("repair_brief") or "").strip()

    if decision not in ("accept", "reject"):
        return None
    if not reason:
        return None
    if decision == "accept":
        if reject_class not in ("", "none"):
            return None
        return {"decision": "accept", "reject_class": "none", "reason": reason, "repair_brief": ""}
    if reject_class not in ("proposal", "implementation"):
        return None
    return {
        "decision": "reject",
        "reject_class": reject_class,
        "reason": reason,
        "repair_brief": repair_brief,
    }


def _format_text_files(files_map: dict[str, str], max_chars: int) -> str:
    sections: list[str] = []
    used = 0
    for path, content in sorted(files_map.items()):
        block = f"### {path}\n```\n{content}\n```"
        remaining = max_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n...[truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections) if sections else "(no UTF-8 module files)"


def _format_visible_files(parent, max_chars: int, *, allowed_paths: list[str] | None = None) -> str:
    allowed_set = set(allowed_paths) if allowed_paths else None
    decoded: dict[str, str] = {}
    for path, raw in sorted(parent.files.items()):
        if allowed_set is not None and path not in allowed_set:
            continue
        try:
            decoded[path] = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return _format_text_files(decoded, max_chars)


def _invoke_text(ctx, name: str, system_prompt: str, user_message: str) -> str:
    if ctx.record is None or (ctx.model is None and ctx.ask is None):
        raise ValueError("Managed model and artifact capabilities are required")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    ctx.record(f"{name}-input", {"messages": messages})
    if ctx.model is not None:
        output, _ = invoke_worker(
            ctx,
            f"{name}-response",
            messages=messages,
            error_artifact=f"{name}-error",
        )
        return str(output)
    raw = ctx.ask(f"{system_prompt}\n\n{user_message}")
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    ctx.record(f"{name}-response", {"content": text})
    return text


class ModularRSIAnalyzer(DiagnoseOperator):
    """Multi-mode managed DiagnoseOperator for ModularRSI."""

    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(max_evidence_chars=24000, max_attempts=3))
        integer(result["max_evidence_chars"], "max_evidence_chars", 500)
        integer(result["max_attempts"], "max_attempts", 1)
        return result

    def __init__(self, max_evidence_chars: int = 24000, max_attempts: int = 3) -> None:
        self.max_evidence_chars = max_evidence_chars
        self.max_attempts = max_attempts

    def diagnose(self, parent, rollout, ctx) -> DiagnosisReport:
        meta = dict(ctx.inputs) if getattr(ctx, "inputs", None) else {}
        mode = str(meta.get("modular_rsi_mode") or "contrast").strip().lower()
        max_attempts = int(meta.get("analyzer_max_attempts", self.max_attempts))

        if mode == "efficiency":
            return self._run_efficiency(parent, meta, ctx, max_attempts)
        if mode == "route":
            return self._run_route(parent.snapshot_id, meta, ctx, max_attempts)
        if mode == "cluster_same":
            return self._run_cluster_same(parent.snapshot_id, meta, ctx, max_attempts)
        if mode == "diff_review":
            return self._run_diff_review(parent.snapshot_id, meta, ctx, max_attempts)
        if mode == "integration_analyze":
            return self._run_integration_analyze(parent.snapshot_id, meta, ctx, max_attempts)
        if mode == "merge_analyze":
            return self._run_merge_analyze(parent, meta, ctx, max_attempts)
        return self._run_contrast(parent, meta, ctx, max_attempts)

    def _run_contrast(self, parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        module = str(meta.get("module") or "harness")
        task_id = str(meta.get("task_id") or "")
        bucket = str(meta.get("bucket") or "mixed")
        contrast_source = str(meta.get("contrast_source") or "none")
        pass_block = str(meta.get("pass_block") or "(no passing roll available; perform single-sided diagnosis)")
        fail_block = str(meta.get("fail_block") or "(no failure summary)")
        pass_origin = " (from Trajectory Memory)" if contrast_source == "trajectory_memory" else ""
        evidence_budget = self._effective_evidence_chars(meta)
        module_files = _format_visible_files(
            parent,
            max(1000, evidence_budget // 2),
            allowed_paths=list(meta.get("module_files") or ()),
        )
        lens = prompt_templates.module_lens(module)
        user_msg = prompt_templates.CONTRAST_USER_TEMPLATE.format(
            module=module,
            scope=lens.get("scope", ""),
            boundary=lens.get("boundary", ""),
            yardstick=lens.get("yardstick", ""),
            probes=lens.get("probes", ""),
            module_files=module_files,
            task_id=task_id,
            bucket=bucket,
            contrast_source=contrast_source,
            pass_origin=pass_origin,
            pass_block=pass_block,
            fail_block=fail_block,
        )

        parsed: dict[str, Any] | None = None
        status = PARSE_FAILED
        last_reply = ""
        for idx in range(max(1, max_attempts)):
            prompt = user_msg if idx == 0 else (
                user_msg + "\n\n[FORMAT REMINDER] Return ONLY one valid <contrast_finding> JSON block."
            )
            call_name = "contrast" if idx == 0 else f"contrast-retry-{idx}"
            last_reply = _invoke_text(ctx, call_name, prompt_templates.CONTRAST_SYSTEM_PROMPT, prompt)
            parsed, status = parse_finding_json(last_reply)
            if parsed is not None:
                break

        if parsed is None:
            finding = {
                "task": task_id,
                "is_culprit": False,
                "locked_module": module,
                "fixable_now": False,
                "divergence": "",
                "would_change_outcome": "",
                "suggested_change": "",
                "other_module": "",
                "parse_status": PARSE_FAILED,
                "note": "contrast finding block unparseable",
            }
        else:
            finding = {
                "task": str(parsed.get("task") or task_id),
                "is_culprit": bool(parsed.get("is_culprit", False)),
                "locked_module": str(parsed.get("locked_module") or module),
                "fixable_now": bool(parsed.get("fixable_now", parsed.get("is_culprit", False))),
                "divergence": str(parsed.get("divergence") or "").strip(),
                "would_change_outcome": str(parsed.get("would_change_outcome") or "").strip(),
                "suggested_change": str(parsed.get("suggested_change") or "").strip(),
                "other_module": str(parsed.get("other_module") or "").strip(),
                "parse_status": status,
            }

        summary = f"Contrastive diagnosis for {module}/{task_id}: is_culprit={finding.get('is_culprit')}"
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "contrast", "finding": finding, "raw_reply": last_reply[:2000]},
                ensure_ascii=False,
            ),
        )

    def _run_efficiency(self, parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        module = str(meta.get("module") or "harness")
        task_id = str(meta.get("task_id") or "")
        roll_block = str(meta.get("roll_block") or "")
        evidence_budget = self._effective_evidence_chars(meta)
        module_files = _format_visible_files(
            parent,
            max(1000, evidence_budget // 2),
            allowed_paths=list(meta.get("module_files") or ()),
        )
        lens = prompt_templates.module_lens(module)
        user_msg = prompt_templates.EFFICIENCY_USER_TEMPLATE.format(
            module=module,
            scope=lens.get("scope", ""),
            boundary=lens.get("boundary", ""),
            module_files=module_files,
            task_id=task_id,
            roll_block=roll_block,
        )

        parsed: dict[str, Any] | None = None
        status = PARSE_FAILED
        last_reply = ""
        for idx in range(max(1, max_attempts)):
            prompt = user_msg if idx == 0 else (
                user_msg + "\n\n[FORMAT REMINDER] Return ONLY one valid <contrast_finding> JSON block."
            )
            call_name = "efficiency" if idx == 0 else f"efficiency-retry-{idx}"
            last_reply = _invoke_text(ctx, call_name, prompt_templates.EFFICIENCY_SYSTEM_PROMPT, prompt)
            parsed, status = parse_finding_json(last_reply)
            if parsed is not None:
                break

        if parsed is None:
            finding = {
                "task": task_id,
                "is_culprit": False,
                "locked_module": module,
                "fixable_now": False,
                "divergence": "",
                "would_change_outcome": "",
                "suggested_change": "",
                "other_module": "",
                "parse_status": PARSE_FAILED,
            }
        else:
            finding = {
                "task": str(parsed.get("task") or task_id),
                "is_culprit": bool(parsed.get("is_culprit", False)),
                "locked_module": str(parsed.get("locked_module") or module),
                "fixable_now": bool(parsed.get("fixable_now", parsed.get("is_culprit", False))),
                "divergence": str(parsed.get("divergence") or "").strip(),
                "would_change_outcome": str(parsed.get("would_change_outcome") or parsed.get("gap") or "").strip(),
                "suggested_change": str(parsed.get("suggested_change") or "").strip(),
                "other_module": str(parsed.get("other_module") or "").strip(),
                "parse_status": status,
            }

        summary = f"Efficiency diagnosis for {module}/{task_id}: is_culprit={finding.get('is_culprit')}"
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "efficiency", "finding": finding, "raw_reply": last_reply[:2000]},
                ensure_ascii=False,
            ),
        )

    @staticmethod
    def _run_route(parent_id: str, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        module = str(meta.get("module") or "harness")
        finding = dict(meta.get("finding") or {})
        active_files = [str(p) for p in (meta.get("active_files") or ())]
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
            reply = _invoke_text(ctx, call_name, prompt_templates.ROUTING_SYSTEM_PROMPT, prompt)
            raw = _parse_json_object(reply, _ROUTING_TAG_RE)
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

    @staticmethod
    def _run_cluster_same(parent_id: str, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        module = str(meta.get("module") or "harness")
        user_msg = prompt_templates.CLUSTER_SAME_USER_TEMPLATE.format(
            module=module,
            delta=str(meta.get("delta") or ""),
            hypothesis=str(meta.get("hypothesis") or ""),
            proposal_id=str(meta.get("proposal_id") or ""),
            p_delta=str(meta.get("p_delta") or ""),
            p_hypothesis=str(meta.get("p_hypothesis") or ""),
        )
        same: bool | None = None
        reason = ""
        for idx in range(max(1, max_attempts)):
            call_name = "cluster-same" if idx == 0 else f"cluster-same-retry-{idx}"
            reply = _invoke_text(ctx, call_name, prompt_templates.CLUSTER_SAME_SYSTEM_PROMPT, user_msg)
            parsed = _parse_json_object(reply)
            if isinstance(parsed, dict) and isinstance(parsed.get("same"), bool):
                same = bool(parsed.get("same"))
                reason = str(parsed.get("reason") or "").strip()
                break
            upper = reply.strip().upper()
            if upper.startswith("YES"):
                same = True
                reason = reply.strip()[:300]
                break
            if upper.startswith("NO"):
                same = False
                reason = reply.strip()[:300]
                break

        summary = f"Cluster comparison against {meta.get('proposal_id')}: same={same}"
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            plan=json.dumps({"mode": "cluster_same", "same": same, "reason": reason}, ensure_ascii=False),
        )

    @staticmethod
    def _run_diff_review(parent_id: str, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        module = str(meta.get("module") or "harness")
        intent = str(meta.get("intent") or "(no stated intent)")
        diff_text = str(meta.get("diff_text") or "(empty diff)")
        trajectories = str(meta.get("reward_blind_trajectories") or "(none)")
        user_msg = prompt_templates.DIFF_REVIEW_USER_TEMPLATE.format(
            module=module,
            intent=intent,
            diff_text=diff_text,
            trajectory_summaries=trajectories,
        )
        verdict: dict[str, str] | None = None
        for idx in range(max(1, max_attempts)):
            prompt = user_msg if idx == 0 else (
                user_msg
                + "\n\n[FORMAT REMINDER] Return ONLY valid JSON with decision, "
                "reject_class, reason, repair_brief."
            )
            call_name = "diff-review" if idx == 0 else f"diff-review-retry-{idx}"
            reply = _invoke_text(ctx, call_name, prompt_templates.DIFF_REVIEW_SYSTEM_PROMPT, prompt)
            verdict = parse_review_verdict(reply)
            if verdict is not None:
                break

        summary = (
            f"Diff review for {module}: {verdict.get('decision')} ({verdict.get('reject_class')})"
            if verdict is not None
            else f"Diff review for {module}: skipped (parse failure)"
        )
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "diff_review", "parsed": verdict is not None, "verdict": verdict},
                ensure_ascii=False,
            ),
        )

    @staticmethod
    def _run_integration_analyze(parent_id: str, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        user_msg = prompt_templates.INTEGRATION_ANALYZE_USER_TEMPLATE.format(
            module_diffs=str(meta.get("module_diffs") or "(none)"),
            trajectories=str(meta.get("trajectories") or "(none)"),
        )
        parsed: dict[str, Any] | None = None
        for idx in range(max(1, max_attempts)):
            call_name = "integration-analyze" if idx == 0 else f"integration-analyze-retry-{idx}"
            reply = _invoke_text(ctx, call_name, prompt_templates.INTEGRATION_ANALYZE_SYSTEM_PROMPT, user_msg)
            parsed = _parse_json_object(reply)
            if parsed is not None:
                break
        if parsed is None:
            parsed = {
                "has_conflict": False,
                "addressed": "",
                "interaction": "",
                "new_capability": "no",
                "repair_plan": "",
            }
        raw_new_cap = str(parsed.get("new_capability") or "no").strip().lower()
        forbids_new_cap = raw_new_cap != "no"
        repair_plan = str(parsed.get("repair_plan") or "").strip()
        plan_valid = bool(repair_plan) and not _is_placeholder_echo(repair_plan)
        has_conflict = bool(parsed.get("has_conflict", False)) and plan_valid and not forbids_new_cap
        summary = f"Cross-module integration analysis: has_conflict={has_conflict}"
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            plan=json.dumps(
                {
                    "mode": "integration_analyze",
                    "has_conflict": has_conflict,
                    "addressed": str(parsed.get("addressed") or "").strip(),
                    "interaction": str(parsed.get("interaction") or "").strip(),
                    "new_capability": raw_new_cap or "no",
                    "repair_plan": "" if forbids_new_cap else repair_plan,
                },
                ensure_ascii=False,
            ),
        )

    def _effective_evidence_chars(self, meta: dict[str, Any]) -> int:
        raw = meta.get("max_evidence_chars")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 500:
            return raw
        return self.max_evidence_chars

    def _run_merge_analyze(self, parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        module = str(meta.get("module") or "harness")
        evidence_budget = self._effective_evidence_chars(meta)
        override_files = meta.get("current_module_files")
        if isinstance(override_files, dict) and override_files:
            module_files = _format_text_files(
                {str(k): str(v) for k, v in override_files.items()},
                max(1000, evidence_budget // 2),
            )
        else:
            module_files = _format_visible_files(
                parent,
                max(1000, evidence_budget // 2),
                allowed_paths=list(meta.get("module_files") or ()),
            )
        user_msg = prompt_templates.FUNCTION_MERGE_ANALYZE_USER_TEMPLATE.format(
            module=module,
            module_files=module_files,
            diff_text=str(meta.get("diff_text") or "(none)"),
        )
        parsed: dict[str, Any] | None = None
        for idx in range(max(1, max_attempts)):
            call_name = "merge-analyze" if idx == 0 else f"merge-analyze-retry-{idx}"
            reply = _invoke_text(ctx, call_name, prompt_templates.FUNCTION_MERGE_ANALYZE_SYSTEM_PROMPT, user_msg)
            parsed = _parse_json_object(reply)
            if parsed is not None:
                break
        merge_plan = str((parsed or {}).get("merge_plan") or "").strip()
        plan_valid = bool(merge_plan) and not _is_placeholder_echo(merge_plan)
        needs_merge = bool(parsed and parsed.get("needs_merge") is True and plan_valid)
        summary = f"Function merge audit for {module}: needs_merge={needs_merge}"
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "merge_analyze", "needs_merge": needs_merge, "merge_plan": merge_plan},
                ensure_ascii=False,
            ),
        )
