# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Values shared by operators and the trusted kernel/substrate boundary.

These are Python call contracts. Persistence and subprocess wire formats are
defined by their own modules. Operator results still require boundary validation.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, Literal, TypeAlias

from corsi.contracts.evaluation import EvalReport as EvalReport
from corsi.contracts.evaluation import EvaluationConditions as EvaluationConditions
from corsi.contracts.evaluation import RolloutBatch as RolloutBatch
from corsi.contracts.evaluation import TaskEvalResult as TaskEvalResult
from corsi.contracts.storage import AttemptOutcome, InsightKind, SnapshotTier


class Stage(StrEnum):
    SELECT = "select"
    ROLLOUT = "rollout"
    DIAGNOSE = "diagnose"
    OPTIMIZE = "optimize"
    FILTER = "filter"
    GATE = "gate"


class AttemptStatus(StrEnum):
    ADMITTED = "admitted"
    UPDATED = "updated"
    EVALUATED = "evaluated"
    SEARCH_DECIDED = "search_decided"
    PROMOTED = "promoted"
    REJECTED_FILTER = "rejected_filter"
    REJECTED_GATE = "rejected_gate"
    NO_CHANGE = "no_change"
    FAILED = "failed"


@dataclass(frozen=True)
class VersionSummary:
    """An eligible version reference, with no files or Test results."""

    snapshot_id: str
    val_score: float | None = None
    accepted_order: int = 0
    metrics: dict = field(default_factory=dict)
    metric_definitions: dict = field(default_factory=dict)
    conditions_id: str | None = None
    per_task: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class AttemptSummary:
    """History is informative and does not grant parent-selection eligibility."""

    attempt_id: str
    parent_id: str | None
    candidate_id: str | None
    status: AttemptStatus
    reason: str
    failed_stage: Stage | None = None


def screened_versions(history):
    """Return candidate versions with terminal evidence of formal evaluation."""
    versions = []
    for item in history:
        if item.candidate_id is None:
            continue
        if item.status in (AttemptStatus.PROMOTED, AttemptStatus.REJECTED_GATE):
            versions.append(item.candidate_id)
    return tuple(versions)


@dataclass(frozen=True)
class ScopeSpec:
    editable_globs: tuple[str, ...]
    readonly_globs: tuple[str, ...] = ()
    no_access_globs: tuple[str, ...] = ()
    allow_executable_agent_config: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("editable_globs", "readonly_globs", "no_access_globs", "allow_executable_agent_config"):
            rules = getattr(self, name)
            if not isinstance(rules, (tuple, list)):
                raise TypeError(f"{name} must be a sequence of path rules")
            object.__setattr__(self, name, tuple(rules))


class FileAccess(StrEnum):
    """A resolved Scope classification; matching rules belong to Scope."""

    EDITABLE = "editable"
    READONLY = "readonly"
    NO_ACCESS = "no_access"
    OBSERVABLE = READONLY
    PROTECTED = NO_ACCESS
    HIDDEN = "hidden"

    @classmethod
    def _missing_(cls, value):
        return {"observable": cls.READONLY, "protected": cls.NO_ACCESS}.get(value) if isinstance(value, str) else None


@dataclass(frozen=True)
class FileState:
    content: bytes
    executable: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.content, bytes) or not isinstance(self.executable, bool):
            raise TypeError("FileState requires bytes and a boolean executable flag")


@dataclass(frozen=True)
class Snapshot:
    """Full immutable managed-file state, owned by the substrate."""

    snapshot_id: str
    parent_id: str | None
    root_id: str
    files: Mapping[str, FileState]

    def __post_init__(self) -> None:
        files = dict(self.files)
        for path, state in files.items():
            validate_relative_path(path)
            if not isinstance(state, FileState):
                raise TypeError(f"Expected FileState: {path}")
        object.__setattr__(self, "files", MappingProxyType(files))


