# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent MomentumTracker for SkillAdam optimization memory.

Clean-room implementation faithful to upstream ``skilladam/core/momentum.py``:
  - Tracks recurring problems with stable labels, status (open/resolved), and evidence.
  - Records attempts with ``problem_addressed`` and ``gate_accepted`` tags.
  - Supports all 6 upstream actions: ``report_problem``, ``resolve_problem``,
    ``reopen_problem``, ``record_attempt``, ``report_disobedience``, and
    ``set_examples_state``, plus failure type taxonomy history.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class AttemptRecord:
    """One attempted patch linked to a tracked problem."""

    iteration: int
    approach: str
    problem_addressed: bool = True
    gate_accepted: bool | None = None


@dataclass
class DisobedienceEvent:
    """Trajectory-level violations where the agent ignored an accepted skill entry."""

    iteration: int
    violations: list[str] = field(default_factory=list)


@dataclass
class ProblemEntry:
    """One recurring behavioral problem tracked across SkillAdam iterations."""

    label: str
    description: str
    evidence: str = ""
    status: str = "open"
    resolve_evidence: str = ""
    attempts: list[AttemptRecord] = field(default_factory=list)
    disobedience_events: list[DisobedienceEvent] = field(default_factory=list)
    has_concrete_examples_added: bool = False
    examples_state_evidence: str = ""
    examples_state_iteration: int = -1
    failure_type: str = ""
    failure_type_source: str = ""
    inherited_from_iteration: bool = False
    failure_type_history: list[dict[str, Any]] = field(default_factory=list)


def _normalize_label(label: Any) -> str:
    cleaned = str(label or "").strip().lower()
    if not cleaned:
        raise ValueError("label must be nonempty")
    return cleaned


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "yes", "1")


def _yes_no(value: bool) -> str:
    return "yes" if value else "no"


def _gate_tag(accepted: bool | None) -> str:
    if accepted is True:
        return "accepted"
    if accepted is False:
        return "rejected"
    return "pending"


