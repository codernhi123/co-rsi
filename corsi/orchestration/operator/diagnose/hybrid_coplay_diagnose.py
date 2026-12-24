# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Train-only diagnostic attribution with false-kill masking for official / self / hybrid RSI."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import OperatorConfigurationError
from corsi.kernel.evaluation.coplay import (
    CoPlayCandidateEval,
    OnlineMetaCalibrator,
    diagnose_trajectory,
    filter_train_attribution,
)

_COVERAGE_GAP_MSG = (
    "Official failure despite passing public checks. Compare the requested outcome with "
    "actual tool results. Identify the first unresolved step or missing evidence."
)


def _is_unit_pass(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and float(val) >= 1.0 - 1e-9


def _extract_public_checks(item: dict[str, Any]) -> list[dict[str, Any]]:
    pub = item.get("public_feedback")
    raw = pub.get("checks") if isinstance(pub, dict) else None
    checks = raw.get("checks") if isinstance(raw, dict) else raw
    return [c for c in checks if isinstance(c, dict)] if isinstance(checks, list) else []


_TOOL_CONTENT_CAP = 1200
_TOOL_INDEX_CAP = 520
_PRIMARY_HEADING_RE = re.compile(
    r"^(?:#\s+\S|\d+[.)]\s+\S|(?:Title|Document)\s*:\s*\S|\[(?:Doc|Document|Result|Hit)\b[^\]]*\])"
)
_SECONDARY_HEADING_RE = re.compile(r"^(?:#{2,4}\s+\S|Section\s*:\s*\S|\[Section\b[^\]]*\])")


def _is_compact_scalar(val: Any, *, max_str: int = 120) -> bool:
    if val is None or isinstance(val, (bool, int, float)):
        return True
    return isinstance(val, str) and len(val) <= max_str


def _is_compact_state_field(val: Any) -> bool:
    if _is_compact_scalar(val):
        return True
    if not isinstance(val, list) or not all(_is_compact_scalar(x, max_str=32) for x in val):
        return False
    return len(json.dumps(val, ensure_ascii=False, separators=(",", ":"))) <= 450


def _preview_bulk_value(val: Any, budget: int) -> str:
    if budget <= 0:
        return "..."
    raw = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False, separators=(",", ":"))
    return raw if len(raw) <= budget else raw[: max(0, budget - 3)] + "..."


def _summarize_json_mapping(obj: dict[str, Any], cap: int) -> str | None:
    state_keys = {k for k, v in obj.items() if _is_compact_state_field(v)}
    bulk_keys = [k for k in obj if k not in state_keys]
    if not state_keys or not bulk_keys:
        return None
    state_only = {k: v for k, v in obj.items() if k in state_keys}
    state_dumped = json.dumps(state_only, ensure_ascii=False, separators=(",", ":"))
    if len(state_dumped) >= cap - 24:
        return state_dumped if len(state_dumped) <= cap else None
    avail = max(0, cap - len(state_dumped) - 16 * len(bulk_keys))
    per_bulk = avail // len(bulk_keys)
    for scale in (1.0, 0.75, 0.5, 0.25, 0.1, 0.0):
        b_cap = int(per_bulk * scale)
        merged = {k: (v if k in state_keys else _preview_bulk_value(v, b_cap)) for k, v in obj.items()}
        dumped = json.dumps(merged, ensure_ascii=False, separators=(",", ":"))
        if len(dumped) <= cap:
            return dumped
    return state_dumped


def _summarize_tool_content(content: str) -> str:
    if len(content) <= _TOOL_CONTENT_CAP:
        return content
    if content.lstrip().startswith("{"):
        try:
            parsed = json.loads(content)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            compact = _summarize_json_mapping(parsed, _TOOL_CONTENT_CAP)
            if compact is not None:
                return compact
    stripped = [ln.strip() for ln in content.splitlines()]
    primary = [ln[:96] for ln in stripped if _PRIMARY_HEADING_RE.match(ln)]
    headings = (
        primary
        if len(primary) >= 2
        else [ln[:96] for ln in stripped if _PRIMARY_HEADING_RE.match(ln) or _SECONDARY_HEADING_RE.match(ln)]
    )
    if len(headings) < 2:
        return content[:_TOOL_CONTENT_CAP]
    tag = "[Sections]"
    lines = [tag]
    used = len(tag) + 5
    for h in headings:
        if used + len(h) + 1 > _TOOL_INDEX_CAP:
            break
        lines.append(h)
        used += len(h) + 1
    prefix = "\n".join(lines) + "\n---\n"
    return prefix + content[: _TOOL_CONTENT_CAP - len(prefix)]


