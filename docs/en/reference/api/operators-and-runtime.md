# Operators and managed runtime API

This reference documents the public extension SPIs for algorithm and orchestration authors: the six operator ABCs, context and capability protocols, stage data models, and core `OrchestrationRuntime` methods. Internal scheduling and encoding helpers are intentionally excluded.

## [corsi/contracts/interfaces.py](../../../../corsi/contracts/interfaces.py)

### SelectOperator

Selects one or more parent versions for the current round.

```python
class SelectOperator(ABC):
    def select(self, versions: tuple[VersionSummary, ...], history: tuple[AttemptSummary, ...], ctx: OperatorContext) -> Selection | ParentSelection: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `versions` | `tuple[VersionSummary, ...]` | Required | Eligible historical versions |
| `history` | `tuple[AttemptSummary, ...]` | Required | Summaries of prior attempts (including failures) |
| `ctx` | `OperatorContext` | Required | Call context and operator configuration |

Returns: `Selection` (single parent) or `ParentSelection` (multiple parents with reasons).

### RolloutOperator

Plans which Train tasks to run or requests reuse of a compatible cached evaluation.

```python
class RolloutOperator(ABC):
    def plan_rollout(self, parent: VersionSummary, train_tasks: tuple[TrainTask, ...], cached_results: tuple[CachedRollout, ...], ctx: OperatorContext) -> RolloutPlan: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `parent` | `VersionSummary` | Required | Current parent summary |
| `train_tasks` | `tuple[TrainTask, ...]` | Required | Available Train task pool |
| `cached_results` | `tuple[CachedRollout, ...]` | Required | Reusable historical Train evaluations |
| `ctx` | `OperatorContext` | Required | Call context |

Returns: `RolloutPlan` specifying task IDs or a cached evaluation ID.

### DiagnoseOperator

Reads visible parent files and public Train feedback to produce a structured diagnosis.

```python
class DiagnoseOperator(ABC):
    provided_plan_formats: tuple[str, ...]
    def diagnose(self, parent: ScopeView, rollout: EvalReport, ctx: OperatorContext) -> DiagnosisReport: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `provided_plan_formats` | `tuple[str, ...]` | `()` | Format tags guaranteed for `DiagnosisReport.plan` |
| `parent` | `ScopeView` | Required | Scope-filtered read-only view of parent files |
| `rollout` | `EvalReport` | Required | Public Train feedback report |
| `ctx` | `OperatorContext` | Required | Unified context with read-only `StateView`, model/Agent ports, and `record` callback |

Returns: `DiagnosisReport`.

### OptimizeOperator

Edits candidate files through the Scope-enforced `CandidateWorkspace`.

```python
class OptimizeOperator(ABC):
    def optimize(self, candidate: CandidateWorkspace, diagnosis: DiagnosisReport, ctx: OperatorContext) -> None: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `candidate` | `CandidateWorkspace` | Required | Permission-checked candidate workspace |
| `diagnosis` | `DiagnosisReport` | Required | Upstream diagnosis report |
| `ctx` | `OperatorContext` | Required | Unified context with `StateView`, model, Agent, and trainer ports |

Returns: `None`; the substrate computes and verifies the real diff before sealing a snapshot.

### FilterOperator

Screens candidates after the substrate enforces hard `Scope` rules.

```python
class FilterOperator(ABC):
    def check(self, parent: ScopeView, candidate: ScopeView, diff: tuple[FileChange, ...], rollout: EvalReport, ctx: OperatorContext) -> Decision: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `parent` | `ScopeView` | Required | Visible parent files |
| `candidate` | `ScopeView` | Required | Visible candidate files |
| `diff` | `tuple[FileChange, ...]` | Required | Substrate-verified file changes |
| `rollout` | `EvalReport` | Required | Parent Train feedback |
| `ctx` | `OperatorContext` | Required | Unified context with read-only `StateView` and `record` callback |

Returns: `Decision(accepted, reason)`.

Minimal example:

```python
from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision


