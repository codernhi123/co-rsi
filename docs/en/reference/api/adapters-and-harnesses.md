# Adapters, evaluation, and model RSI contracts API

This reference covers public extension contracts for Harness backends, evaluation reports, Stage A/B artifact manifests, and Model RSI training/catalog ports. Internal loading and serialization helpers are excluded.

## [src/corsi/agents/registry.py](../../../../src/corsi/agents/registry.py)

### Harness

Declares how an Agent Harness prepares resources, executes tasks, runs its Worker, and validates candidates. The snippet and table focus on the primary extension fields; see source for optional niche hooks.

```python
@dataclass(frozen=True)
class Harness:
    resources: str
    task: str
    resource_manifest: str
    worker: str | None = None
    target: str = "corsi.adapters.targets.local:LocalTarget"
    candidate_check: str | None = None
    scoped_resource_check: str | None = None
    environment_setup: str | None = None
    environment_load: str | None = None
    environment_check: str | None = None
    container_entry: str | None = None
    container_worker_entry: str | None = None
    workspace_entry: str | None = None
    workspace_validate: str | None = None
    wire_api: str = "chat_completions"
    broker_worker: bool = False
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `resources` | `str` | Required | Callback (`module:func`) preparing initial candidate resources |
| `task` | `str` | Required | Task/Adapter reference executing one evaluation item |
| `resource_manifest` | `str` | Required | Path to the initial resource manifest |
| `worker` | `str \| None` | `None` | Default Worker class reference for diagnosis/editing |
| `target` | `str` | `LocalTarget` | Managed Target class executing candidates |
| `candidate_check` / `scoped_resource_check` | `str \| None` | `None` | Full candidate validation and Filter-scoped resource check |
| `environment_setup` / `environment_load` / `environment_check` | `str \| None` | `None` | Managed environment setup, metadata load, and readiness checks |
| `container_entry` / `container_worker_entry` | `str \| None` | `None` | Container Target and Worker entry points |
| `workspace_entry` / `workspace_validate` | `str \| None` | `None` | Git-workspace execution entry and pre-dispatch validator |
| `wire_api` / `broker_worker` | `str` / `bool` | `chat_completions` / `False` | Wire protocol and whether Worker runs via Broker |

### harness

Looks up a registered `Harness` specification by name.

```python
def harness(name)
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `name` | `str` | Required | Registered backend name (for example `liteagent`, `jiuwenswarm`) |

Returns: `Harness`. Raises: `KeyError` if unregistered.

### validate_scoped_resources

Validates a Scope view using the selected Harness's optional resource rules.

```python
def validate_scoped_resources(backend, files, changed, *, parent=None, editable=None)
```

### load_managed_environment

Reads a backend's prepared runtime paths without starting its interpreter.

```python
def load_managed_environment(backend, directory)
```

## [src/corsi/contracts/evaluation.py](../../../../src/corsi/contracts/evaluation.py)

### EvalReport

Complete result structure of one formal or probe evaluation (`TypedDict`).

```python
class EvalReport(TypedDict):
    run_id: str
    evaluation_id: str
    snapshot_id: str
    split: str
    conditions: EvaluationConditions
    items: list[TaskEvalResult]
    metrics: dict[str, float]
    complete: bool
    planned: int
    valid: int
    errors: int
    cancelled: int
    not_started: int
    coverage: float
    denominator: int
    missing_policy: str
    failure_scored: int
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `snapshot_id` / `split` | `str` | Required | Evaluated snapshot ID and split (`train` / `val` / `test`) |
| `conditions` | `EvaluationConditions` | Required | Frozen tasks, grader, metrics, and timeout conditions |
| `metrics` | `dict[str, float]` | Required | Aggregated metrics |
| `complete` | `bool` | Required | True when all planned items have a real grade or fixed failure score |
| `valid` / `coverage` | `int` / `float` | Required | Count and share of genuinely graded items |
| `failure_scored` | `int` | Required | Count of items settled with fixed failure scores |

### TaskEvalResult

Result of a single task and repetition (`TypedDict`).

```python
class TaskEvalResult(TypedDict):
    task_id: str
    repetition: int
    snapshot_id: str
    status: str
    scores: dict[str, float]
    calls: list[dict]
```

### EvaluationConditions

Frozen conditions checked before comparing two evaluation reports (`TypedDict`).

```python
class EvaluationConditions(TypedDict):
    tasks: list[list[str]]
    repetitions: int
    seed: int | None
    grader: str
    runtime: str
    primary_metric: str
    metrics: dict[str, MetricDefinition]
    failure_scores: dict[str, float]
    execution_timeout: float
    grading_timeout: float
```

## [src/corsi/contracts/records.py](../../../../src/corsi/contracts/records.py)

### ExecutionArtifact

Digest-verified metadata for one Stage A execution artifact (`TypedDict`).

```python
class ExecutionArtifact(TypedDict):
    id: int
    name: str
    required: bool
    length: int | None
    retained_bytes: int
    sha256: str | None
    complete: bool
    reason: str | None