def _format_single_event(ev: dict[str, Any]) -> dict[str, Any]:
    item: dict[str, Any] = {}
    role, tool = ev.get("role"), ev.get("tool")
    if role:
        item["role"] = str(role)
    if tool:
        item["tool"] = str(tool)
    tc = ev.get("tool_calls")
    if isinstance(tc, list):
        item["tool_calls"] = tc
    content = ev.get("content")
    if isinstance(content, str) and content:
        item["content"] = _summarize_tool_content(content) if (role == "tool" or tool) else content[:450]
    err = ev.get("error") or ev.get("stderr")
    if isinstance(err, str) and err:
        item["error"] = err[:300]
    if ev.get("is_error") is True:
        item["is_error"] = True
    return item


def _parse_call_args(tc: dict[str, Any]) -> dict[str, Any]:
    args = tc.get("arguments")
    if isinstance(args, str) and args.strip().startswith("{"):
        try:
            args = json.loads(args)
        except ValueError:
            return {}
    return args if isinstance(args, dict) else {}


def _event_call_features(ev: dict[str, Any]) -> tuple[set[tuple[str, ...]], set[str]]:
    sigs: set[tuple[str, ...]] = set()
    idents: set[str] = set()
    for tc in ev.get("tool_calls") or ():
        name = str(tc.get("name") or "") if isinstance(tc, dict) else ""
        if name:
            ids = sorted(v for v in _parse_call_args(tc).values() if isinstance(v, str) and v.isidentifier())
            sigs.add((name, *ids))
            idents.update(ids)
    if not sigs and ev.get("tool"):
        sigs.add((str(ev.get("tool")),))
    return sigs, idents


def _partition_units(events: list[dict[str, Any]]) -> list[list[int]]:
    units: list[list[int]] = []
    prev_ids: set[str] = set()
    idx, total = 0, len(events)
    while idx < total:
        ev = events[idx]
        if ev.get("role") != "tool" and (ev.get("tool_calls") or ev.get("tool")):
            nxt = idx + 1
            while nxt < total and events[nxt].get("role") == "tool":
                nxt += 1
            unit = list(range(idx, nxt))
            _, cur_ids = _event_call_features(ev)
            if units and (prev_ids & cur_ids) and len(units[-1]) + len(unit) <= 6:
                units[-1].extend(unit)
                prev_ids |= cur_ids
            else:
                units.append(unit)
                prev_ids = cur_ids
            idx = nxt
        else:
            units.append([idx])
            prev_ids = set()
            idx += 1
    return units


def _fits_budget(units: list[list[int]], unit_ids: set[int], budget: int) -> bool:
    indices = [i for k in sorted(unit_ids) for i in units[k]]
    gaps = sum(1 for a, b in zip(indices, indices[1:], strict=False) if b > a + 1)
    return len(indices) + gaps <= budget


def _unit_sigs(events: list[dict[str, Any]], unit: list[int]) -> set[tuple[str, ...]]:
    return {sig for i in unit for sig in _event_call_features(events[i])[0]}


def _select_middle_unit_ids(
    events: list[dict[str, Any]],
    units: list[list[int]],
    head_u: int,
    stop_u: int,
    target_entries: int,
) -> set[int]:
    if stop_u <= head_u:
        return set()
    seen: set[tuple[str, ...]] = set()
    for u in units[:head_u]:
        seen |= _unit_sigs(events, u)
    ranked: list[tuple[tuple[bool, int], int]] = []
    for u_idx in range(head_u, stop_u):
        unit = units[u_idx]
        has_err = any(bool(events[i].get("is_error") or events[i].get("error")) for i in unit)
        sigs = _unit_sigs(events, unit)
        novel = (len(unit) > 1 or bool(sigs)) and bool(sigs - seen)
        if novel:
            seen |= sigs
        if has_err or novel:
            ranked.append(((not has_err, unit[0]), u_idx))
    base_u = set(range(head_u)) | set(range(stop_u, len(units)))
    chosen_u: set[int] = set()
    for _, u_idx in sorted(ranked, key=lambda x: x[0]):
        if _fits_budget(units, base_u | chosen_u | {u_idx}, target_entries):
            chosen_u.add(u_idx)
    return chosen_u