class NonEmptyDiffFilter(FilterOperator):
    def check(self, parent, candidate, diff, rollout, ctx) -> Decision:
        if not diff:
            return Decision(accepted=False, reason="candidate produced no changes")
        return Decision(accepted=True, reason=f"{len(diff)} file(s) changed")
```

### GateOperator

Makes a pure admission decision from comparable formal evaluation reports.

```python
class GateOperator(ABC):
    def decide(self, candidate_val: EvalReport, parent_val: EvalReport, ctx: OperatorContext) -> Decision: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `candidate_val` | `EvalReport` | Required | Candidate formal Validation report |
| `parent_val` | `EvalReport` | Required | Parent formal Validation report |
| `ctx` | `OperatorContext` | Required | Call context |

Returns: `Decision(accepted, reason)`; never write formal state inside `Gate`.

### ExperienceOperator

Summarizes public attempt evidence for cross-round reuse.

```python
class ExperienceOperator(ABC):
    def summarize(self, evidence: ExperienceInput, ctx: OperatorContext) -> ExperienceSummary: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `evidence` | `ExperienceInput` | Required | Public attempt evidence |
| `ctx` | `OperatorContext` | Required | Unified context with model calls and recording callback |

Returns: `ExperienceSummary`.

### PairwiseEvaluator

Optional `evaluation.pairwise` port that compares parent and candidate snapshots directly.

```python
class PairwiseEvaluator(ABC):
    def compare(self, parent: str, candidate: str, *, context: dict) -> dict: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `parent` | `str` | Required | Parent snapshot ID |
| `candidate` | `str` | Required | Candidate snapshot ID |
| `context` | `dict` | Required | Frozen Benchmark context |

Returns: JSON object containing a string `outcome` (optional `token_usage` is metered as `grading_usage`).

### PairedGateOperator

Optional Gate protocol invoked when a `PairwiseEvaluator` is configured.

```python
class PairedGateOperator(Protocol):
    def decide_paired(self, candidate_gate: EvalReport, parent_gate: EvalReport, pairwise: dict, ctx: OperatorContext) -> Decision: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `candidate_gate` | `EvalReport` | Required | Candidate report |
| `parent_gate` | `EvalReport` | Required | Parent report |
| `pairwise` | `dict` | Required | Archived result from `PairwiseEvaluator.compare` |
| `ctx` | `OperatorContext` | Required | Call context |

Returns: `Decision(accepted, reason)`.

### CandidateWorkspace

Scope-enforced workspace protocol passed to `OptimizeOperator`.

```python
class CandidateWorkspace(Protocol):
    parent_id: str
    def list_paths(self) -> tuple[str, ...]: ...
    def access(self, path: str) -> str: ...
    def read_bytes(self, path: str) -> bytes: ...
    def write_bytes(self, path: str, content: bytes) -> None: ...
    def delete(self, path: str) -> None: ...
```

| Member | Type / signature | Default / Required | Description |
| --- | --- | --- | --- |
| `parent_id` | `str` (read-only property) | － | Snapshot ID used to materialize the workspace |
| `list_paths` | `() -> tuple[str, ...]` | － | Paths visible under current Scope |
| `access` | `(path: str) -> str` | － | Returns `editable`, `readonly`, or `no_access` |
| `read_bytes` | `(path: str) -> bytes` | － | Reads a visible file; rejects inaccessible paths |
| `write_bytes` | `(path: str, content: bytes) -> None` | － | Writes to `Editable` paths only |
| `delete` | `(path: str) -> None` | － | Deletes existing `Editable` paths only |

### ModelCalls

Model access bound to substrate-owned usage attribution.

```python
class ModelCalls(Protocol):
    def invoke(self, **kwargs) -> object: ...
    def stream(self, **kwargs) -> AsyncIterator[object]: ...
