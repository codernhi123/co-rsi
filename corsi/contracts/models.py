# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Values shared by operators and the trusted kernel/substrate boundary.

These are Python call contracts. Persistence and subprocess wire formats are
defined by their own modules. Operator results still require boundary validation.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Literal, TypeAlias

from corsi.contracts.evaluation import EvalReport as EvalReport
from corsi.contracts.evaluation import EvaluationConditions as EvaluationConditions
from corsi.contracts.evaluation import TaskEvalResult as TaskEvalResult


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
class RolloutPlan:
    task_ids: tuple[str, ...]
    reuse_result_id: str | None = None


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
    """Call identity, scalar configuration and stage-visible structured inputs."""

    call_id: str
    config: Mapping[str, ConfigValue] = field(default_factory=dict)
    inputs: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        config = dict(self.config)
        if any(
            not isinstance(key, str) or (value is not None and not isinstance(value, (str, int, float, bool)))
            for key, value in config.items()
        ):
            raise TypeError("Operator config requires string keys and scalar values")
        object.__setattr__(self, "config", MappingProxyType(config))
        object.__setattr__(self, "inputs", MappingProxyType(dict(self.inputs)))


# Deprecated import names; serialized values always use Scope.
SurfaceSpec = ScopeSpec
SurfaceView = ScopeView
