# Operators and managed runtime API

This reference documents the public extension SPIs for algorithm and orchestration authors: the six operator ABCs, context and capability protocols, stage data models, and core `OrchestrationRuntime` methods. Internal scheduling and encoding helpers are intentionally excluded.

## [src/corsi/contracts/interfaces.py](../../../../src/corsi/contracts/interfaces.py)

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
    def diagnose(self, parent: ScopeView, rollout: EvalReport, ctx: DiagnoseContext) -> DiagnosisReport: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `provided_plan_formats` | `tuple[str, ...]` | `()` | Format tags guaranteed for `DiagnosisReport.plan` |
| `parent` | `ScopeView` | Required | Scope-filtered read-only view of parent files |
| `rollout` | `EvalReport` | Required | Public Train feedback report |
| `ctx` | `DiagnoseContext` | Required | Model calls, history query, and recording hooks |

Returns: `DiagnosisReport`.

### OptimizeOperator

Edits candidate files through the Scope-enforced `CandidateWorkspace`.

```python
class OptimizeOperator(ABC):
    required_plan_format: str | None
    def optimize(self, candidate: CandidateWorkspace, diagnosis: DiagnosisReport, ctx: OptimizeContext) -> None: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `required_plan_format` | `str \| None` | `None` | Plan format required from the paired `DiagnoseOperator` |
| `candidate` | `CandidateWorkspace` | Required | Permission-checked candidate workspace |
| `diagnosis` | `DiagnosisReport` | Required | Upstream diagnosis report |
| `ctx` | `OptimizeContext` | Required | History, model, trainer, and history-query ports |

Returns: `None`; the substrate computes and verifies the real diff before sealing a snapshot.

### FilterOperator

Screens candidates after the substrate enforces hard `Scope` rules.

```python
class FilterOperator(ABC):
    def check(self, parent: ScopeView, candidate: ScopeView, diff: tuple[FileChange, ...], rollout: EvalReport, ctx: FilterContext) -> Decision: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `parent` | `ScopeView` | Required | Visible parent files |
| `candidate` | `ScopeView` | Required | Visible candidate files |
| `diff` | `tuple[FileChange, ...]` | Required | Substrate-verified file changes |
| `rollout` | `EvalReport` | Required | Parent Train feedback |
| `ctx` | `FilterContext` | Required | Scope spec, change history, and `TrainProbe` |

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
    def summarize(self, evidence: ExperienceInput, ctx: ExperienceContext) -> ExperienceSummary: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `evidence` | `ExperienceInput` | Required | Public attempt evidence |
| `ctx` | `ExperienceContext` | Required | Model calls and recording callback |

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

### TrainProbe

Lets `FilterOperator` probe allowed snapshots on permitted Train tasks.

```python
class TrainProbe(Protocol):
    def run(self, snapshot_id: str, task_ids: tuple[str, ...]) -> EvalReport: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `snapshot_id` | `str` | Required | Permitted parent or candidate snapshot ID |
| `task_ids` | `tuple[str, ...]` | Required | Permitted Train task IDs only |

Returns: Probe `EvalReport` (Validation and Test access is rejected).

### HistoryQuery

Reads existing run evidence within Scope and feedback rules.

```python
class HistoryQuery(Protocol):
    def query(self, request: dict) -> dict: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `request` | `dict` | Required | Query type (`candidates`, `evaluation`, `snapshot_view`, `execution_artifacts`) and parameters |

Returns: Redacted public evidence dict; Test and private grading data are rejected.

### DiagnoseContext

Read-only capability context passed to `DiagnoseOperator.diagnose`.

```python
@dataclass(frozen=True, kw_only=True)
class DiagnoseContext(OperatorContext):
    experiences: tuple[dict, ...] = ()
    record: Callable[[str, object], None] | None = None
    model: ModelCalls | None = None
    ask: Callable[[str], str] | None = None
    history: HistoryQuery | None = None
    model_catalog: ModelCatalogReadPort | None = None
```

### OptimizeContext

Capability context passed to `OptimizeOperator.optimize`.

```python
@dataclass(frozen=True, kw_only=True)
class OptimizeContext(OperatorContext):
    experiences: tuple[dict, ...] = ()
    history: tuple[AttemptSummary, ...] = ()
    record: Callable[[str, object], None] | None = None
    model: ModelCalls | None = None
    ask: Callable[[str], str] | None = None
    model_catalog: ModelCatalogReadPort | None = None
    trainer: TrainerPort | None = None
    history_query: HistoryQuery | None = None
```