```

| Method | Description |
| --- | --- |
| `invoke(**kwargs)` | Invokes the bound model and attributes usage to this call |
| `stream(**kwargs)` | Streams output from the bound model with usage attribution |

## [corsi/contracts/models.py](../../../../corsi/contracts/models.py)

### OperatorContext

Immutable unified context shared across all operator roles. The legacy per-stage subclasses (`DiagnoseContext`, `OptimizeContext`, `FilterContext`, `GateContext`, `ExperienceContext`) and the untyped `inputs` mapping have been removed: custom per-call payloads travel via typed request dataclasses (`SelectInput`, `DiagnoseInput`, `EditTask`, `FilterInput`, `GateInput`, or `@wire_dataclass` types), and history/insights/public Train reports are read from `ctx.state` (`StateView`).

```python
@dataclass(frozen=True, kw_only=True)
class OperatorContext:
    call_id: str
    config: Mapping[str, str | int | float | bool | None] = field(default_factory=dict)
    state: Any = None
    slot_state: Any = None
    llm: Any = None
    models: Mapping[str, Any] = field(default_factory=dict)
    agent: Any = None
    trainer: Any = None
    model_catalog: Any = None
    record: Callable[[str, object], None] | None = None
```

### Selection

Return type for single-parent `SelectOperator`.

```python
@dataclass(frozen=True)
class Selection:
    parent_id: str
```

### ParentSelection

Return type for multi-parent `SelectOperator`, pairing `parent_ids` with `reasons`.

```python
@dataclass(frozen=True)
class ParentSelection:
    parent_ids: tuple[str, ...]
    reasons: tuple[str, ...]
```

### RolloutPlan

Train sampling plan returned by `RolloutOperator`.

```python
@dataclass(frozen=True)
class RolloutPlan:
    task_ids: tuple[str, ...]
    reuse_result_id: str | None = None
```

### DiagnosisReport

Structured diagnosis returned by `DiagnoseOperator`.

```python
@dataclass(frozen=True)
class DiagnosisReport:
    parent_snapshot_id: str
    summary: str
    findings: tuple[DiagnosticFinding, ...] = ()
    plan: str | None = None
```

### Decision

Shared verdict type returned by `FilterOperator` and `GateOperator`.

```python
@dataclass(frozen=True)
class Decision:
    accepted: bool
    reason: str
```

### ScopeSpec

Workspace permission rules resolved in `NoAccess > Readonly > Editable` precedence order.

```python
@dataclass(frozen=True)
class ScopeSpec:
    editable_globs: tuple[str, ...]
    readonly_globs: tuple[str, ...]
    no_access_globs: tuple[str, ...]
    allow_executable_agent_config: tuple[str, ...] = ()
```

### ScopeView

Immutable Scope-filtered view of snapshot files.

```python
@dataclass(frozen=True)
class ScopeView:
    snapshot_id: str
    files: Mapping[str, bytes]
```

### FileChange

Single verified file diff entry produced by the substrate.

```python
@dataclass(frozen=True)
class FileChange:
    path: str
    kind: Literal["added", "modified", "deleted"]
```

### VersionSummary

Summary of an eligible historical version supplied to `SelectOperator`.

```python
@dataclass(frozen=True)
class VersionSummary:
    snapshot_id: str
    val_score: float | None
    accepted_order: int
    metrics: dict
    metric_definitions: dict
    conditions_id: str | None
    per_task: dict[str, float]
```

### AttemptSummary

Summary of a single evolution attempt's status, snapshots, and failed stage.

```python
@dataclass(frozen=True)
class AttemptSummary:
    attempt_id: str
    parent_id: str | None
    candidate_id: str | None
    status: AttemptStatus
    reason: str
    failed_stage: Stage | None
```

## [corsi/orchestration/runtime.py](../../../../corsi/orchestration/runtime.py)

### CallResult

Result wrapper returned for concurrent or submitted managed calls.

```python
@dataclass(frozen=True)
class CallResult:
    key: str
    value: object = None
    error: Exception | None = None
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `key` | `str` | Required | Logical call key used at submission |
| `value` | `object` | `None` | Return value on success |
| `error` | `Exception \| None` | `None` | Raised error; check `.failed` |