def validate_relative_path(path: str) -> None:
    """Require portable, canonical file names at the view boundary."""
    if not isinstance(path, str) or not path:
        raise ValueError(f"Invalid relative file path: {path!r}")
    forbidden_character = any(character in path for character in ("\\", ":", "\x00"))
    if (
        forbidden_character
        or PurePosixPath(path).is_absolute()
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise ValueError(f"Invalid relative file path: {path!r}")


@dataclass(frozen=True)
class ScopeView:
    """Only substrate-selected visible files; never a complete snapshot handle.

    The byte contents and copied mapping are immutable. Permission filtering and
    full-snapshot retention are responsibilities of the view's producer.
    """

    snapshot_id: str
    files: Mapping[str, bytes]

    def __post_init__(self) -> None:
        files = dict(self.files)
        for path, content in files.items():
            validate_relative_path(path)
            if not isinstance(content, bytes):
                raise TypeError(f"File content must be bytes: {path}")
        object.__setattr__(self, "files", MappingProxyType(files))


@dataclass(frozen=True)
class FileChange:
    """A substrate-produced change, not a Optimize declaration."""

    path: str
    kind: Literal["added", "modified", "deleted"]


@dataclass(frozen=True)
class TrainTask:
    task_id: str
    prompt: str


@dataclass(frozen=True)
class CachedRollout:
    """Metadata for Train results the substrate has made available for reuse."""

    result_id: str
    snapshot_id: str
    task_ids: tuple[str, ...]
    report: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Selection:
    parent_id: str


@dataclass(frozen=True)
class ParentSelection:
    """Ordered exploration slots selected from the supplied eligible versions."""

    parent_ids: tuple[str, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class TaskPoolRef:
    """Reference to a custom exploration task pool subject to decontamination."""

    pool_id: str
    tasks: tuple[Mapping[str, object], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.pool_id, str) or not self.pool_id.strip():
            raise ValueError("TaskPoolRef.pool_id must be a nonempty string")
        object.__setattr__(self, "tasks", tuple(MappingProxyType(dict(t)) for t in self.tasks))


@dataclass(frozen=True)
class RolloutPlan:
    task_ids: tuple[str, ...]
    reuse_result_id: str | None = None
    repetitions: int = 1
    temperature: float | None = None
    grade: bool = True
    capture_rl_tokens: bool = False
    seed: int | None = None
    task_pool: TaskPoolRef | None = None

    def __post_init__(self) -> None:
        if isinstance(self.repetitions, bool) or not isinstance(self.repetitions, int) or self.repetitions < 1:
            raise ValueError("RolloutPlan.repetitions must be a positive integer")


@dataclass(frozen=True)
class DiagnosticFinding:
    observation: str
    hypothesis: str
    task_ids: tuple[str, ...]
    paths: tuple[str, ...]
    components: tuple[str, ...]
    insufficient_evidence: str


@dataclass(frozen=True)
class ChangeSummary:
    """Visible diff evidence, scoped to one parent and Train condition set."""

    parent_id: str
    conditions_id: str
    fingerprint: str
    tokens: tuple[str, ...]


@dataclass(frozen=True)
class DiagnosisReport:
    parent_snapshot_id: str
    summary: str  # Diagnostic summary text may use Markdown.
    findings: tuple[DiagnosticFinding, ...] = ()
    plan: str | None = None
    coevolution_handoff: Mapping[str, Any] | None = None

    @property
    def task(self) -> "EditTask":
        """Project this report into a standard cross-algorithm EditTask."""
        focus_paths: list[str] = []
        for finding in self.findings:
            for path in getattr(finding, "paths", ()):
                if path not in focus_paths:
                    focus_paths.append(path)
        return EditTask(
            focus_paths=tuple(focus_paths),
            instruction=self.summary,
            coevolution_handoff=self.coevolution_handoff,
        )


@dataclass(frozen=True)
class ExperienceInput:
    run_id: str
    attempt_id: str
    tasks: tuple[dict, ...]
    parent_id: str | None
    candidate_id: str | None
    status: str
    changes: tuple[dict, ...] = ()
    evaluations: tuple[dict, ...] = ()


@dataclass(frozen=True)
class ExperienceSummary:
    text: str


@dataclass(frozen=True)
class Decision:
    accepted: bool
    reason: str
    action: Literal["accept", "reject", "abort_proposal"] | None = None

    def __post_init__(self) -> None:
        resolved = ("accept" if self.accepted else "reject") if self.action is None else self.action
        if resolved not in ("accept", "reject", "abort_proposal"):
            raise ValueError(f"Unsupported Decision.action: {resolved!r}")
        if self.accepted and resolved != "accept":
            raise ValueError("Accepted Decision cannot carry a reject or abort_proposal action")
        if not self.accepted and resolved == "accept":
            raise ValueError("Rejected Decision cannot carry an accept action")
        object.__setattr__(self, "action", resolved)


@dataclass(frozen=True)
class DiffStat:
    """Compact summary of file and line counts in a snapshot diff."""

    files_changed: int = 0
    lines_added: int = 0
    lines_deleted: int = 0


@dataclass(frozen=True)
class DecisionSummary:
    """Compact persisted verdict from a Filter or Gate call (no val task details)."""

    slot: str
    accepted: bool
    action: str
    reason: str


@dataclass(frozen=True)
class UnifiedDiff:
    """Scope-filtered diff between two immutable snapshots."""

    base_snapshot_id: str
    target_snapshot_id: str
    files: tuple[FileChange, ...] = ()
    patch: str = ""
    fingerprint: str = ""
    stat: DiffStat = field(default_factory=DiffStat)


@dataclass(frozen=True, kw_only=True)
class CandidateRecord:
    """RunState records row: stores both scratch attempts and retained lineage nodes."""

    snapshot_id: str
    base_snapshot_id: str
    origin_parent_id: str
    step_key: str
    tier: SnapshotTier
    outcome: AttemptOutcome
    parents: tuple[str, ...] = ()
    focus_paths: tuple[str, ...] = ()
    intent: str = ""
    diff_fingerprint: str = ""
    diff_stat: DiffStat = field(default_factory=DiffStat)
    filter_trail: tuple[DecisionSummary, ...] = ()
    train_metrics: Mapping[str, float] = field(default_factory=dict)
    train_task_scores: Mapping[str, float] = field(default_factory=dict)
    gate_summary: DecisionSummary | None = None
    child_scratch_count: int = 0
    child_retained_count: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "parents", tuple(self.parents))
        object.__setattr__(self, "focus_paths", tuple(self.focus_paths))
        object.__setattr__(self, "filter_trail", tuple(self.filter_trail))
        object.__setattr__(self, "train_metrics", MappingProxyType(dict(self.train_metrics)))
        object.__setattr__(self, "train_task_scores", MappingProxyType(dict(self.train_task_scores)))


@dataclass(frozen=True, kw_only=True)
class ValScore:
    """Restricted validation ledger row (readable only by Select and Gate)."""

    snapshot_id: str
    evaluation_id: str
    conditions_id: str
    metrics: Mapping[str, float] = field(default_factory=dict)
    per_task_scores: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "metrics", MappingProxyType(dict(self.metrics)))
        object.__setattr__(self, "per_task_scores", MappingProxyType(dict(self.per_task_scores)))


