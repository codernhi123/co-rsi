# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JSON-interoperable archive events; sequence numbers belong to storage."""

from typing import Literal, NotRequired, TypedDict


class SnapshotRef(TypedDict):
    run_id: str
    snapshot_id: str


class EvaluationRef(TypedDict):
    run_id: str
    evaluation_id: str


class GenerationSource(TypedDict):
    attempt_id: str
    snapshot: SnapshotRef


class Generation(TypedDict):
    edit_base: SnapshotRef
    additional_sources: list[GenerationSource]
    reference_evaluations: list[EvaluationRef]


class CandidateSearchDecision(TypedDict):
    status: str
    optimize_call: str
    attachments: dict[str, GenerationSource]
    candidate_evaluations: list[EvaluationRef]
    reference_evaluations: list[EvaluationRef]


class ArtifactRef(TypedDict):
    path: str
    sha256: str


class ExecutionArtifact(TypedDict):
    id: int
    name: str
    required: bool
    length: int | None
    retained_bytes: int
    sha256: str | None
    complete: bool
    reason: str | None
    reference: NotRequired[ArtifactRef | None]


class ExecutionArtifactManifest(TypedDict):
    run_id: str
    execution_id: str
    task_id: str
    visibility: Literal["private"]
    complete: bool
    artifacts: list[ExecutionArtifact]


class ArchiveEvent(TypedDict):
    record_id: str
    run_id: str
    occurred_at: str
    kind: Literal[
        "runtime_recorded",
        "checkpoint_committed",
        "checkpoint_imported",
        "call_result",
        "recovery_recorded",
        "usage_recorded",
        "snapshot_recorded",
        "version_promoted",
        "version_activated",
        "attempt_started",
        "stage_result",
        "op_result",
        "evaluation_recorded",
        "attempt_finished",
        "experience_recorded",
        "corrupted_record",
    ]
    action: NotRequired[Literal["reused", "reconciled"]]
    schema_version: NotRequired[int]
    source: NotRequired[str]
    observed_at: NotRequired[str]
    call_id: NotRequired[str]
    execution_id: NotRequired[str]
    trace_id: NotRequired[str]
    span_id: NotRequired[str]
    parent_span_id: NotRequired[str]
    attempt_id: NotRequired[str]
    stage: NotRequired[str]
    op_kind: NotRequired[Literal["compute", "edit", "rollout", "evaluate", "retain"]]
    slot: NotRequired[str]
    status: NotRequired[str]
    reason: NotRequired[str]
    failure_kind: NotRequired[Literal["operator", "infrastructure"]]
    snapshot: NotRequired[SnapshotRef]
    generation: NotRequired[Generation]
    search_decision: NotRequired[CandidateSearchDecision]
    parent: NotRequired[SnapshotRef]
    candidate: NotRequired[SnapshotRef]
    evaluation_id: NotRequired[str]
    purpose: NotRequired[Literal["train", "probe", "val", "test"]]
    conditions: NotRequired[dict]
    evaluation_refs: NotRequired[list[EvaluationRef]]
    artifacts: NotRequired[list[ArtifactRef]]
    metrics: NotRequired[dict[str, int | float | None]]
    usage: NotRequired[dict[str, int | float | None]]
    metadata: NotRequired[dict]
    raw: NotRequired[dict[str, str]]
    experience: NotRequired[dict]


class ArchiveRecord(TypedDict):
    sequence: int
    event: ArchiveEvent