### OrchestrationRuntime

Primary runtime used by custom orchestrators for managed calls, evaluations, decision streams, and version commits.

```python
class OrchestrationRuntime:
    def compute(self, key, operator, *, request, target_snapshot_id=None, slot=None, role=None, label=None, config_override=None, resource_request=None): ...
    def edit(self, key, base_snapshot, editor, *, request, origin_parent_id=None, scope_override=None, slot="optimize", label=None, config_override=None): ...
    def rollout(self, key, snapshot_id, *, plan=None, task_ids=None, task_pool=None, repetitions=1, seed=None, temperature=None, grade=True, capture_rl_tokens=False, label=None, attempt=None): ...
    def retain(self, key, snapshot_id, *, parents, kind="promoted", evidence_ids=(), reason=""): ...
    def map_ops(self, key, specs, *, max_concurrency=None): ...
    def submit_compute(self, key, operator, *, request, target_snapshot_id=None, slot=None, role=None, label=None, config_override=None, resource_request=None, settle_cancelled=False): ...
    def submit_edit(self, key, base_snapshot, editor, *, request, origin_parent_id=None, scope_override=None, slot="optimize", label=None, config_override=None, settle_cancelled=False): ...
    def evaluate(self, key, snapshot_id, split, attempt=None, task_ids=None, *, repetitions=None, seed=None, label=None, raise_on_stop=None, **options): ...
    def evaluate_many(self, requests, *, parallelism): ...
    def gate_reports(self, attempt, parent, candidate, *, parent_report=None, score_train=True): ...
    def record_candidate(self, attempt, parent, mutation, report, *, additional_sources=(), reference_evaluations=()): ...
    def conclude_gate(self, attempt, parent, candidate, decision, reports, *, accept, admission=False, publish=True, evolution_round=None): ...
    def promote(self, snapshot_id, *, key): ...
    def finish(self, reason, versions): ...
    def finish_selected(self, reason, versions, selected, *, selected_evaluation=None, **fields): ...
    def work_stream(self, name, initial=(), *, window_size=None, max_staleness=None): ...
    def save_state(self, *, key, value): ...
    def load_state(self, key): ...
    def commit_candidate_decision(self, attempt, *, candidate_id, status, reason, candidate_evaluations, reference_evaluations=(), attachments=None, optimize_key=None): ...
    def finish_candidate_search(self, reason, *, retained_attempts, selected_attempt, evaluation_id, selected_evaluation=None): ...
```

| Group | Methods | Description |
| --- | --- | --- |
| Managed calls | `compute`, `edit`, `map_ops`, `submit_compute`, `submit_edit` | Dispatch and commit orthogonal primitive calls by stable logical `key` for crash recovery |
| Formal evaluation | `evaluate`, `evaluate_many`, `gate_reports` | Run Train/Validation evaluations (Test is sealed during orchestration) |
| Candidates and promotion | `record_candidate`, `conclude_gate`, `promote` | Record candidate provenance, Gate verdicts, and promotions |
| Streams and state | `work_stream`, `save_state`, `load_state` | Open completion-ordered recoverable work streams and persist state |
| Search terminal events | `commit_candidate_decision`, `finish_candidate_search`, `finish`, `finish_selected` | Publish custom verdicts and the final `selected_version` |

Minimal example:

```python
def run_round(runtime, ops, attempt, parent_id):
    sel = runtime.compute(f"{attempt}:select", ops["select"], role="select", slot="select", request=...)
    res = runtime.evaluate(f"{attempt}:val", parent_id, "val", attempt=attempt)
    return runtime.finish_selected("done", [sel.parent_id], sel.parent_id, selected_evaluation=res["evaluation_id"])
```

Related docs: [Run identity, commits, and recovery](../../explanation/execution-and-recovery.md) · [Develop Co-RSI](../../how-to/develop-corsi.md)