### ExperienceContext

Capability context passed to `ExperienceOperator.summarize`.

```python
@dataclass(frozen=True, kw_only=True)
class ExperienceContext(OperatorContext):
    record: Callable[[str, object], None] | None = None
    model: ModelCalls | None = None
```

### FilterContext

Capability context passed to `FilterOperator.check`.

```python
@dataclass(frozen=True, kw_only=True)
class FilterContext(OperatorContext):
    scope: ScopeSpec | None = None
    history: tuple[ChangeSummary, ...] = ()
    probe: TrainProbe | None = None
    record: Callable[[str, object], None] | None = None
    model: ModelCalls | None = None
```

### GateContext

Capability context passed to `GateOperator.decide`, adding an optional `record` callback to `OperatorContext`.

```python
@dataclass(frozen=True, kw_only=True)
class GateContext(OperatorContext):
    record: Callable[[str, object], None] | None = None
```

## [src/corsi/contracts/models.py](../../../../src/corsi/contracts/models.py)

### OperatorContext

Immutable base class for all stage operator contexts.

```python
@dataclass(frozen=True, kw_only=True)
class OperatorContext:
    call_id: str
    config: Mapping[str, str | int | float | bool | None]
    inputs: Mapping[str, object]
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

## [src/corsi/orchestration/runtime.py](../../../../src/corsi/orchestration/runtime.py)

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
    def call(self, operator, *, stage_input, key, adapt_inputs=None): ...
    def map(self, operator, *, inputs, keys, batch_key=None, max_concurrency=None): ...
    def submit_call(self, operator, *, stage_input, key, adapt_inputs=None): ...
    def evaluate(self, key, snapshot_id, split, attempt=None, task_ids=None, **options): ...
    def evaluate_many(self, requests, *, parallelism): ...
    def gate_reports(self, attempt, parent, candidate, *, parent_report=None, score_train=True): ...
    def record_candidate(self, attempt, parent, mutation, report, *, additional_sources=(), reference_evaluations=()): ...
    def conclude_gate(self, attempt, parent, candidate, decision, reports, *, accept, admission=False, publish=True, evolution_round=None): ...
    def promote(self, snapshot_id, *, key): ...
    def finish(self, reason, versions): ...
    def finish_selected(self, reason, versions, selected, *, selected_evaluation=None, **fields): ...
    def search(self, name, initial, *, window_size=None, max_staleness=None): ...
    def save_state(self, *, key, value): ...
    def load_state(self, key): ...
    def commit_candidate_decision(self, attempt, *, candidate_id, status, reason, candidate_evaluations, reference_evaluations=(), attachments=None, optimize_key=None): ...
    def finish_candidate_search(self, reason, *, retained_attempts, selected_attempt, evaluation_id): ...
```

| Group | Methods | Description |
| --- | --- | --- |
| Managed calls | `call`, `map`, `submit_call` | Dispatch and commit stage calls by stable logical `key` for crash recovery |
| Formal evaluation | `evaluate`, `evaluate_many`, `gate_reports` | Run Train/Validation evaluations (Test is sealed during orchestration) |
| Candidates and promotion | `record_candidate`, `conclude_gate`, `promote` | Record candidate provenance, Gate verdicts, and promotions |
| Streams and state | `search`, `save_state`, `load_state` | Open completion-ordered recoverable decision streams and persist state |
| Search terminal events | `commit_candidate_decision`, `finish_candidate_search`, `finish`, `finish_selected` | Publish custom verdicts and the final `selected_version` |

Minimal example:

```python
def run_round(runtime, ops, attempt, parent_id):
    sel = runtime.call(ops.select, stage_input=..., key=f"{attempt}:select")
    res = runtime.evaluate(f"{attempt}:val", parent_id, "val", attempt=attempt)
    return runtime.finish_selected("done", [sel.parent_id], sel.parent_id, selected_evaluation=res["evaluation_id"])
```

Related docs: [Run identity, commits, and recovery](../../explanation/execution-and-recovery.md) · [Develop Co-RSI](../../how-to/develop-corsi.md)