def _format_trajectory_excerpt(
    events: list[dict[str, Any]],
    *,
    max_events: int = 28,
    head_events: int = 4,
) -> list[dict[str, Any]]:
    valid = [(ev, fmt) for ev, fmt in ((e, _format_single_event(e)) for e in events) if fmt]
    if len(valid) <= max_events:
        return [fmt for _, fmt in valid]
    raw_events = [ev for ev, _ in valid]
    units = _partition_units(raw_events)
    target_entries = max_events + 1
    head_cap = min(max(1, head_events), max(1, max_events // 4))
    head_u = head_cnt = 0
    while head_u < len(units) and (head_u == 0 or head_cnt + len(units[head_u]) <= head_cap):
        head_cnt += len(units[head_u])
        head_u += 1
    stop_u, tail_cnt = len(units), 0
    while stop_u > head_u and tail_cnt < 2:
        stop_u -= 1
        tail_cnt += len(units[stop_u])
    chosen_u = set(range(head_u)) | _select_middle_unit_ids(raw_events, units, head_u, stop_u, target_entries)
    for u_idx in range(len(units) - 1, head_u - 1, -1):
        if u_idx not in chosen_u and _fits_budget(units, chosen_u | {u_idx}, target_entries):
            chosen_u.add(u_idx)
    excerpt: list[dict[str, Any]] = []
    prev = -1
    for idx in (i for k in sorted(chosen_u) for i in units[k]):
        if prev >= 0 and idx > prev + 1:
            excerpt.append({"role": "system", "omitted_events": idx - prev - 1})
        excerpt.append(valid[idx][1])
        prev = idx
    return excerpt


def _extract_execute_events(item: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    for call in reversed(list(item.get("calls") or ())):
        if not isinstance(call, dict) or call.get("stage") != "execute":
            continue
        res = call.get("result") or {}
        if not isinstance(res, dict):
            continue
        trace = res.get("trace")
        events = [e for e in trace if isinstance(e, dict)] if isinstance(trace, list) else []
        out_val = res.get("output")
        out_dict = (
            {k: v for k, v in out_val.items() if k != "components"}
            if isinstance(out_val, dict)
            else {"raw_output": res.get("answer", out_val)}
        )
        return events, out_dict
    return [], {}


def _partition_public_checks(
    pub_checks: list[dict[str, Any]],
    mech_set: set[str],
) -> tuple[dict[str, int], dict[str, str], dict[str, int], dict[str, str], dict[str, str]]:
    hard_res: dict[str, int] = {}
    hard_rec: dict[str, str] = {}
    mech_res: dict[str, int] = {}
    mech_rec: dict[str, str] = {}
    indecisive: dict[str, str] = {}
    for chk in pub_checks:
        cid = str(chk.get("criterion_id") or "")
        if not cid:
            continue
        chk_status = str(chk.get("status") or "unknown")
        reason = str(chk.get("reason") or "")
        if chk_status not in ("pass", "fail"):
            indecisive[cid] = reason or f"indecisive check status: {chk_status}"
        elif cid in mech_set:
            mech_res[cid], mech_rec[cid] = int(chk_status == "pass"), reason
        else:
            hard_res[cid], hard_rec[cid] = int(chk_status == "pass"), reason
    return hard_res, hard_rec, mech_res, mech_rec, indecisive


class HybridCoPlayDiagnoser(DiagnoseOperator):
    """Build grounded Train attribution for `official`, `self`, or `hybrid` scoring modes."""

    retry_safe = True

    def __init__(
        self,
        mode: str = "hybrid",
        mechanism_check_ids: list[str] | tuple[str, ...] = (),
        lessons_log_path: str | None = None,
        include_coverage_gap: bool = True,
    ) -> None:
        if mode not in ("official", "self", "hybrid"):
            raise OperatorConfigurationError(f"Unsupported diagnose mode: {mode!r}")
        if not isinstance(mechanism_check_ids, (list, tuple)) or any(
            not isinstance(x, str) or not x for x in mechanism_check_ids
        ):
            raise OperatorConfigurationError("mechanism_check_ids must be a list of strings")
        if lessons_log_path is not None and (not isinstance(lessons_log_path, str) or not lessons_log_path.strip()):
            raise OperatorConfigurationError("lessons_log_path must be a nonempty string or None")
        if not isinstance(include_coverage_gap, bool):
            raise OperatorConfigurationError("include_coverage_gap must be a boolean")
        self.mode = mode
        self.mechanism_check_ids = tuple(mechanism_check_ids)
        self.lessons_log_path = lessons_log_path
        self.include_coverage_gap = include_coverage_gap

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields

        opts = fields(
            config,
            {
                "mode": "hybrid",
                "mechanism_check_ids": [],
                "lessons_log_path": None,
                "include_coverage_gap": True,
            },
        )
        raw_path = opts.get("lessons_log_path")
        if isinstance(raw_path, str) and raw_path.strip():
            root = Path.cwd() if base_dir is None else Path(base_dir)
            opts["lessons_log_path"] = str((root / raw_path).resolve())
        cls(**opts)
        return opts

    def diagnose(self, parent, rollout, ctx):
        if rollout.get("split") != "train" or rollout.get("snapshot_id") != parent.snapshot_id:
            raise ValueError("Diagnosis requires the selected parent's Train feedback")

        primary_metric = (ctx.config or {}).get("primary_metric", "native_pass")
        mech_set = set(self.mechanism_check_ids)
        calibrator = OnlineMetaCalibrator(lessons_log_path=self.lessons_log_path)
        diagnosed_items: list[dict[str, Any]] = []
        false_kill_records: list[dict[str, Any]] = []

        for item in rollout.get("items") or ():
            if not isinstance(item, dict):
                continue
            tid = str(item.get("task_id") or "")
            status = str(item.get("status") or "unknown")
            scores = item.get("scores") or {}
            events, exec_out = _extract_execute_events(item)
            traj_diag = diagnose_trajectory(status=status, events=events, error_message=str(item.get("reason") or ""))
            item_ok = status in ("graded", "completed")

            if self.mode == "official":
                off_score = scores.get("native_pass", scores.get(primary_metric))
                diagnosed_items.append(
                    {
                        "task_id": tid,
                        "status": status,
                        "official_score": off_score,
                        "execution_summary": exec_out,
                        "trajectory_excerpt": []
                        if (item_ok and _is_unit_pass(off_score))
                        else _format_trajectory_excerpt(events),
                    }
                )
                continue

            hard_res, hard_rec, mech_res, mech_rec, indecisive = _partition_public_checks(
                _extract_public_checks(item), mech_set
            )
            raw_nat = scores.get("native_pass", scores.get(primary_metric)) if self.mode == "hybrid" else None
            off_pass = (
                int(_is_unit_pass(raw_nat))
                if (isinstance(raw_nat, (int, float)) and not isinstance(raw_nat, bool))
                else None
            )

            all_pub_res = {**hard_res, **mech_res}
            raw_coverage_gap = False
            if self.mode == "hybrid" and off_pass is not None:
                obs = calibrator.observe(tid, official_pass=off_pass, hard_results=hard_res, receipts=hard_rec)
                all_pub_passed = bool(all_pub_res) and all(bool(v) for v in all_pub_res.values())
                raw_coverage_gap = (not bool(off_pass)) and all_pub_passed and not indecisive
                false_kill_records.extend(
                    {"task_id": tid, "check_id": cid, "receipt": hard_rec.get(cid, "")}
                    for cid in (obs.get("newly_quarantined") or ())
                )
            coverage_gap = raw_coverage_gap and self.include_coverage_gap

            filtered = filter_train_attribution(
                CoPlayCandidateEval(tid, off_pass, hard_res, hard_rec, mech_res, mech_rec, trajectory=traj_diag)
            )
            active_failed = filtered.get("active_failed_receipts") or {}
            mech_hints = filtered.get("mechanism_improvement_hints") or {}
            all_checks_clean = item_ok and bool(all_pub_res) and not bool(active_failed or mech_hints or indecisive)
            thin_prior_masked_gap = (
                self.mode == "hybrid" and not self.include_coverage_gap and raw_coverage_gap and all_checks_clean
            )
            if self.mode == "hybrid":
                if thin_prior_masked_gap:
                    needs_excerpt = False
                else:
                    needs_excerpt = (
                        not item_ok
                        or not bool(filtered.get("official_passed"))
                        or bool(active_failed or mech_hints or indecisive)
                    )
            else:
                self_ok = _is_unit_pass(scores.get("quality_lower_bound", scores.get("required_pass")))
                needs_excerpt = not item_ok or not self_ok or bool(active_failed or mech_hints or indecisive)

            entry: dict[str, Any] = {
                "task_id": tid,
                "status": status,
                "failed_public_checks": active_failed,
                "mechanism_improvement_hints": mech_hints,
                "self_healed_tool_hints": [h.recovery_summary for h in (filtered.get("skill_hints") or ())],
                "waste_burden": traj_diag.waste_burden,
                "execution_summary": {} if thin_prior_masked_gap else exec_out,
                "trajectory_excerpt": _format_trajectory_excerpt(events) if needs_excerpt else [],
            }
            if indecisive:
                entry["indecisive_public_checks"] = indecisive
            if self.mode == "hybrid":
                if thin_prior_masked_gap:
                    entry["process_checks_passed"] = True
                else:
                    entry["official_passed"] = bool(filtered.get("official_passed"))
                entry["suppressed_false_kill_checks"] = filtered.get("false_kill_checks") or []
                if coverage_gap:
                    entry["coverage_gap"] = _COVERAGE_GAP_MSG
            else:
                entry["self_supervised_score"] = scores.get("quality_lower_bound")
            diagnosed_items.append(entry)

        if false_kill_records and getattr(ctx, "record", None) is not None:
            ctx.record("false-kill-lessons", {"lessons": false_kill_records})

        payload = {
            "mode": self.mode,
            "snapshot_id": parent.snapshot_id,
            "evaluation_id": rollout.get("evaluation_id"),
            "items": diagnosed_items,
            "false_kill_count": len(false_kill_records),
            "false_kill_lessons": false_kill_records,
        }
        return DiagnosisReport(parent.snapshot_id, json.dumps(payload, ensure_ascii=False, sort_keys=True))
