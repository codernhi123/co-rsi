# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Five-in-one evolution RunState and role-cropped StateView facade."""

from __future__ import annotations

import copy
import difflib
import fnmatch
import hashlib
import json
import re
import threading
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from corsi.contracts.interfaces import InvalidInsightError, StatePermissionError
from corsi.contracts.models import (
    CandidateRecord,
    DecisionSummary,
    DiffStat,
    FileChange,
    Insight,
    ScopeView,
    UnifiedDiff,
    ValScore,
)
from corsi.contracts.storage import AttemptOutcome, InsightKind, SnapshotTier
from corsi.substrate.storage._archive_storage import read_regular

_VALID_INSIGHT_KINDS = frozenset({"pitfall", "pattern", "hypothesis"})
_VAL_SCORE_ROLES = frozenset({"select", "gate", "orchestrator"})
_MAX_INSIGHT_SUMMARY_CHARS = 500
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*[\[{]", re.IGNORECASE)
_RUNSTATE_PREFIX = "runstate:"
_SLOT_STATE_PREFIX = "slot-state:"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _diff_stat_to_dict(stat: DiffStat) -> dict[str, int]:
    return {
        "files_changed": stat.files_changed,
        "lines_added": stat.lines_added,
        "lines_deleted": stat.lines_deleted,
    }


def _diff_stat_from_dict(data: Mapping[str, Any] | None) -> DiffStat:
    if not data:
        return DiffStat()
    return DiffStat(
        files_changed=int(data.get("files_changed", 0)),
        lines_added=int(data.get("lines_added", 0)),
        lines_deleted=int(data.get("lines_deleted", 0)),
    )


def _decision_to_dict(summary: DecisionSummary | None) -> dict[str, Any] | None:
    if summary is None:
        return None
    return {
        "slot": summary.slot,
        "accepted": summary.accepted,
        "action": summary.action,
        "reason": summary.reason,
    }


def _decision_from_dict(data: Mapping[str, Any] | None) -> DecisionSummary | None:
    if not data:
        return None
    return DecisionSummary(
        slot=str(data.get("slot", "")),
        accepted=bool(data.get("accepted", False)),
        action=str(data.get("action", "reject")),
        reason=str(data.get("reason", "")),
    )


def _insight_to_dict(item: Insight) -> dict[str, Any]:
    return {
        "insight_id": item.insight_id,
        "kind": item.kind,
        "scope_globs": list(item.scope_globs),
        "summary": item.summary,
        "evidence_ids": list(item.evidence_ids),
        "supersedes": list(item.supersedes),
    }


def _insight_from_dict(data: Mapping[str, Any]) -> Insight:
    return Insight(
        insight_id=str(data.get("insight_id", "")),
        kind=data.get("kind", "pitfall"),
        scope_globs=tuple(data.get("scope_globs") or ("*",)),
        summary=str(data.get("summary", "")),
        evidence_ids=tuple(data.get("evidence_ids") or ()),
        supersedes=tuple(data.get("supersedes") or ()),
    )


def _val_score_to_dict(score: ValScore) -> dict[str, Any]:
    return {
        "snapshot_id": score.snapshot_id,
        "evaluation_id": score.evaluation_id,
        "conditions_id": score.conditions_id,
        "metrics": dict(score.metrics),
        "per_task_scores": dict(score.per_task_scores),
    }


def _val_score_from_dict(data: Mapping[str, Any]) -> ValScore:
    return ValScore(
        snapshot_id=str(data.get("snapshot_id", "")),
        evaluation_id=str(data.get("evaluation_id", "")),
        conditions_id=str(data.get("conditions_id", "")),
        metrics={str(k): float(v) for k, v in (data.get("metrics") or {}).items()},
        per_task_scores={str(k): float(v) for k, v in (data.get("per_task_scores") or {}).items()},
    )


def _validate_insight_summary(summary: object) -> str:
    if not isinstance(summary, str):
        raise InvalidInsightError("Insight summary must be plain text")
    stripped = summary.strip()
    if not stripped:
        raise InvalidInsightError("Insight summary must be nonempty")
    if len(stripped) > _MAX_INSIGHT_SUMMARY_CHARS:
        raise InvalidInsightError(
            f"Insight summary exceeds {_MAX_INSIGHT_SUMMARY_CHARS} characters"
        )
    if _JSON_FENCE_RE.search(stripped):
        raise InvalidInsightError("Insight summary must not embed fenced JSON payloads")
    if stripped[0] in ("{", "["):
        try:
            parsed = json.loads(stripped)
        except ValueError:
            parsed = None
        if isinstance(parsed, (dict, list)):
            raise InvalidInsightError("Insight summary must be plain text, not serialized JSON")
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", stripped):
        try:
            parsed, _ = decoder.raw_decode(stripped, match.start())
        except ValueError:
            continue
        if isinstance(parsed, dict) and len(parsed) >= 2:
            raise InvalidInsightError("Insight summary must not embed serialized JSON objects")
    return stripped


def _matches_any_glob(focus_paths: Sequence[str], scope_globs: Sequence[str]) -> bool:
    for path in focus_paths:
        for pattern in scope_globs:
            if fnmatch.fnmatchcase(path, pattern):
                return True
    return False


def _extract_public_artifacts(item: Mapping[str, Any]) -> dict[str, str]:
    extracted: dict[str, str] = {}
    feedback = item.get("public_feedback")
    if isinstance(feedback, Mapping):
        for key, value in sorted(feedback.items()):
            extracted[str(key)] = value if isinstance(value, str) else _canonical_json(value)
    for key in ("stdout", "stderr", "error", "detail"):
        raw = item.get(key)
        if isinstance(raw, str) and raw:
            extracted.setdefault(key, raw)
    return extracted


class RoleStateView:
    """Role-cropped read-only projection of RunState injected as ``ctx.state``."""

    def __init__(self, state: RunState, role: str) -> None:
        self._state = state
        self._role = (role or "").strip().lower()

    def _project_record(self, rec: CandidateRecord) -> CandidateRecord:
        if (
            self._role not in _VAL_SCORE_ROLES
            and rec.gate_summary is not None
            and rec.gate_summary.reason
        ):
            return replace(rec, gate_summary=replace(rec.gate_summary, reason=""))
        return rec

    def record(self, snapshot_id: str) -> CandidateRecord:
        return self._project_record(self._state.record(snapshot_id))

    def records(
        self,
        *,
        tiers: tuple[SnapshotTier, ...] = ("scratch", "retained"),
        origin_parent_id: str | None = None,
        outcomes: tuple[AttemptOutcome, ...] | None = None,
        limit: int | None = None,
    ) -> tuple[CandidateRecord, ...]:
        rows = self._state.records(
            tiers=tiers,
            origin_parent_id=origin_parent_id,
            outcomes=outcomes,
            limit=limit,
        )
        return tuple(self._project_record(rec) for rec in rows)

    def seen_diff_fingerprints(self) -> frozenset[str]:
        return self._state.seen_diff_fingerprints()

    def insights(
        self,
        *,
        focus_paths: Sequence[str] = (),
        kinds: tuple[InsightKind, ...] = ("pitfall", "pattern", "hypothesis"),
        limit: int = 12,
    ) -> tuple[Insight, ...]:
        return self._state.insights(focus_paths=focus_paths, kinds=kinds, limit=limit)

    def view(self, snapshot_id: str) -> ScopeView:
        return self._state.view(snapshot_id)

    def diff(self, snapshot_id: str, *, against: str | None = None) -> UnifiedDiff:
        return self._state.diff(snapshot_id, against=against)

    def artifacts(self, evaluation_id: str, task_id: str, *, repetition: int = 0) -> Mapping[str, str]:
        return self._state.artifacts(evaluation_id, task_id, repetition=repetition)

    def train_evaluations(self, snapshot_id: str | None = None, *, limit: int = 20) -> tuple[Mapping[str, Any], ...]:
        return self._state.train_evaluations(snapshot_id, limit=limit)

    def train_report(self, evaluation_id: str) -> Mapping[str, Any] | None:
        return self._state.train_report(evaluation_id)

    def val_score(self, snapshot_id: str) -> ValScore | None:
        if self._role not in _VAL_SCORE_ROLES:
            raise StatePermissionError(
                f"Role {self._role!r} is forbidden from reading val_scores"
            )
        return self._state.val_score(snapshot_id)

    def top_retained_ids(
        self,
        limit: int = 1,
        *,
        primary_metric: str | None = None,
        direction: str = "maximize",
    ) -> tuple[str, ...]:
        if self._role not in _VAL_SCORE_ROLES:
            raise StatePermissionError(
                f"Role {self._role!r} is forbidden from reading val_scores"
            )
        return self._state.top_retained_ids(
            limit,
            primary_metric=primary_metric,
            direction=direction,
        )

    @property
    def scope_spec(self) -> Any:
        return self._state.scope_spec


class RunState:
    """Unified evolution state integrating records, val_scores, insights and slot_state.

    Persists append-only mutations under unique ``Journal`` keys and replays them
    in Archive sequence order on initialization for deterministic ``--resume``.
    """

    def __init__(self, *, archive: Any, journal: Any, snapshots: Any, scope: Any) -> None:
        self._archive = archive
        self._journal = journal
        self._snapshots = snapshots
        self._scope = scope
        self._records: dict[str, CandidateRecord] = {}
        self._val_scores: dict[str, ValScore] = {}
        self._insights: dict[str, Insight] = {}
        self._superseded_insights: set[str] = set()
        self._slot_states: dict[tuple[str, int], Any] = {}
        self._scratch_pin_owners: dict[str, str] = {}
        self._applied_keys: set[str] = set()
        self._lock = threading.RLock()
        self._replay()

    @property
    def scope_spec(self) -> Any:
        return getattr(self._scope, "spec", self._scope)

    def _replay(self) -> None:
        for row in self._archive.history():
            event = row.get("event") or {}
            if event.get("kind") != "runtime_recorded":
                continue
            key = (event.get("metadata") or {}).get("key", "")
            if not key.startswith((_RUNSTATE_PREFIX, _SLOT_STATE_PREFIX)):
                continue
            if key in self._applied_keys:
                continue
            artifacts = event.get("artifacts") or ()
            if not artifacts:
                continue
            payload = json.loads(read_regular(self._archive.directory, artifacts[0].get("path", "")))
            if key.startswith(_RUNSTATE_PREFIX):
                self._apply_event(payload)
            elif key.startswith(_SLOT_STATE_PREFIX):
                self._apply_slot_state(payload)
            self._applied_keys.add(key)

    def _commit(self, journal_key: str, payload: dict[str, Any]) -> None:
        with self._lock:
            normalized = self._journal.put(journal_key, payload)
            if journal_key in self._applied_keys:
                return
            applied = normalized if isinstance(normalized, Mapping) else payload
            if journal_key.startswith(_RUNSTATE_PREFIX):
                self._apply_event(applied)
            else:
                self._apply_slot_state(applied)
            self._applied_keys.add(journal_key)

    def _apply_slot_state(self, payload: Mapping[str, Any]) -> None:
        from corsi.substrate.execution.supervisor import decode

        slot = str(payload.get("slot", ""))
        revision = int(payload.get("revision", 0))
        if slot:
            raw_value = payload.get("value")
            self._slot_states[(slot, revision)] = decode(raw_value) if payload.get("encoded") else raw_value

    def _apply_event(self, payload: Mapping[str, Any]) -> None:
        kind = payload.get("op")
        if kind == "root":
            self._apply_root(payload)
        elif kind == "scratch":
            self._apply_scratch(payload)
        elif kind == "filter":
            self._apply_filter(payload)
        elif kind == "rollout":
            self._apply_rollout(payload)
        elif kind == "gate":
            self._apply_gate(payload)
        elif kind == "val":
            score = _val_score_from_dict(payload.get("val_score") or {})
            self._val_scores[score.snapshot_id] = score
        elif kind == "retain":
            self._apply_retain(payload)
        elif kind == "insights":
            self._apply_insights(payload)

    def _apply_root(self, payload: Mapping[str, Any]) -> None:
        snapshot_id = str(payload.get("snapshot_id", ""))
        if not snapshot_id or snapshot_id in self._records:
            return
        self._records[snapshot_id] = CandidateRecord(
            snapshot_id=snapshot_id,
            base_snapshot_id=snapshot_id,
            origin_parent_id=snapshot_id,
            step_key=str(payload.get("step_key", "root")),
            tier="retained",
            outcome="retained",
        )

    def _apply_scratch(self, payload: Mapping[str, Any]) -> None:
        snapshot_id = str(payload.get("snapshot_id", ""))
        origin_parent_id = str(payload.get("origin_parent_id", ""))
        if not snapshot_id:
            return
        if snapshot_id not in self._records:
            self._records[snapshot_id] = CandidateRecord(
                snapshot_id=snapshot_id,
                base_snapshot_id=str(payload.get("base_snapshot_id", origin_parent_id)),
                origin_parent_id=origin_parent_id,
                step_key=str(payload.get("step_key", "")),
                tier="scratch",
                outcome="in_progress",
                focus_paths=tuple(payload.get("focus_paths") or ()),
                intent=str(payload.get("intent", "")),
                diff_fingerprint=str(payload.get("diff_fingerprint", "")),
                diff_stat=_diff_stat_from_dict(payload.get("diff_stat")),
            )
            parent = self._records.get(origin_parent_id)
            if parent is not None:
                self._records[origin_parent_id] = replace(
                    parent,
                    child_scratch_count=parent.child_scratch_count + 1,
                )
        owner = str(payload.get("pin_owner", ""))
        if owner:
            self._scratch_pin_owners.setdefault(snapshot_id, owner)

    def _apply_filter(self, payload: Mapping[str, Any]) -> None:
        snapshot_id = str(payload.get("snapshot_id", ""))
        existing = self._records.get(snapshot_id)
        summary = _decision_from_dict(payload.get("summary"))
        if existing is None or summary is None:
            return
        if existing.tier == "retained":
            outcome: AttemptOutcome = existing.outcome
        else:
            outcome = existing.outcome if summary.accepted else "rejected_by_filter"
        self._records[snapshot_id] = replace(
            existing,
            filter_trail=(*existing.filter_trail, summary),
            outcome=outcome,
        )

    def _apply_rollout(self, payload: Mapping[str, Any]) -> None:
        snapshot_id = str(payload.get("snapshot_id", ""))
        existing = self._records.get(snapshot_id)
        if existing is None:
            return
        metrics = dict(existing.train_metrics)
        for key, value in (payload.get("train_metrics") or {}).items():
            metrics[str(key)] = float(value)
        task_scores = dict(existing.train_task_scores)
        for key, value in (payload.get("train_task_scores") or {}).items():
            task_scores[str(key)] = float(value)
        failed = bool(payload.get("failed", False))
        outcome: AttemptOutcome = (
            existing.outcome if (existing.tier == "retained" or not failed) else "failed_rollout"
        )
        self._records[snapshot_id] = replace(
            existing,
            train_metrics=metrics,
            train_task_scores=task_scores,
            outcome=outcome,
        )

    def _apply_gate(self, payload: Mapping[str, Any]) -> None:
        snapshot_id = str(payload.get("snapshot_id", ""))
        existing = self._records.get(snapshot_id)
        summary = _decision_from_dict(payload.get("summary"))
        if existing is None or summary is None:
            return
        if existing.tier == "retained":
            outcome: AttemptOutcome = existing.outcome
        else:
            outcome = existing.outcome if summary.accepted else "rejected_by_gate"
        self._records[snapshot_id] = replace(
            existing,
            gate_summary=summary,
            outcome=outcome,
        )

    def _apply_retain(self, payload: Mapping[str, Any]) -> None:
        snapshot_id = str(payload.get("snapshot_id", ""))
        existing = self._records.get(snapshot_id)
        if existing is None:
            return
        parents = tuple(payload.get("parents") or ())
        was_retained = existing.tier == "retained"
        self._records[snapshot_id] = replace(
            existing,
            tier="retained",
            outcome="retained",
            parents=parents,
        )
        if not was_retained:
            for parent_id in dict.fromkeys(parents):
                parent = self._records.get(parent_id)
                if parent is not None:
                    self._records[parent_id] = replace(
                        parent,
                        child_retained_count=parent.child_retained_count + 1,
                    )

    def _apply_insights(self, payload: Mapping[str, Any]) -> None:
        for row in payload.get("items") or ():
            item = _insight_from_dict(row)
            self._insights[item.insight_id] = item
            for old_id in item.supersedes:
                self._superseded_insights.add(old_id)

    def register_root(self, snapshot_id: str, *, step_key: str = "root") -> CandidateRecord:
        """Register the initial root snapshot as a retained lineage node."""
        if not snapshot_id:
            raise ValueError("Root snapshot_id must be nonempty")
        with self._lock:
            if snapshot_id not in self._records:
                self._commit(
                    f"{_RUNSTATE_PREFIX}root:{snapshot_id}",
                    {"op": "root", "snapshot_id": snapshot_id, "step_key": step_key},
                )
                pins = getattr(self._snapshots, "pins", None)
                if pins is not None:
                    pins.pin(
                        "snapshot",
                        snapshot_id,
                        reason="retained_lineage",
                        owner=f"retained:root:{snapshot_id}",
                        run_id=self._archive.run_id,
                    )
            return self._records.get(snapshot_id)  # type: ignore[return-value]

    def record_scratch(
        self,
        call_key: str,
        snapshot_id: str,
        *,
        base_snapshot_id: str,
        origin_parent_id: str,
        step_key: str,
        focus_paths: Sequence[str] = (),
        intent: str = "",
        diff_fingerprint: str = "",
        diff_stat: DiffStat | None = None,
    ) -> CandidateRecord:
        """Insert a new scratch attempt record and acquire an active_scratch pin."""
        pin_owner = f"scratch:{call_key}"
        payload = {
            "op": "scratch",
            "snapshot_id": snapshot_id,
            "base_snapshot_id": base_snapshot_id,
            "origin_parent_id": origin_parent_id,
            "step_key": step_key,
            "focus_paths": list(focus_paths),
            "intent": intent,
            "diff_fingerprint": diff_fingerprint,
            "diff_stat": _diff_stat_to_dict(diff_stat or DiffStat()),
            "pin_owner": pin_owner,
        }
        with self._lock:
            self._commit(f"{_RUNSTATE_PREFIX}scratch:{call_key}", payload)
            owner = self._scratch_pin_owners.get(snapshot_id, pin_owner)
            record = self.record(snapshot_id)
            pins = getattr(self._snapshots, "pins", None)
            if pins is not None:
                pins.pin(
                    "snapshot",
                    snapshot_id,
                    reason="active_scratch",
                    owner=owner,
                    run_id=self._archive.run_id,
                )
            return record

    def attach_filter_decision(
        self,
        call_key: str,
        snapshot_id: str,
        summary: DecisionSummary,
    ) -> CandidateRecord:
        """Append a Filter verdict to an existing CandidateRecord."""
        with self._lock:
            if snapshot_id not in self._records:
                raise KeyError(f"Unknown snapshot in RunState: {snapshot_id}")
            self._commit(
                f"{_RUNSTATE_PREFIX}filter:{call_key}",
                {
                    "op": "filter",
                    "snapshot_id": snapshot_id,
                    "summary": _decision_to_dict(summary),
                },
            )
            return self.record(snapshot_id)

    def attach_rollout_scores(
        self,
        call_key: str,
        snapshot_id: str,
        *,
        train_metrics: Mapping[str, float],
        train_task_scores: Mapping[str, float],
        failed: bool = False,
    ) -> CandidateRecord:
        """Attach exploration Train metrics and per-task scores to a CandidateRecord."""
        with self._lock:
            if snapshot_id not in self._records:
                raise KeyError(f"Unknown snapshot in RunState: {snapshot_id}")
            self._commit(
                f"{_RUNSTATE_PREFIX}rollout:{call_key}",
                {
                    "op": "rollout",
                    "snapshot_id": snapshot_id,
                    "train_metrics": {str(k): float(v) for k, v in train_metrics.items()},
                    "train_task_scores": {str(k): float(v) for k, v in train_task_scores.items()},
                    "failed": bool(failed),
                },
            )
            return self.record(snapshot_id)

    def attach_gate_decision(
        self,
        call_key: str,
        snapshot_id: str,
        summary: DecisionSummary,
    ) -> CandidateRecord:
        """Attach a compact Gate decision summary (no val per-task details)."""
        with self._lock:
            if snapshot_id not in self._records:
                raise KeyError(f"Unknown snapshot in RunState: {snapshot_id}")
            self._commit(
                f"{_RUNSTATE_PREFIX}gate:{call_key}",
                {
                    "op": "gate",
                    "snapshot_id": snapshot_id,
                    "summary": _decision_to_dict(summary),
                },
            )
            return self.record(snapshot_id)

    def record_val_score(self, call_key: str, val_score: ValScore) -> ValScore:
        """Write a validation ledger row (kernel evaluate('val') only)."""
        with self._lock:
            self._commit(
                f"{_RUNSTATE_PREFIX}val:{call_key}",
                {"op": "val", "val_score": _val_score_to_dict(val_score)},
            )
            return val_score

    def retain(
        self,
        call_key: str,
        snapshot_id: str,
        *,
        parents: Sequence[str],
        kind: str = "promoted",
        evidence_ids: Sequence[str] = (),
        reason: str = "",
    ) -> CandidateRecord:
        """Promote a scratch record to tier='retained' in-place and upgrade its pin."""
        parent_tuple = tuple(parents)
        with self._lock:
            if snapshot_id not in self._records:
                raise KeyError(f"Cannot retain unknown snapshot: {snapshot_id}")
            for parent_id in parent_tuple:
                if parent_id not in self._records:
                    raise KeyError(f"Parent snapshot not found in RunState: {parent_id}")
            self._commit(
                f"{_RUNSTATE_PREFIX}retain:{call_key}",
                {
                    "op": "retain",
                    "snapshot_id": snapshot_id,
                    "parents": list(parent_tuple),
                    "kind": kind,
                    "evidence_ids": list(evidence_ids),
                    "reason": reason,
                },
            )
            scratch_owner = self._scratch_pin_owners.get(snapshot_id, f"scratch:{snapshot_id}")
            record = self.record(snapshot_id)
            pins = getattr(self._snapshots, "pins", None)
            if pins is not None:
                pins.promote_pin(
                    "snapshot",
                    snapshot_id,
                    scratch_owner=scratch_owner,
                    retained_owner=f"retained:{call_key}",
                    run_id=self._archive.run_id,
                )
            return record

    def append_insights(
        self,
        call_key: str,
        insights: Sequence[Insight],
        *,
        writer_allowed: bool,
    ) -> tuple[Insight, ...]:
        """Validate and atomically append anonymous insights under the 4 anti-dict locks."""
        if not writer_allowed:
            raise StatePermissionError("Operator is not declared with writes_insights=True")
        validated: list[Insight] = []
        with self._lock:
            for item in insights:
                if not isinstance(item, Insight):
                    raise InvalidInsightError("Expected Insight dataclass instances")
                if item.kind not in _VALID_INSIGHT_KINDS:
                    raise InvalidInsightError(f"Unsupported Insight.kind: {item.kind!r}")
                summary = _validate_insight_summary(item.summary)
                if not item.evidence_ids:
                    raise InvalidInsightError("Insight.evidence_ids must be nonempty")
                missing = [eid for eid in item.evidence_ids if eid not in self._records]
                if missing:
                    raise InvalidInsightError(f"Insight references unknown snapshot evidence: {missing}")
                if not item.scope_globs or any(not isinstance(g, str) or not g.strip() for g in item.scope_globs):
                    raise InvalidInsightError("Insight.scope_globs must contain nonempty strings")
                if any(not isinstance(old, str) or not old.strip() for old in item.supersedes):
                    raise InvalidInsightError("Insight.supersedes must contain nonempty strings")
                canonical = _canonical_json(
                    {
                        "kind": item.kind,
                        "scope_globs": list(item.scope_globs),
                        "summary": summary,
                        "evidence_ids": list(item.evidence_ids),
                        "supersedes": list(item.supersedes),
                    }
                )
                insight_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
                validated.append(
                    Insight(
                        insight_id=insight_id,
                        kind=item.kind,
                        scope_globs=item.scope_globs,
                        summary=summary,
                        evidence_ids=item.evidence_ids,
                        supersedes=item.supersedes,
                    )
                )
            if not validated:
                return ()
            self._commit(
                f"{_RUNSTATE_PREFIX}insights:{call_key}",
                {"op": "insights", "items": [_insight_to_dict(item) for item in validated]},
            )
            return tuple(validated)

    def load_slot_state(self, slot: str, *, revision: int = 0) -> Any:
        """Read lightweight cursor state private to one operator slot and revision."""
        with self._lock:
            return copy.deepcopy(self._slot_states.get((slot, revision)))

    def save_slot_state(self, slot: str, call_key: str, value: Any, *, revision: int = 0) -> None:
        """Persist lightweight cursor state private to one operator slot and revision."""
        from corsi.substrate.execution.supervisor import encode

        if not isinstance(slot, str) or not slot.strip():
            raise ValueError("slot must be a nonempty string")
        with self._lock:
            self._commit(
                f"{_SLOT_STATE_PREFIX}{slot}:{revision}:{call_key}",
                {"slot": slot, "revision": revision, "value": encode(value), "encoded": True},
            )

    def view_for(self, role: str) -> RoleStateView:
        """Construct a role-cropped read-only StateView for an operator invocation."""
        return RoleStateView(self, role)

    def has_record(self, snapshot_id: str) -> bool:
        with self._lock:
            return snapshot_id in self._records

    def record(self, snapshot_id: str) -> CandidateRecord:
        with self._lock:
            record = self._records.get(snapshot_id)
            if record is None:
                raise KeyError(f"Snapshot not found in RunState: {snapshot_id}")
            return record

    def records(
        self,
        *,
        tiers: tuple[SnapshotTier, ...] = ("scratch", "retained"),
        origin_parent_id: str | None = None,
        outcomes: tuple[AttemptOutcome, ...] | None = None,
        limit: int | None = None,
    ) -> tuple[CandidateRecord, ...]:
        tier_set = set(tiers)
        outcome_set = set(outcomes) if outcomes is not None else None
        rows: list[CandidateRecord] = []
        with self._lock:
            for rec in self._records.values():
                if rec.tier not in tier_set:
                    continue
                if origin_parent_id is not None and rec.origin_parent_id != origin_parent_id:
                    continue
                if outcome_set is not None and rec.outcome not in outcome_set:
                    continue
                rows.append(rec)
        if limit is not None:
            if limit <= 0:
                return ()
            rows = rows[-limit:]
        return tuple(rows)

    def seen_diff_fingerprints(self) -> frozenset[str]:
        with self._lock:
            return frozenset(rec.diff_fingerprint for rec in self._records.values() if rec.diff_fingerprint)

    def insights(
        self,
        *,
        focus_paths: Sequence[str] = (),
        kinds: tuple[InsightKind, ...] = ("pitfall", "pattern", "hypothesis"),
        limit: int = 12,
    ) -> tuple[Insight, ...]:
        if limit <= 0:
            return ()
        kind_set = set(kinds)
        matches: list[Insight] = []
        with self._lock:
            items = list(reversed(list(self._insights.values())))
            superseded = set(self._superseded_insights)
        for item in items:
            if item.insight_id in superseded or item.kind not in kind_set:
                continue
            if focus_paths and not _matches_any_glob(focus_paths, item.scope_globs):
                continue
            matches.append(item)
            if len(matches) >= limit:
                break
        return tuple(matches)

    def view(self, snapshot_id: str) -> ScopeView:
        snapshot = self._snapshots.load(snapshot_id)
        return self._snapshots.view(snapshot, self._scope)

    def diff(self, snapshot_id: str, *, against: str | None = None) -> UnifiedDiff:
        base_id = against
        if base_id is None:
            with self._lock:
                rec = self._records.get(snapshot_id)
                base_id = rec.base_snapshot_id if rec is not None else snapshot_id
        before = self.view(base_id).files
        after = self.view(snapshot_id).files
        changes: list[FileChange] = []
        patch_parts: list[str] = []
        lines_added = 0
        lines_deleted = 0
        for path in sorted(before.keys() | after.keys()):
            old_bytes = before.get(path)
            new_bytes = after.get(path)
            if old_bytes == new_bytes:
                continue
            if old_bytes is None:
                changes.append(FileChange(path=path, kind="added"))
            elif new_bytes is None:
                changes.append(FileChange(path=path, kind="deleted"))
            else:
                changes.append(FileChange(path=path, kind="modified"))
            old_lines = (old_bytes or b"").decode("utf-8", "replace").splitlines(True)
            new_lines = (new_bytes or b"").decode("utf-8", "replace").splitlines(True)
            diff_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile=path, tofile=path))
            for line in diff_lines:
                if line.startswith("+") and not line.startswith("+++"):
                    lines_added += 1
                elif line.startswith("-") and not line.startswith("---"):
                    lines_deleted += 1
            patch_parts.append("".join(diff_lines))
        patch = "".join(patch_parts)
        fingerprint = hashlib.sha256(patch.encode("utf-8")).hexdigest() if patch else ""
        return UnifiedDiff(
            base_snapshot_id=base_id,
            target_snapshot_id=snapshot_id,
            files=tuple(changes),
            patch=patch,
            fingerprint=fingerprint,
            stat=DiffStat(
                files_changed=len(changes),
                lines_added=lines_added,
                lines_deleted=lines_deleted,
            ),
        )

    def artifacts(self, evaluation_id: str, task_id: str, *, repetition: int = 0) -> Mapping[str, str]:
        """Read public Train artifacts for one evaluation item (forbids val/test)."""
        from corsi.kernel.evaluation.evaluation_records import _evaluation_token

        directory = self._archive.directory / "evaluations" / _evaluation_token(self._archive.run_id, evaluation_id)
        if not directory.is_dir():
            return {}
        paths = sorted(directory.glob("*.json"), key=lambda p: int(p.stem) if p.stem.isdigit() else -1)
        if not paths:
            return {}
        relative = paths[-1].relative_to(self._archive.directory).as_posix()
        fact = json.loads(read_regular(self._archive.directory, relative))
        report = fact.get("report")
        if not isinstance(report, Mapping):
            return {}
        if report.get("split") != "train":
            raise StatePermissionError(
                f"Artifacts are restricted to train split, got {report.get('split')!r}"
            )
        for item in report.get("items") or ():
            if item.get("task_id") == task_id and int(item.get("repetition", 0)) == repetition:
                return _extract_public_artifacts(item)
        return {}

    def train_evaluations(self, snapshot_id: str | None = None, *, limit: int = 20) -> tuple[Mapping[str, Any], ...]:
        """List recent completed Train evaluation summaries (never exposes val/test)."""
        if limit <= 0:
            return ()
        eval_root = self._archive.directory / "evaluations"
        if not eval_root.is_dir():
            return ()
        rows: list[tuple[int, str, dict[str, Any]]] = []
        for entry in sorted(eval_root.iterdir()):
            if not entry.is_dir():
                continue
            paths = sorted(entry.glob("*.json"), key=lambda p: int(p.stem) if p.stem.isdigit() else -1)
            if not paths:
                continue
            relative = paths[-1].relative_to(self._archive.directory).as_posix()
            try:
                fact = json.loads(read_regular(self._archive.directory, relative))
            except (OSError, ValueError):
                continue
            report = fact.get("report")
            if not isinstance(report, Mapping) or report.get("split") != "train" or not report.get("complete"):
                continue
            if snapshot_id is not None and report.get("snapshot_id") != snapshot_id:
                continue
            eval_id = str(report.get("evaluation_id") or fact.get("evaluation_id") or entry.name)
            summary = {
                "evaluation_id": eval_id,
                "snapshot_id": str(report.get("snapshot_id", "")),
                "complete": True,
                "metrics": dict(report.get("metrics") or {}),
                "item_count": len(report.get("items") or ()),
            }
            seq_key = int(paths[-1].stem) if paths[-1].stem.isdigit() else 0
            rows.append((seq_key, eval_id, summary))
        rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return tuple(item[2] for item in rows[:limit])

    def train_report(self, evaluation_id: str) -> Mapping[str, Any] | None:
        """Read one sanitized Train-split evaluation report by ID (forbids val/test)."""
        from corsi.kernel.evaluation.evaluation_records import _evaluation_token
        from corsi.kernel.evaluation.evaluator import operator_feedback

        directory = self._archive.directory / "evaluations" / _evaluation_token(self._archive.run_id, evaluation_id)
        if not directory.is_dir():
            return None
        paths = sorted(directory.glob("*.json"), key=lambda p: int(p.stem) if p.stem.isdigit() else -1)
        if not paths:
            return None
        relative = paths[-1].relative_to(self._archive.directory).as_posix()
        fact = json.loads(read_regular(self._archive.directory, relative))
        report = fact.get("report")
        if not isinstance(report, Mapping):
            return None
        if report.get("split") != "train":
            raise StatePermissionError(
                f"Reports are restricted to train split, got {report.get('split')!r}"
            )
        payload = copy.deepcopy(dict(report))
        raw_items = payload.get("items")
        missing_calls: list[int] = []
        if not isinstance(raw_items, list):
            payload["items"] = []
        else:
            missing_calls = [
                idx for idx, item in enumerate(raw_items) if isinstance(item, dict) and "calls" not in item
            ]
            for idx in missing_calls:
                raw_items[idx]["calls"] = []
        sanitized = operator_feedback(payload)
        if sanitized is None:
            return None
        for idx in missing_calls:
            sanitized["items"][idx].pop("calls", None)
        return sanitized

    def val_score(self, snapshot_id: str) -> ValScore | None:
        with self._lock:
            return self._val_scores.get(snapshot_id)

    def top_retained_ids(
        self,
        limit: int = 1,
        *,
        primary_metric: str | None = None,
        direction: str = "maximize",
    ) -> tuple[str, ...]:
        """Return retained snapshot IDs ordered by validation score then train score."""
        if limit <= 0:
            return ()
        if direction not in ("maximize", "minimize"):
            raise ValueError(f"Unknown optimization direction: {direction!r}")
        sign = 1.0 if direction == "maximize" else -1.0
        with self._lock:
            retained = [rec for rec in self._records.values() if rec.tier == "retained"]
            val_scores = dict(self._val_scores)

        def _sort_key(pair: tuple[int, CandidateRecord]) -> tuple[int, float, int]:
            idx, rec = pair
            score_row = val_scores.get(rec.snapshot_id)
            if score_row is not None and score_row.metrics:
                metric_val = (
                    score_row.metrics.get(primary_metric)
                    if primary_metric is not None
                    else next(iter(score_row.metrics.values()))
                )
                if metric_val is not None:
                    return (2, sign * float(metric_val), idx)
            if rec.train_metrics:
                metric_val = (
                    rec.train_metrics.get(primary_metric)
                    if primary_metric is not None
                    else next(iter(rec.train_metrics.values()))
                )
                if metric_val is not None:
                    return (1, sign * float(metric_val), idx)
            return (0, 0.0, idx)

        ranked = sorted(enumerate(retained), key=_sort_key, reverse=True)
        return tuple(rec.snapshot_id for _, rec in ranked[:limit])