class MomentumTracker:
    """Maintain recurring problems, attempts, disobedience events, and example states."""

    SCHEMA_VERSION = 1

    def __init__(self) -> None:
        self.problems: dict[str, ProblemEntry] = {}
        self._current_iteration: int = 0
        self._current_attempts: list[AttemptRecord] = []

    def set_iteration(self, iteration: int) -> None:
        self._current_iteration = max(0, int(iteration))
        self._current_attempts = []

    def _find(self, label: Any) -> ProblemEntry | None:
        try:
            key = _normalize_label(label)
        except ValueError:
            return None
        return self.problems.get(key)

    def _update_failure_type(self, entry: ProblemEntry, *, failure_type: str, inherited: bool) -> None:
        cleaned = failure_type.strip()
        if not cleaned:
            return
        source = "iteration" if inherited else "momentum_self"
        if cleaned == entry.failure_type and source == entry.failure_type_source:
            return
        entry.failure_type = cleaned
        entry.failure_type_source = source
        entry.inherited_from_iteration = bool(inherited)
        entry.failure_type_history.append(
            {"iteration": self._current_iteration, "type": cleaned, "source": source}
        )

    def _report_problem(
        self,
        *,
        label: str,
        description: str,
        evidence: str = "",
        failure_type: str = "",
        inherited_from_iteration: bool = False,
    ) -> str:
        key = _normalize_label(label)
        desc = str(description or "").strip()
        ev = str(evidence or "").strip()
        existing = self.problems.get(key)
        if existing is not None:
            if desc:
                existing.description = desc
            if ev:
                existing.evidence = ev
            if existing.status == "resolved":
                existing.status = "open"
                existing.resolve_evidence = ""
            self._update_failure_type(
                existing, failure_type=str(failure_type or ""), inherited=_as_bool(inherited_from_iteration)
            )
            return f"updated:{key}"

        entry = ProblemEntry(label=key, description=desc or key, evidence=ev)
        self._update_failure_type(
            entry, failure_type=str(failure_type or ""), inherited=_as_bool(inherited_from_iteration)
        )
        self.problems[key] = entry
        return f"added:{key}"

    def _resolve_problem(self, *, label: str, evidence: str = "") -> str:
        entry = self._find(label)
        if entry is None:
            key = _normalize_label(label)
            entry = ProblemEntry(label=key, description=key, status="resolved", resolve_evidence=str(evidence or ""))
            self.problems[key] = entry
            return f"resolved_new:{key}"
        entry.status = "resolved"
        entry.resolve_evidence = str(evidence or "").strip()
        return f"resolved:{entry.label}"

    def _reopen_problem(self, *, label: str, evidence: str = "") -> str:
        entry = self._find(label)
        if entry is None:
            return "not_found"
        entry.status = "open"
        if str(evidence or "").strip():
            entry.evidence = str(evidence).strip()
        entry.resolve_evidence = ""
        return f"reopened:{entry.label}"

    def _record_attempt(
        self,
        *,
        label: str,
        approach: str,
        problem_addressed: Any = True,
    ) -> str:
        entry = self._find(label)
        if entry is None:
            key = _normalize_label(label)
            entry = ProblemEntry(label=key, description=key)
            self.problems[key] = entry
        text = str(approach or "").strip()
        if not text:
            return "empty_approach"
        rec = AttemptRecord(
            iteration=self._current_iteration,
            approach=text,
            problem_addressed=_as_bool(problem_addressed),
        )
        entry.attempts.append(rec)
        self._current_attempts.append(rec)
        return f"recorded_attempt:{entry.label}"

    def _report_disobedience(self, *, label: str, violations: Sequence[str] | str) -> str:
        entry = self._find(label)
        if entry is None:
            return "not_found"
        items = [violations] if isinstance(violations, str) else list(violations or ())
        cleaned = [str(item).strip() for item in items if str(item).strip()]
        if not cleaned:
            return "empty_violations"
        existing = next(
            (ev for ev in entry.disobedience_events if ev.iteration == self._current_iteration),
            None,
        )
        if existing is None:
            entry.disobedience_events.append(DisobedienceEvent(iteration=self._current_iteration, violations=cleaned))
        else:
            existing.violations = cleaned
        return f"disobedience:{entry.label}"

    def _set_examples_state(self, *, label: str, examples_present: Any, evidence: str = "") -> str:
        entry = self._find(label)
        if entry is None:
            return "not_found"
        entry.has_concrete_examples_added = _as_bool(examples_present)
        entry.examples_state_evidence = str(evidence or "").strip()
        entry.examples_state_iteration = self._current_iteration
        return f"examples_state:{entry.label}"

    def apply_action(self, action: Mapping[str, Any]) -> str:
        """Apply one structured momentum action or legacy flat update row."""
        tool = str(action.get("action") or action.get("tool") or "").strip().lower()
        args = action.get("arguments") if isinstance(action.get("arguments"), Mapping) else action

        if tool == "report_problem":
            return self._report_problem(
                label=str(args.get("label") or ""),
                description=str(args.get("description") or ""),
                evidence=str(args.get("evidence") or ""),
                failure_type=str(args.get("failure_type") or ""),
                inherited_from_iteration=_as_bool(args.get("inherited_from_iteration", False)),
            )
        if tool == "resolve_problem":
            return self._resolve_problem(label=str(args.get("label") or ""), evidence=str(args.get("evidence") or ""))
        if tool == "reopen_problem":
            return self._reopen_problem(label=str(args.get("label") or ""), evidence=str(args.get("evidence") or ""))
        if tool == "record_attempt":
            return self._record_attempt(
                label=str(args.get("label") or ""),
                approach=str(args.get("approach") or ""),
                problem_addressed=args.get("problem_addressed", True),
            )
        if tool == "report_disobedience":
            return self._report_disobedience(
                label=str(args.get("label") or ""),
                violations=args.get("violations") or (),
            )
        if tool == "set_examples_state":
            return self._set_examples_state(
                label=str(args.get("label") or ""),
                examples_present=args.get("examples_present", False),
                evidence=str(args.get("evidence") or ""),
            )

        # Graceful compatibility for flat rows: {"label", "description", "evidence", "status", "approach"}.
        label = args.get("label")
        if not isinstance(label, str) or not label.strip():
            return "ignored"
        status = str(args.get("status") or "").strip().lower()
        if status == "resolved":
            self._resolve_problem(label=label, evidence=str(args.get("evidence") or ""))
        else:
            self._report_problem(
                label=label,
                description=str(args.get("description") or label),
                evidence=str(args.get("evidence") or ""),
                failure_type=str(args.get("failure_type") or ""),
            )
        approach = str(args.get("approach") or "").strip()
        if approach:
            self._record_attempt(
                label=label,
                approach=approach,
                problem_addressed=args.get("problem_addressed", True),
            )
        return f"legacy:{_normalize_label(label)}"

    def fill_gate_result(self, accepted: bool) -> None:
        """Attach the iteration gate verdict to all attempts recorded in this step."""
        for rec in self._current_attempts:
            rec.gate_accepted = bool(accepted)

    def render_memory(self) -> str:
        """Render concise Optimization Memory Markdown for the Iteration Agent."""
        resolved = [item for item in self.problems.values() if item.status == "resolved"]
        open_items = [item for item in self.problems.values() if item.status == "open"]

        lines = ["## Optimization Memory", "", "### Resolved"]
        lines.extend([f"- **{item.label}**: {item.description}" for item in resolved] or ["(none)"])
        lines.extend(["", "### Open"])
        if not open_items:
            lines.append("(none)")
        for item in open_items:
            type_tag = f" ({item.failure_type})" if item.failure_type else ""
            lines.append(f"- **{item.label}**{type_tag}: {item.description}")
            for att in item.attempts:
                gate = _gate_tag(att.gate_accepted)
                lines.append(
                    f"  - iter_{att.iteration}: {att.approach} "
                    f"[addressed={_yes_no(att.problem_addressed)}, gate={gate}]"
                )
            if item.disobedience_events:
                latest = item.disobedience_events[-1]
                examples_note = (
                    "concrete examples present"
                    if item.has_concrete_examples_added
                    else "NO concrete examples attached yet — consider adding concrete (good, bad) example pairs"
                )
                lines.append(
                    f"  - disobedience (iter_{latest.iteration}): {', '.join(latest.violations[:4])} "
                    f"[{examples_note}]"
                )
        return "\n".join(lines)

    def render_for_agent_input(self) -> str:
        """Render structured current state for the Momentum Update Agent."""
        if not self.problems:
            return "No problems tracked yet."
        lines: list[str] = []
        for entry in self.problems.values():
            type_tag = f" [type={entry.failure_type}]" if entry.failure_type else ""
            lines.append(f"[{entry.status.upper()}] {entry.label}{type_tag}: {entry.description}")
            for att in entry.attempts:
                gate = _gate_tag(att.gate_accepted)
                lines.append(
                    f"  iter_{att.iteration}: {att.approach} "
                    f"[addressed={_yes_no(att.problem_addressed)}, gate={gate}]"
                )
            if entry.disobedience_events:
                latest = entry.disobedience_events[-1]
                lines.append(
                    f"  disobedience@iter_{latest.iteration}: {latest.violations}; "
                    f"examples_present={_yes_no(entry.has_concrete_examples_added)}"
                )
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.SCHEMA_VERSION,
            "current_iteration": self._current_iteration,
            "problems": {key: asdict(entry) for key, entry in self.problems.items()},
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> MomentumTracker:
        tracker = cls()
        if not isinstance(payload, Mapping) or not payload:
            return tracker

        if payload.get("schema_version") == cls.SCHEMA_VERSION and isinstance(payload.get("problems"), Mapping):
            tracker._current_iteration = int(payload.get("current_iteration", 0))
            for key, raw in payload["problems"].items():
                if not isinstance(raw, Mapping):
                    continue
                data = dict(raw)
                attempts = [
                    AttemptRecord(
                        iteration=int(item.get("iteration", item.get("step", 0))),
                        approach=str(item.get("approach") or ""),
                        problem_addressed=bool(item.get("problem_addressed", True)),
                        gate_accepted=item.get("gate_accepted", item.get("accepted")),
                    )
                    for item in (data.pop("attempts", None) or ())
                    if isinstance(item, Mapping)
                ]
                events = [
                    DisobedienceEvent(
                        iteration=int(ev.get("iteration", 0)),
                        violations=[str(v) for v in (ev.get("violations") or ())],
                    )
                    for ev in (data.pop("disobedience_events", None) or ())
                    if isinstance(ev, Mapping)
                ]
                tracker.problems[str(key)] = ProblemEntry(
                    label=str(data.get("label") or key),
                    description=str(data.get("description") or key),
                    evidence=str(data.get("evidence") or ""),
                    status=str(data.get("status") or "open"),
                    resolve_evidence=str(data.get("resolve_evidence") or ""),
                    attempts=attempts,
                    disobedience_events=events,
                    has_concrete_examples_added=bool(data.get("has_concrete_examples_added", False)),
                    examples_state_evidence=str(data.get("examples_state_evidence") or ""),
                    examples_state_iteration=int(data.get("examples_state_iteration", -1)),
                    failure_type=str(data.get("failure_type") or ""),
                    failure_type_source=str(data.get("failure_type_source") or ""),
                    inherited_from_iteration=bool(data.get("inherited_from_iteration", False)),
                    failure_type_history=list(data.get("failure_type_history") or ()),
                )
            return tracker

        # Legacy flat dictionary compatibility: {label: {"status": ..., "attempts": [...]}}.
        for key, raw in payload.items():
            if not isinstance(raw, Mapping):
                continue
            attempts = [
                AttemptRecord(
                    iteration=int(item.get("step", item.get("iteration", 0))),
                    approach=str(item.get("approach") or ""),
                    problem_addressed=bool(item.get("problem_addressed", True)),
                    gate_accepted=item.get("accepted", item.get("gate_accepted")),
                )
                for item in (raw.get("attempts") or ())
                if isinstance(item, Mapping)
            ]
            tracker.problems[str(key)] = ProblemEntry(
                label=str(key),
                description=str(raw.get("description") or key),
                evidence=str(raw.get("evidence") or ""),
                status=str(raw.get("status") or "open"),
                attempts=attempts,
            )
        return tracker