@dataclass(frozen=True, kw_only=True)
class Insight:
    """Key-less anonymous insight anchored to real snapshot IDs."""

    insight_id: str = ""
    kind: InsightKind = "pitfall"
    scope_globs: tuple[str, ...] = ("*",)
    summary: str = ""
    evidence_ids: tuple[str, ...] = ()
    supersedes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope_globs", tuple(self.scope_globs))
        object.__setattr__(self, "evidence_ids", tuple(self.evidence_ids))
        object.__setattr__(self, "supersedes", tuple(self.supersedes))


@dataclass(frozen=True)
class EditTask:
    """Typed per-call instruction passed to OptimizeOperator without private plan JSON."""

    focus_paths: tuple[str, ...] = ()
    instruction: str = ""
    feedback: tuple[str, ...] = ()
    shared_workspace: Mapping[str, Any] | None = None
    evolution_tree: Mapping[str, Any] | None = None
    coevolution_handoff: Mapping[str, Any] | None = None
    stage_notes: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "focus_paths", tuple(self.focus_paths))
        object.__setattr__(self, "feedback", tuple(self.feedback))

    def with_feedback(self, item: str) -> "EditTask":
        return EditTask(
            focus_paths=self.focus_paths,
            instruction=self.instruction,
            feedback=(*self.feedback, item),
            shared_workspace=self.shared_workspace,
            evolution_tree=self.evolution_tree,
            coevolution_handoff=self.coevolution_handoff,
            stage_notes=self.stage_notes,
        )


@dataclass(frozen=True)
class EditReceipt:
    """Typed summary returned by EditOperator after modifying a workspace."""

    summary: str = ""
    changed_paths: tuple[str, ...] = ()
    tool_artifacts: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "changed_paths", tuple(self.changed_paths))
        object.__setattr__(self, "tool_artifacts", tuple(self.tool_artifacts))


@dataclass(frozen=True)
class OpSpec:
    """One operation submitted inside a runtime.map_ops wave."""

    key: str
    operator: object
    request: object
    target_snapshot_id: str | None = None
    base_snapshot_id: str | None = None
    origin_parent_id: str | None = None
    slot: str | None = None
    role: str | None = None
    label: str | None = None
    config_override: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class BudgetSnapshot:
    """Read-only point-in-time snapshot of metering budget state."""

    tokens_used: int = 0
    token_limit: int | None = None
    cost_used: float = 0.0
    cost_limit: float | None = None
    exhausted: bool = False
    stop_reason: str | None = None


