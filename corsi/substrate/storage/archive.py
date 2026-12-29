# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Single-writer, append-only facts with idempotency and explicit tail repair (S_04).

The kernel owns the sole writer. This object's lock serializes local callers; it
does not coordinate multiple processes. Queries never infer process liveness or
choose parents. Artifact producers must finish and redact their outputs first.
"""

from __future__ import annotations

import base64
import copy
import json
import math
import os
import re
import sys
import threading
import uuid
from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from corsi.contracts.models import AttemptStatus, Stage
from corsi.contracts.records import (
    ArchiveEvent,
    ArchiveRecord,
    ArtifactRef,
    EvaluationRef,
    SnapshotRef,
)
from corsi.substrate.storage._archive_storage import (
    artifact_digest,
    checked_path,
    durable_publish,
    encode_json,
    ensure_directory,
    open_regular,
    publish_chunks,
    read_regular,
    redact,
    sync_directory,
)
from corsi.substrate.storage.snapshot_store import SnapshotError, SnapshotStore


class ArchiveError(RuntimeError):
    """Archive storage or integrity failure."""


class EventValidationError(ArchiveError):
    """Complete JSON does not satisfy the event contract or references."""


class RecordConflict(ArchiveError):
    """A record identifier already belongs to different structured content."""


class ArchivePaused(ArchiveError):
    """Append/query is suspended until explicit reload or tail repair succeeds."""


class ArchiveCorruption(ArchiveError):
    def __init__(self, offset: int, tail: bool) -> None:
        self.offset = offset
        self.tail = tail
        super().__init__(f"Invalid JSON {'tail' if tail else 'middle record'} at byte {offset}")


@dataclass
class _Index:
    records: list[ArchiveRecord] = field(default_factory=list)
    ids: dict[str, ArchiveRecord] = field(default_factory=dict)
    evaluations: dict[str, ArchiveRecord] = field(default_factory=dict)
    attempts: dict[str, list[ArchiveRecord]] = field(default_factory=dict)

    def add(self, record: ArchiveRecord) -> None:
        self.records.append(record)
        event = record["event"]
        self.ids[event["record_id"]] = record
        if event["kind"] == "evaluation_recorded":
            self.evaluations[event["evaluation_id"]] = record
        if "attempt_id" in event:
            self.attempts.setdefault(event["attempt_id"], []).append(record)


_COMMON = {"record_id", "run_id", "occurred_at", "kind"}
_DETAILS = {
    "reason",
    "artifacts",
    "metrics",
    "usage",
    "metadata",
    "schema_version",
    "source",
    "observed_at",
    "call_id",
    "execution_id",
    "trace_id",
    "span_id",
    "parent_span_id",
}
_VALID_OP_KINDS = ("compute", "edit", "rollout", "evaluate", "retain")
_FIELDS = {
    "experience_recorded": ({"attempt_id", "experience", "artifacts"}, set()),
    "runtime_recorded": ({"artifacts", "metadata"}, set()),
    "checkpoint_committed": ({"artifacts", "metadata"}, set()),
    "checkpoint_imported": ({"metadata"}, set()),
    "call_result": ({"call_id", "attempt_id", "status", "artifacts"}, {"failure_kind"}),
    "usage_recorded": ({"artifacts"}, set()),
    "recovery_recorded": ({"action"}, {"attempt_id"}),
    "snapshot_recorded": ({"snapshot"}, {"attempt_id", "generation"}),
    "version_promoted": ({"snapshot"}, set()),
    "version_activated": ({"snapshot"}, set()),
    "attempt_started": ({"attempt_id"}, {"parent"}),
    "stage_result": (
        {"attempt_id", "stage", "status"},
        {"parent", "candidate", "evaluation_refs", "failure_kind", "op_kind", "slot"},
    ),
    "op_result": (
        {"attempt_id", "op_kind", "slot", "status"},
        {"parent", "candidate", "evaluation_refs", "failure_kind"},
    ),
    "evaluation_recorded": (
        {"evaluation_id", "snapshot", "purpose", "conditions", "artifacts"},
        {"attempt_id"},
    ),
    "attempt_finished": (
        {"attempt_id", "status", "reason"},
        {"stage", "parent", "candidate", "evaluation_refs", "failure_kind", "search_decision"},
    ),
    "corrupted_record": ({"raw", "reason"}, set()),
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise EventValidationError(message)


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        _require(key not in result, f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise EventValidationError(f"Nonfinite JSON number: {value}")


def _reference(value: object, identifier: str) -> None:
    _require(
        isinstance(value, dict) and set(value) == {"run_id", identifier},
        f"Invalid {identifier} reference",
    )
    _require(all(_text(item) for item in value.values()), f"Empty {identifier} reference")


class Archive:
    def __init__(
        self,
        directory: Path,
        run_id: str,
        *,
        snapshots: Mapping[str, SnapshotStore] | None = None,
        related: Mapping[str, Archive] | None = None,
        secrets: tuple[str, ...] = (),
        read_only: bool = False,
    ) -> None:
        _require(_text(run_id), "run_id must be a nonempty string")
        self.directory = Path(directory)
        self.run_id = run_id
        self.path = self.directory / "archive.jsonl"
        self._snapshots = dict(snapshots or {})
        self._related = dict(related or {})
        self._secrets = tuple(secrets)
        self._lock = threading.RLock()
        self._index: _Index | None = None
        self._paused = False
        self._data = b""
        self.read_only = read_only
        self.tail_offset = None
        if read_only:
            if not self.directory.is_dir():
                raise FileNotFoundError(self.directory)
        else:
            ensure_directory(self.directory)

    def _snapshot(self, reference: SnapshotRef):
        _reference(reference, "snapshot_id")
        store = self._snapshots.get(reference["run_id"])
        _require(store is not None, f"Snapshot run is unavailable: {reference['run_id']}")
        try:
            return store.load(reference["snapshot_id"])
        except (SnapshotError, OSError, ValueError) as exc:
            raise EventValidationError(f"Snapshot reference is not ready: {reference}") from exc

    def load_snapshot(self, reference: SnapshotRef):
        return self._snapshot(reference)

    def _evaluation(self, reference: EvaluationRef, index: _Index) -> ArchiveRecord:
        _reference(reference, "evaluation_id")
        if reference["run_id"] == self.run_id:
            source = self
            record = index.evaluations.get(reference["evaluation_id"])
        else:
            source = self._related.get(reference["run_id"])
            _require(
                source is not None and source.run_id == reference["run_id"],
                "Evaluation run is unavailable",
            )
            record = source.evaluation(reference["evaluation_id"])
        _require(record is not None, f"Evaluation reference is not ready: {reference}")
        source.validate_artifacts(record["event"]["artifacts"])
        return record

    def validate_artifacts(self, artifacts: object) -> None:
        """Check committed artifact references against the archive files."""
        _require(isinstance(artifacts, list), "artifacts must be a list")
        for artifact in artifacts:
            _require(
                isinstance(artifact, dict) and set(artifact) == {"path", "sha256"},
                "Invalid artifact reference",
            )
            _require(
                _text(artifact["sha256"]) and re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"]) is not None,
                "Invalid artifact digest",
            )
            _require(
                artifact["path"] != "archive.jsonl",
                "Archive cannot reference itself as an artifact",
            )
            try:
                actual = artifact_digest(self.directory, artifact["path"])
            except (OSError, ValueError, TypeError) as exc:
                raise EventValidationError(f"Artifact is not ready: {artifact['path']}") from exc
            _require(actual == artifact["sha256"], f"Artifact content changed: {artifact['path']}")

    def _validate(self, event: object, index: _Index, *, internal: bool = False) -> None:
        _require(isinstance(event, dict), "Event must be an object")
        kind = event.get("kind")
        _require(isinstance(kind, str) and kind in _FIELDS, "Invalid event kind")
        required, optional = _FIELDS[kind]
        _require(_COMMON | required <= event.keys(), f"Missing fields for {kind}")
        _require(
            event.keys() <= _COMMON | required | optional | _DETAILS,
            f"Unexpected fields for {kind}",
        )
        _require(event["run_id"] == self.run_id, "Event belongs to a different run")
        _require(_text(event["record_id"]), "record_id must be nonempty")
        try:
            moment = datetime.fromisoformat(event["occurred_at"])
            _require(moment.utcoffset() is not None, "Event time must include a timezone")
        except (TypeError, ValueError) as exc:
            raise EventValidationError("Invalid event time") from exc
        if "schema_version" in event:
            _require(
                type(event["schema_version"]) is int and event["schema_version"] == 1,
                "Unsupported event schema_version",
            )
        if "observed_at" in event:
            try:
                observed = datetime.fromisoformat(event["observed_at"])
                _require(observed.utcoffset() is not None, "Observed time must include a timezone")
            except (TypeError, ValueError) as exc:
                raise EventValidationError("Invalid observed time") from exc
        for key in (
            "reason",
            "attempt_id",
            "evaluation_id",
            "source",
            "call_id",
            "execution_id",
            "trace_id",
            "span_id",
            "parent_span_id",
        ):
            if key in event:
                _require(_text(event[key]), f"{key} must be a nonempty string")
        for key in ("metrics", "usage"):
            if key in event:
                _require(isinstance(event[key], dict), f"{key} must be a numeric summary")
                for value in event[key].values():
                    _require(
                        value is None or type(value) is int or (isinstance(value, float) and math.isfinite(value)),
                        f"Invalid {key} value",
                    )
                    if key == "usage" and value is not None:
                        _require(value >= 0, "Usage cannot be negative")
        if "metadata" in event:
            _require(isinstance(event["metadata"], dict), "metadata must be an object")
        if "artifacts" in event:
            self.validate_artifacts(event["artifacts"])
        if "stage" in event:
            _require(event["stage"] in tuple(Stage), "Invalid stage")
        if "op_kind" in event:
            _require(event["op_kind"] in _VALID_OP_KINDS, "Invalid op_kind")
        if "slot" in event:
            _require(_text(event["slot"]), "slot must be a nonempty string")
        if "failure_kind" in event:
            _require(
                event.get("status") == "failed" and event["failure_kind"] in ("operator", "infrastructure"),
                "Invalid failure classification",
            )
        if event.get("status") == "failed":
            _require(
                "failure_kind" in event and _text(event.get("reason")),
                "Failures require a reason and failure_kind",
            )
        if kind == "recovery_recorded":
            _require(event["action"] in ("reused", "reconciled"), "Invalid recovery action")
        self._validate_references(event, index)
        if kind == "corrupted_record":
            self._validate_corrupted(event, internal=internal)
            return
        self._validate_attempt(event, index)
        if kind in ("stage_result", "op_result", "call_result"):
            _require(
                event["status"]
                in (
                    ("completed", "failed")
                    if kind == "call_result"
                    else ("completed", "accepted", "rejected", "failed")
                ),
                "Invalid stage result status",
            )
        if kind == "evaluation_recorded":
            self._validate_evaluation_event(event, index)
        if kind == "attempt_finished":
            self._validate_terminal(event, index)
        if kind == "experience_recorded":
            experience = event["experience"]
            _require(isinstance(experience, dict), "Invalid experience")
            _require(
                experience.get("run_id") == self.run_id and experience.get("attempt_id") == event["attempt_id"],
                "Experience identity mismatch",
            )
            _require(
                _text(experience.get("summary")) and len(experience["summary"]) <= 1000,
                "Invalid experience summary",
            )
            terminal = next(
                (
                    r["event"]
                    for r in index.attempts.get(event["attempt_id"], [])
                    if r["event"]["kind"] == "attempt_finished"
                ),
                None,
            )
            _require(
                terminal is not None and experience.get("status") == terminal["status"],
                "Experience requires a matching terminal",
            )

    def _validate_references(self, event: ArchiveEvent, index: _Index) -> None:
        for key in ("snapshot", "parent", "candidate"):
            if key in event:
                self._snapshot(event[key])
        if "generation" in event:
            self._validate_generation(event, index)
        if event["kind"] == "checkpoint_committed":
            metadata = event["metadata"]
            round_number = metadata.get("completed_round")
            _require(
                type(round_number) is int
                and round_number > 0
                and metadata.get("checkpoint_id") == f"round:{round_number}"
                and _text(metadata.get("method"))
                and len(event["artifacts"]) == 1,
                "Invalid checkpoint commit reference",
            )
        if event["kind"] == "checkpoint_imported":
            metadata = event["metadata"]
            population, current = metadata.get("population"), metadata.get("current_version")
            _require(
                isinstance(population, list)
                and isinstance(metadata.get("branched_from"), dict)
                and (current is None or _text(current)),
                "Invalid checkpoint import reference",
            )
            for snapshot_id in population:
                self._snapshot(dict(run_id=self.run_id, snapshot_id=snapshot_id))
            if current is not None:
                self._snapshot(dict(run_id=self.run_id, snapshot_id=current))
        if "candidate" in event and "parent" in event:
            candidate, parent = self._snapshot(event["candidate"]), self._snapshot(event["parent"])
            _require(
                candidate.parent_id == parent.snapshot_id and candidate.root_id == parent.root_id,
                "Candidate does not descend from the referenced parent",
            )
        if "evaluation_refs" in event:
            _require(isinstance(event["evaluation_refs"], list), "evaluation_refs must be a list")
            for reference in event["evaluation_refs"]:
                evaluation = self._evaluation(reference, index)["event"]
                _require(
                    evaluation["purpose"] != "test",
                    "Test evaluations cannot enter attempt/operator facts",
                )
                versions = [event[key] for key in ("parent", "candidate") if key in event]
                if versions:
                    _require(evaluation["snapshot"] in versions, "Evaluation references another version")

    def validate_generation(self, *, attempt_id, snapshot, generation):
        """Preflight the references before freezing a generation event."""
        self._validate_generation(dict(attempt_id=attempt_id, snapshot=snapshot, generation=generation), self._ready())

    def _validate_generation(self, event, index):
        from corsi.substrate.storage.evaluation_evidence import manual_evaluation_key

        generation = event["generation"]
        _require(
            "attempt_id" in event
            and isinstance(generation, dict)
            and set(generation) == {"edit_base", "additional_sources", "reference_evaluations"},
            "Invalid generation record",
        )
        base = self._snapshot(generation["edit_base"])
        candidate = self._snapshot(event["snapshot"])
        _require(
            generation["edit_base"]["run_id"] == event["snapshot"]["run_id"] == self.run_id
            and base.snapshot_id == candidate.parent_id
            and base.root_id == candidate.root_id,
            "Generation edit base differs from snapshot parent",
        )
        previous = index.attempts.get(event["attempt_id"], [])
        _require(
            all(r["event"].get("parent", generation["edit_base"]) == generation["edit_base"] for r in previous),
            "Generation edit base differs from the attempt parent",
        )
        sources = generation["additional_sources"]
        _require(isinstance(sources, list), "Invalid additional generation sources")
        seen = set()
        for source in sources:
            _require(
                isinstance(source, dict) and set(source) == {"attempt_id", "snapshot"} and _text(source["attempt_id"]),
                "Invalid generation source",
            )
            attempt = source["attempt_id"]
            _require(
                attempt != event["attempt_id"]
                and attempt not in seen
                and any(
                    r["event"]["kind"] == "snapshot_recorded" and r["event"]["snapshot"] == source["snapshot"]
                    for r in index.attempts.get(attempt, [])
                ),
                "Additional source requires a distinct recorded generation",
            )
            seen.add(attempt)
        evidence = generation["reference_evaluations"]
        _require(isinstance(evidence, list), "Invalid generation evidence")
        seen.clear()
        for ref in evidence:
            evaluation = self._evaluation(ref, index)["event"]
            _require(
                ref["run_id"] == self.run_id
                and ref["evaluation_id"] not in seen
                and evaluation["purpose"] == "train"
                and evaluation.get("metadata", {}).get("invocation") != "manual"
                and f"runtime:{manual_evaluation_key(ref['evaluation_id'])}" not in index.ids,
                "Generation evidence requires a recorded non-manual Train evaluation",
            )
            seen.add(ref["evaluation_id"])

    def validate_search_decision(self, *, attempt_id, parent, candidate, search_decision):
        return self._validate_search_decision(
            dict(attempt_id=attempt_id, parent=parent, candidate=candidate, search_decision=search_decision),
            self._ready(),
        )

    def _validate_search_decision(self, event, index):
        from corsi.substrate.storage.evaluation_evidence import (
            manual_evaluation_key,
            verified_managed_report,
        )

        decision = event.get("search_decision")
        _require(
            isinstance(decision, dict)
            and set(decision)
            == {
                "status",
                "optimize_call",
                "attachments",
                "candidate_evaluations",
                "reference_evaluations",
            }
            and _text(decision["status"])
            and _text(decision["optimize_call"]),
            "Invalid search decision",
        )
        attempt, candidate = event["attempt_id"], event.get("candidate")
        generations = index.attempts.get(attempt, [])
        _require(
            candidate is not None
            and "parent" in event
            and any(
                row["event"]["kind"] == "snapshot_recorded"
                and row["event"]["snapshot"] == candidate
                and row["event"].get("generation", {}).get("edit_base") == event["parent"]
                for row in generations
            ),
            "Search decision requires its recorded candidate generation and edit base",
        )

        match = index.ids.get(f"{decision['optimize_call']}:call-result")
        call = match["event"] if match else {}
        _require(
            call.get("kind") == "call_result"
            and call.get("attempt_id") == attempt
            and call.get("status") == "completed"
            and call.get("metadata", {}).get("stage") == "optimize",
            "Search decision requires its committed Optimize call",
        )
        self.validate_artifacts(call["artifacts"])
        attachments = decision["attachments"]
        _require(isinstance(attachments, dict), "Invalid search attachments")
        for relation, source in attachments.items():
            _require(
                _text(relation)
                and isinstance(source, dict)
                and set(source) == {"attempt_id", "snapshot"}
                and _text(source["attempt_id"]),
                "Invalid search attachment",
            )
            target = source["attempt_id"]
            _require(
                target != attempt
                and any(
                    row["event"]["kind"] == "snapshot_recorded" and row["event"]["snapshot"] == source["snapshot"]
                    for row in index.attempts.get(target, [])
                ),
                "Search attachment requires another recorded generation",
            )

        evaluated, reports = set(), []
        for role in ("candidate_evaluations", "reference_evaluations"):
            refs = decision[role]
            _require(
                isinstance(refs, list) and (bool(refs) or role == "reference_evaluations"),
                "Search decision requires candidate evaluations",
            )
            for ref in refs:
                _reference(ref, "evaluation_id")
                key = ref["evaluation_id"]
                _require(
                    ref["run_id"] == self.run_id and key not in evaluated,
                    "Search evidence requires distinct evaluations in this run",
                )
                record = index.evaluations.get(key)
                _require(record is not None, "Search evaluation reference is not ready")
                evaluation = record["event"]
                if role == "candidate_evaluations":
                    _require(
                        evaluation["snapshot"] == candidate and evaluation.get("attempt_id") == attempt,
                        "Search evidence evaluated a different candidate or attempt",
                    )
                else:
                    _require(evaluation["snapshot"] != candidate, "Search reference evidence points to the candidate")
                _require(
                    evaluation["purpose"] in ("train", "val")
                    and evaluation.get("metadata", {}).get("invocation") is None
                    and f"runtime:{manual_evaluation_key(key)}" not in index.ids,
                    "Search evidence requires a non-manual Train or Validation evaluation",
                )
                reports.append(verified_managed_report(self, evaluation))
                evaluated.add(key)
        return reports

    @staticmethod
    def _validate_corrupted(event: ArchiveEvent, *, internal: bool) -> None:
        _require(internal, "corrupted_record is reserved for explicit repair")
        raw = event["raw"]
        _require(
            isinstance(raw, dict) and set(raw) == {"encoding", "data"},
            "Invalid corrupted-record payload",
        )
        _require(
            raw["encoding"] in ("utf-8", "base64") and isinstance(raw["data"], str),
            "Invalid raw encoding",
        )
        if raw["encoding"] == "base64":
            try:
                decoded = base64.b64decode(raw["data"], validate=True)
                _require(
                    base64.b64encode(decoded).decode("ascii") == raw["data"],
                    "Noncanonical Base64",
                )
            except ValueError as exc:
                raise EventValidationError("Invalid raw Base64") from exc
        return

    @staticmethod
    def _validate_attempt(event: ArchiveEvent, index: _Index) -> None:
        kind = event["kind"]
        if "attempt_id" in event:
            previous = index.attempts.get(event["attempt_id"], [])
            if kind == "attempt_started":
                _require(not previous, "Attempt already started")
            else:
                _require(bool(previous), "Attempt has no start record")
                if kind == "attempt_finished":
                    _require(
                        not any(item["event"]["kind"] == "attempt_finished" for item in previous),
                        "Attempt already has a terminal record",
                    )
                for key in ("parent", "candidate"):
                    known = [item["event"][key] for item in previous if key in item["event"]]
                    if key in event and known:
                        _require(
                            all(value == event[key] for value in known),
                            f"Attempt {key} reference changed",
                        )

    @staticmethod
    def _validate_evaluation_event(event: ArchiveEvent, index: _Index) -> None:
        _require(event["evaluation_id"] not in index.evaluations, "evaluation_id already exists")
        _require(
            event["purpose"] in ("train", "probe", "val", "test"),
            "Invalid evaluation purpose",
        )
        _require(
            bool(event["artifacts"]),
            "An evaluation must reference its completed result artifact",
        )
        conditions = event["conditions"]
        _require(
            isinstance(conditions, dict)
            and set(conditions) == {"split", "task_ids", "task_set_id", "grader_id", "runtime_id"},
            "Invalid evaluation conditions",
        )
        task_ids = conditions["task_ids"]
        _require(
            isinstance(task_ids, list)
            and all(_text(item) for item in task_ids)
            and len(set(task_ids)) == len(task_ids),
            "Invalid condition task identifiers",
        )
        split = "train" if event["purpose"] == "probe" else event["purpose"]
        _require(
            conditions["split"] == split
            and all(_text(conditions[key]) for key in ("task_set_id", "grader_id", "runtime_id")),
            "Evaluation purpose and conditions do not agree",
        )

    def _validate_terminal(self, event: ArchiveEvent, index: _Index) -> None:
        _require(event["status"] in tuple(AttemptStatus), "Invalid attempt terminal status")
        if event["status"] == "search_decided":
            _require("evaluation_refs" not in event, "Search evidence requires explicit roles")
            self._validate_search_decision(event, index)
        else:
            _require("search_decision" not in event, "Search evidence belongs to a search decision")
        if event["status"] == "no_change":
            _require(
                "parent" in event and "candidate" not in event,
                "No-change attempt requires a parent and no candidate",
            )
        if event["status"] in (
            "promoted",
            "admitted",
            "updated",
            "evaluated",
            "rejected_filter",
            "rejected_gate",
        ):
            _require(
                "parent" in event and "candidate" in event,
                "Decision requires parent and candidate references",
            )
        if event["status"] == "evaluated":
            refs = event.get("evaluation_refs", [])
            _require(len(refs) == 1, "Evaluated candidate requires one Train report")
            report = self._evaluation(refs[0], index)["event"]
            _require(
                report["snapshot"] == event["candidate"]
                and report["purpose"] == "train"
                and report.get("attempt_id") == event["attempt_id"]
                and report.get("metadata", {}).get("complete"),
                "Evaluated candidate requires its complete Train report",
            )
        if event["status"] in ("promoted", "admitted"):
            evaluations = [self._evaluation(ref, index)["event"] for ref in event.get("evaluation_refs", [])]
            for reference in (event["parent"], event["candidate"]):
                _require(
                    any(item["snapshot"] == reference and item["purpose"] == "val" for item in evaluations),
                    "Promotion requires recorded parent and candidate Validation evaluations",
                )

    def _read(self) -> bytes:
        try:
            return read_regular(self.directory, "archive.jsonl")
        except FileNotFoundError:
            return b""

    def _parse(self, data: bytes, *, allow_tail: bool = False) -> tuple[_Index, int | None]:
        index = _Index()
        lines = data.split(b"\n")
        if lines[-1] == b"":
            lines.pop()
        offset = 0
        previous_sequence = 0
        for position, line in enumerate(lines):
            try:
                record = json.loads(line, object_pairs_hook=_object, parse_constant=_constant)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                tail = position == len(lines) - 1
                if allow_tail and tail:
                    return index, offset
                raise ArchiveCorruption(offset, tail) from exc
            _require(
                isinstance(record, dict) and set(record) == {"sequence", "event"},
                "Invalid stored record",
            )
            sequence = record["sequence"]
            _require(
                type(sequence) is int and sequence > previous_sequence,
                "Record sequence must increase",
            )
            self._validate(record["event"], index, internal=True)
            _require(record["event"]["record_id"] not in index.ids, "Duplicate persisted record_id")
            index.add(record)
            previous_sequence = sequence
            offset += len(line) + 1
        return index, None

    def _ready(self) -> _Index:
        if self._paused:
            raise ArchivePaused("Archive is paused; use reload() or explicit repair_tail()")
        if self._index is None:
            self.reload()
        return self._index

    def reload(self) -> None:
        """Inspect and resync disk facts after uncertain writes; never rerun a stage."""
        with self._lock:
            self._paused = True
            try:
                data = self._read()
                index, self.tail_offset = self._parse(data, allow_tail=self.read_only)
                if self.path.exists() and not self.read_only:
                    # Windows fsync requires a writable descriptor for an Archive writer.
                    with self.path.open("r+b" if os.name == "nt" else "rb") as stream:
                        os.fsync(stream.fileno())
                    sync_directory(self.directory)
            except (OSError, ValueError) as exc:
                raise ArchiveError(f"Cannot reload archive: {exc}") from exc
            self._data, self._index = data, index
            self._paused = False

    def append(self, event: ArchiveEvent) -> ArchiveRecord:
        if self.read_only:
            raise ArchiveError("Archive is read-only")
        with self._lock:
            index = self._ready()
            try:
                event = json.loads(encode_json(event))
            except (TypeError, ValueError) as exc:
                raise EventValidationError("Event must be serializable finite JSON") from exc
            _require(isinstance(event, dict), "Event must be an object")
            _require(
                event == self.redact_event(event),
                "Redact credentials before submitting the fixed event",
            )
            record_id = event.get("record_id")
            _require(_text(record_id), "record_id must be nonempty")
            if record_id in index.ids:
                existing = index.ids[record_id]
                if encode_json(existing["event"]) != encode_json(event):
                    raise RecordConflict(f"record_id has different content: {record_id}")
                return copy.deepcopy(existing)
            self._validate(event, index)
            sequence = index.records[-1]["sequence"] + 1 if index.records else 1
            record = {"sequence": sequence, "event": event}
            payload = (b"\n" if self._data and not self._data.endswith(b"\n") else b"") + encode_json(record) + b"\n"
            try:
                if self._read() != self._data:
                    raise ArchiveError("Archive changed outside the single writer; reload before continuing")
                checked_path(self.directory, "archive.jsonl")
                descriptor = os.open(
                    self.path,
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                with os.fdopen(descriptor, "ab") as stream:
                    if stream.write(payload) != len(payload):
                        raise OSError("Incomplete archive append")
                    stream.flush()
                    os.fsync(stream.fileno())
                sync_directory(self.directory)
            except (OSError, ValueError, ArchiveError) as exc:
                self._paused = True
                failure = ArchiveError("Append was not confirmed durable; reload or repair before continuing")
                try:
                    sys.__stderr__.write("corsi: formal archive write unavailable; reload required\n")
                except Exception as diagnostic_error:
                    failure.add_note(f"Could not write archive diagnostic: {type(diagnostic_error).__name__}")
                raise failure from exc
            self._data += payload
            index.add(record)
            return copy.deepcopy(record)

    def redact_event(self, event: ArchiveEvent) -> ArchiveEvent:
        """Prepare safe metadata/reason before fixing and retrying a submitted event."""
        event = copy.deepcopy(event)
        for key in ("metadata", "reason"):
            if key in event:
                event[key] = redact(event[key], self._secrets)
        return event

    def write_artifact(self, relative: str, content: bytes) -> ArtifactRef:
        if self.read_only:
            raise ArchiveError("Archive is read-only")
        """Publish already-redacted bytes completely before an event can reference them."""
        _require(relative != "archive.jsonl", "Artifact cannot overwrite the archive")
        with self._lock:
            self._ready()
            try:
                path = checked_path(self.directory, relative, create_parents=True)
                durable_publish(path, content)
                return {"path": relative, "sha256": artifact_digest(self.directory, relative)}
            except (OSError, ValueError, TypeError) as exc:
                self._paused = True
                raise ArchiveError(f"Artifact publication failed: {relative}") from exc

    def write_json_artifact(self, relative: str, content: object) -> ArtifactRef:
        value = json.loads(encode_json(content))
        return self.write_artifact(relative, encode_json(redact(value, self._secrets)))

    def write_artifact_stream(self, relative, chunks, *, length, sha256):
        """Publish an immutable artifact after verifying its full transfer."""
        if self.read_only:
            raise ArchiveError("Archive is read-only")
        _require(relative != "archive.jsonl", "Artifact cannot overwrite the archive")
        path = checked_path(self.directory, relative, create_parents=True)
        digest = publish_chunks(path, chunks, expected=(length, sha256))
        return {"path": relative, "sha256": digest}

    def read_artifact_range(self, record_id, path, *, offset=0, limit=1024 * 1024):
        """Read a bounded byte range of an artifact cited by a committed record."""
        valid_offset = type(offset) is int and offset >= 0
        if not valid_offset or type(limit) is not int or not 1 <= limit <= 1024 * 1024:
            raise ValueError("Invalid archive artifact range")
        record = self.get(record_id)
        if record is None or not any(ref["path"] == path for ref in record["event"].get("artifacts", ())):
            raise ValueError("Artifact is not referenced by this archive record")
        with open_regular(self.directory, path) as stream:
            stream.seek(offset)
            return stream.read(limit)

    def history(self) -> list[ArchiveRecord]:
        with self._lock:
            return copy.deepcopy(self._ready().records)

    def read_after(self, sequence: int = 0, *, limit: int = 100) -> list[ArchiveRecord]:
        """Copy one bounded page; sequence is exclusive and may contain gaps."""
        _require(type(sequence) is int and sequence >= 0, "Invalid archive sequence")
        _require(type(limit) is int and limit > 0, "limit must be a positive integer")
        with self._lock:
            records = self._ready().records
            start = bisect_right(records, sequence, key=lambda record: record["sequence"])
            stop = start + limit
            return copy.deepcopy(records[start:stop])

    def get(self, record_id: str) -> ArchiveRecord | None:
        with self._lock:
            return copy.deepcopy(self._ready().ids.get(record_id))

    def evaluation(self, evaluation_id: str) -> ArchiveRecord | None:
        with self._lock:
            return copy.deepcopy(self._ready().evaluations.get(evaluation_id))

    def query(self, *, snapshot: SnapshotRef | None = None, **filters: str) -> list[ArchiveRecord]:
        _require(
            filters.keys() <= {"attempt_id", "stage", "status", "purpose", "kind", "failure_kind"},
            "Unsupported history filter",
        )
        matches = []
        for record in self.history():
            event = record["event"]
            if not all(event.get(key) == value for key, value in filters.items()):
                continue
            if snapshot is None or any(event.get(key) == snapshot for key in ("snapshot", "parent", "candidate")):
                matches.append(record)
        return matches

    def operator_history(self) -> list[ArchiveRecord]:
        """A raw-history subset without Test results or diagnostic corruption payloads."""
        records = []
        for record in self.history():
            event = record["event"]
            if event.get("metadata", {}).get("invocation") == "manual":
                continue
            if event.get("purpose") == "test" or event["kind"] in (
                "corrupted_record",
                "usage_recorded",
                "runtime_recorded",
                "call_result",
                "recovery_recorded",
            ):
                continue
            if event.get("purpose") == "val":
                visible_fields = {
                    "record_id",
                    "run_id",
                    "occurred_at",
                    "kind",
                    "evaluation_id",
                    "snapshot",
                    "purpose",
                    "metrics",
                    "attempt_id",
                }
                record["event"] = {key: value for key, value in event.items() if key in visible_fields}
            records.append(record)
        return records

    def attempt(self, attempt_id: str) -> dict:
        records = self.query(attempt_id=attempt_id)
        terminal = next((record for record in records if record["event"]["kind"] == "attempt_finished"), None)
        return {"records": records, "terminal": terminal}

    def accepted_versions(self) -> list[SnapshotRef]:
        versions = []
        for record in self.history():
            event = record["event"]
            if event["kind"] == "version_promoted":
                reference = event["snapshot"]
            elif (
                event["kind"] == "runtime_recorded"
                and event.get("metadata", {}).get("key", "").startswith("evolution-round:")
                and event["metadata"]["key"].endswith(":commit")
            ):
                value = json.loads(read_regular(self.directory, event["artifacts"][0]["path"]))
                reference = dict(run_id=self.run_id, snapshot_id=value["selected"])
            elif event["kind"] == "attempt_finished" and event["status"] == "promoted":
                reference = event["candidate"]
            else:
                continue
            if reference not in versions:
                versions.append(reference)
        return versions

    def repair_tail(self) -> ArchiveRecord | None:
        """Wrap only an unparsable final record; preserve all original tail bytes."""
        if self.read_only:
            raise ArchiveError("Archive is read-only")
        with self._lock:
            self._paused = True
            try:
                data = self._read()
                index, offset = self._parse(data, allow_tail=True)
                if offset is None:
                    self.reload()
                    return None
                tail = data[offset:]
                try:
                    raw = {"encoding": "utf-8", "data": tail.decode("utf-8")}
                except UnicodeDecodeError:
                    raw = {"encoding": "base64", "data": base64.b64encode(tail).decode("ascii")}
                event = {
                    "record_id": f"corrupted-{uuid.uuid4().hex}",
                    "run_id": self.run_id,
                    "occurred_at": datetime.now(UTC).isoformat(),
                    "kind": "corrupted_record",
                    "reason": (f"Unparsable final record at byte {offset}; original event is unconfirmed"),
                    "raw": raw,
                }
                self._validate(event, index, internal=True)
                sequence = index.records[-1]["sequence"] + 1 if index.records else 1
                record = {"sequence": sequence, "event": event}
                repaired = data[:offset] + encode_json(record) + b"\n"
                checked_path(self.directory, "archive.jsonl")
                durable_publish(self.path, repaired, replace=True)
                index.add(record)
            except (OSError, ValueError) as exc:
                raise ArchiveError("Tail repair was not confirmed durable; inspect with reload()") from exc
            self._data, self._index = repaired, index
            self._paused = False
            return copy.deepcopy(record)