```

### ExecutionArtifactManifest

Private manifest handed from Stage A execution to Stage B offline grading (`TypedDict`).

```python
class ExecutionArtifactManifest(TypedDict):
    run_id: str
    execution_id: str
    task_id: str
    visibility: Literal["private"]
    complete: bool
    artifacts: list[ExecutionArtifact]
```

## [src/corsi/contracts/model_rsi.py](../../../../src/corsi/contracts/model_rsi.py)

### TrainerPort

Port connecting external SFT, RL, or weight-merging backends.

```python
class TrainerPort(Protocol):
    def train(self, *, parent_ref: ModelRef, records: list[dict], recipe_config: TrainRecipeConfig, output_model_id: str, slice_scores_hint: dict[str, float] | None = None) -> TrainResult: ...
    def merge(self, *, parent_refs: tuple[ModelRef, ...], recipe_config: TrainRecipeConfig, output_model_id: str, slice_scores_hint: dict[str, float] | None = None) -> TrainResult: ...
```

| Name | Type | Default / Required | Description |
| --- | --- | --- | --- |
| `parent_ref` / `parent_refs` | `ModelRef` / `tuple[ModelRef, ...]` | Required | Read-only pointer(s) to parent weights |
| `records` | `list[dict]` | Required | Decontaminated training trajectory records |
| `recipe_config` | `TrainRecipeConfig` | Required | Method, optimizer, and early-stop configuration |
| `output_model_id` | `str` | Required | Identifier for the produced checkpoint |

Returns: `TrainResult`.

Minimal example:

```python
from corsi.contracts.model_rsi import TrainResult


class DummyTrainer:
    def train(self, *, parent_ref, records, recipe_config, output_model_id, slice_scores_hint=None) -> TrainResult:
        raise NotImplementedError("Invoke external SFT/RL backend and return TrainResult")

    def merge(self, *, parent_refs, recipe_config, output_model_id, slice_scores_hint=None) -> TrainResult:
        raise NotImplementedError("Merge checkpoints and return TrainResult")
```

### ModelCatalogReadPort

Read-only port for inspecting promoted model checkpoints and resolving weight blobs.

```python
class ModelCatalogReadPort(Protocol):
    def list_entries(self, *, promoted_only: bool = False) -> tuple[ModelCatalogEntry, ...]: ...
    def get(self, model_id: str) -> ModelCatalogEntry | None: ...
    def get_by_snapshot(self, snapshot_id: str) -> ModelCatalogEntry | None: ...
    def select_complementary(self, slice_keys: tuple[str, ...], *, top_k: int = 2) -> tuple[ModelCatalogEntry, ...]: ...
    def resolve_blob_path(self, blob_sha256: str) -> Path: ...
```

### ModelRef

Lightweight pointer stored inside snapshots referencing large weights in `BlobStore`.

```python
@dataclass(frozen=True)
class ModelRef:
    schema_version: int
    model_id: str
    base_model: str
    base_revision: str
    format: ModelFormat
    blob_sha256: str | None
    blob_size_bytes: int
    inference_protocol: InferenceProtocol
    inference_config_path: str
    parent_model_ids: tuple[str, ...]
    lineage_op: str
    train_dataset_sha256: str | None
    slice_scores_summary: dict[str, float]
```

### TrainRecipeConfig

Hyperparameters and method configuration for training and merging jobs.

```python
@dataclass(frozen=True)
class TrainRecipeConfig:
    method: TrainMethod
    finetune_type: FinetuneType
    learning_rate: float
    lr_scheduler: str
    warmup_ratio: float
    global_batch_size: int
    max_seq_len: int
    num_epochs: float
    max_steps: int | None
    save_every_steps: int
    early_stop_train_holdout_ratio: float
    bf16: bool
    bidirectional_full_attn: bool
    layout_mode: str
    rl_group_size: int
    rl_sft_replay_coef: float
    rl_kl_ref_coef: float
    merge_sources: tuple[tuple[str, float], ...]
    ties_density: float
    lora_rank: int
    lora_alpha: int
    extra_knobs: dict[str, object]
```

### TrainResult

Returned receipt and checkpoint reference for one train or merge job.

```python
@dataclass(frozen=True)
class TrainResult:
    model_ref: ModelRef
    job_fingerprint: str
    resumed_from_step: int
    completed_steps: int
    train_loss: float
    early_stop_metric: float | None
    compute_usage: TrainingComputeUsage
    decontamination: DecontaminationReceipt | None
    metrics: dict[str, float]
```

### TrainingComputeUsage

Compute usage receipt covering GPU seconds, steps, peak VRAM, and device count.

```python
@dataclass(frozen=True)
class TrainingComputeUsage:
    gpu_seconds: float
    train_steps: int
    peak_vram_mb: float
    device_count: int
```

### DecontaminationReceipt

Verification receipt recording overlap removal against held-out splits.

```python
@dataclass(frozen=True)
class DecontaminationReceipt:
    checked_count: int
    removed_count: int
    kept_count: int
    removed_sample_ids: tuple[str, ...]
    dataset_sha256: str
    ngram_size: int
```

Related docs: [Configure and run Model RSI](../../how-to/configure/model-rsi.md) · [Configure LiteAgent resources](../../how-to/configure/liteagent.md) · [Evaluation and comparison](../../explanation/evaluation-and-comparison.md)