@dataclass(frozen=True)
class SelectInput:
    """Standard input envelope for SelectOperator under orthogonal primitives."""

    step: int = 0
    allow_pair: bool = False
    versions: tuple[VersionSummary, ...] | None = None
    history: tuple[AttemptSummary, ...] = ()
    parent_count: int | None = None
    evolution_tree: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class RolloutInput:
    """Standard input envelope for RolloutOperator under orthogonal primitives."""

    parent_id: str
    task_ids: tuple[str, ...] = ()
    tasks: tuple[TrainTask, ...] | None = None
    cached_results: tuple[CachedRollout, ...] | None = None


@dataclass(frozen=True)
class DiagnoseInput:
    """Standard input envelope for DiagnoseOperator under orthogonal primitives."""

    parent: ScopeView
    rollout: EvalReport | RolloutBatch | None = None
    focus_paths: tuple[str, ...] = ()
    train_inputs: Mapping[str, Any] = field(default_factory=dict)
    coevolution_handoff: Mapping[str, Any] | None = None
    shared_workspace: Mapping[str, Any] | None = None
    evolution_tree: Mapping[str, Any] | None = None
    selected_parents: tuple[str, ...] = ()
    joint_branches: tuple[Mapping[str, Any], ...] = ()
    joint_parent_views: tuple[ScopeView, ...] = ()
    diagnosis_repair: Mapping[str, Any] | None = None
    stage_notes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FilterInput:
    """Standard input envelope for FilterOperator under orthogonal primitives."""

    parent: ScopeView
    candidate: ScopeView
    diff: UnifiedDiff | tuple[FileChange, ...]
    intent: str = ""
    rollout: EvalReport | RolloutBatch | None = None
    candidate_report: Any = None
    comparison_snapshot_ids: tuple[str, ...] | None = None
    tool_artifacts: tuple[dict[str, Any], ...] = ()
    benchmark_tool_receipts: tuple[dict[str, Any], ...] = ()
    declared_paths: tuple[str, ...] | None = None
    screened_siblings: tuple[str, ...] = ()
    comparison_paths: tuple[str, ...] | None = None
    candidate_values: Mapping[str, str] | None = None
    reference_values: tuple[Mapping[str, str], ...] = ()
    stage_notes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GateInput:
    """Standard input envelope for GateOperator under orthogonal primitives."""

    candidate_val: ValScore | EvalReport
    parent_val: ValScore | EvalReport
    pairwise_report: dict[str, Any] | None = None
    full_feedback: bool = False
    coevolution_handoff: Mapping[str, Any] | None = None
    stage_notes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ArtifactRef:
    """A named JSON artifact from an earlier managed call in the same run."""

    call_key: str
    name: str

    def __post_init__(self):
        if not isinstance(self.call_key, str) or not self.call_key or self.call_key.startswith("runtime:"):
            raise ValueError("Artifact reference requires a logical call key")
        if (
            not isinstance(self.name, str)
            or not self.name
            or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in self.name)
        ):
            raise ValueError("Artifact reference requires a valid artifact name")


ConfigValue: TypeAlias = str | int | float | bool | None


@dataclass(frozen=True, kw_only=True)
class OperatorContext:
    """Unified operator context: scalar config, RunState view, slot_state and compute ports."""

    call_id: str
    config: Mapping[str, ConfigValue] = field(default_factory=dict)
    state: Any = None
    slot_state: Any = None
    llm: Any = None
    models: Mapping[str, Any] = field(default_factory=dict)
    agent: Any = None
    trainer: Any = None
    model_catalog: Any = None
    record: Callable[[str, object], None] | None = None
    last_receipt: Mapping[str, Any] | None = None
    save_receipt: Callable[[Mapping[str, Any]], None] | None = None

    def __post_init__(self) -> None:
        config = dict(self.config)
        if any(
            not isinstance(key, str) or (value is not None and not isinstance(value, (str, int, float, bool)))
            for key, value in config.items()
        ):
            raise TypeError("Operator config requires string keys and scalar values")
        object.__setattr__(self, "config", MappingProxyType(config))


def to_plain_data(value: Any) -> Any:
    """Convert dataclasses (including MappingProxyType fields), mappings, and sequences to plain data."""
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_plain_data(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {k: to_plain_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_plain_data(item) for item in value]
    return value


# Deprecated import names; serialized values always use Scope.
SurfaceSpec = ScopeSpec
SurfaceView = ScopeView
