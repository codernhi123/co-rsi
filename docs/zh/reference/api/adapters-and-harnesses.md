# 适配器、评测与模型演进契约 API

本页收录面向 Harness、Benchmark 与 Model RSI 扩展开发者的公开契约：`Harness` 描述符、评测报告结构以及模型训练/目录端口。内部加载与序列化辅助函数不收录在此页。

## [src/corsi/agents/registry.py](../../../../src/corsi/agents/registry.py)

### Harness

声明一个 Agent Harness 后端如何准备资源、执行任务、运行 Worker 与校验候选。完整字段列表见源码定义；下表按职责分组列出扩展最常用的字段。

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

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `resources` | `str` | 必填 | 准备初始候选资源的回调引用（`module:func`） |
| `task` | `str` | 必填 | 执行单题评估的 Task/Adapter 引用 |
| `resource_manifest` | `str` | 必填 | 声明初始资源文件的清单路径 |
| `worker` | `str \| None` | `None` | 执行诊断或编辑的默认 Worker 类引用 |
| `target` | `str` | `LocalTarget` | 托管执行候选的 Target 类引用 |
| `candidate_check` / `scoped_resource_check` | `str \| None` | `None` | 完整候选加载校验与 Filter 可见资源规则校验 |
| `environment_setup` / `environment_load` / `environment_check` | `str \| None` | `None` | 受管环境安装、规划元数据读取与就绪检查入口 |
| `container_entry` / `container_worker_entry` | `str \| None` | `None` | 容器内 Target 与 Worker 执行入口 |
| `workspace_entry` / `workspace_validate` | `str \| None` | `None` | Git 工作目录任务执行入口与派发前校验 |
| `wire_api` / `broker_worker` | `str` / `bool` | `chat_completions` / `False` | 模型协议类型及是否通过 Broker 启动 Worker |

### harness

按名称查询已注册的 `Harness` 规格。

```python
def harness(name)
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `name` | `str` | 必填 | 已注册的后端名（如 `liteagent`、`jiuwenswarm`） |

返回：`Harness` 实例。异常：名称未注册时抛出 `KeyError`。

### validate_scoped_resources

使用所选 Harness 注册的规则校验 `Scope` 可见资源视图。

```python
def validate_scoped_resources(backend, files, changed, *, parent=None, editable=None)
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `backend` | `str` | 必填 | Harness 名称 |
| `files` | `Mapping[str, bytes]` | 必填 | 当前可见文件映射 |
| `changed` | `Iterable[str]` | 必填 | 发生变更的路径集合 |
| `parent` / `editable` | 可选 | `None` | 父本文件映射与可编辑路径集合 |

### load_managed_environment

在不启动目标解释器的前提下，读取已准备好的受管环境元数据与路径。

```python
def load_managed_environment(backend, directory)
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `backend` | `str` | 必填 | Harness 名称 |
| `directory` | `str \| Path` | 必填 | 受管环境根目录 |

## [src/corsi/contracts/evaluation.py](../../../../src/corsi/contracts/evaluation.py)

### EvalReport

单次正式或探针评测的完整结果结构（`TypedDict`）。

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

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `snapshot_id` / `split` | `str` | 必填 | 被测快照 ID 与划分（`train` / `val` / `test`） |
| `conditions` | `EvaluationConditions` | 必填 | 冻结的任务成员、评分器、指标与超时条件 |
| `metrics` | `dict[str, float]` | 必填 | 汇总后的指标字典 |
| `complete` | `bool` | 必填 | 是否全部计划项均已获得实际判分或固定失败分 |
| `valid` / `coverage` | `int` / `float` | 必填 | 获得实际判分的条目数与覆盖比例 |
| `failure_scored` | `int` | 必填 | 按预设失败分结算的条目数 |

### TaskEvalResult

单题单次重复的评测结果条目（`TypedDict`）。

```python
class TaskEvalResult(TypedDict):
    task_id: str
    repetition: int
    snapshot_id: str
    status: str
    scores: dict[str, float]
    calls: list[dict]
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `task_id` / `repetition` | `str` / `int` | 必填 | 题目 ID 与重复序号 |
| `status` | `str` | 必填 | 执行与判分终态 |
| `scores` | `dict[str, float]` | 必填 | 各指标得分 |
| `calls` | `list[dict]` | 必填 | 可信计量与调用摘要列表 |

### EvaluationConditions

决定两份评测报告是否可比较的冻结条件（`TypedDict`）。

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

Stage A 单项执行产物的校验描述（`TypedDict`）。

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

Stage A 向 Stage B 离线判分交接的私有产物清单（`TypedDict`）。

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

对接外部微调、强化学习或权重合并引擎的标准训练端口。

```python
class TrainerPort(Protocol):
    def train(self, *, parent_ref: ModelRef, records: list[dict], recipe_config: TrainRecipeConfig, output_model_id: str, slice_scores_hint: dict[str, float] | None = None) -> TrainResult: ...
    def merge(self, *, parent_refs: tuple[ModelRef, ...], recipe_config: TrainRecipeConfig, output_model_id: str, slice_scores_hint: dict[str, float] | None = None) -> TrainResult: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `parent_ref` / `parent_refs` | `ModelRef` / `tuple[ModelRef, ...]` | 必填 | 父模型或合并源模型的只读指针 |
| `records` | `list[dict]` | 必填 | 经去污染处理的训练轨迹记录 |
| `recipe_config` | `TrainRecipeConfig` | 必填 | 超参数、方法与早停配置 |
| `output_model_id` | `str` | 必填 | 产出模型标识 |

返回：`TrainResult`。

最小示例：

```python
from corsi.contracts.model_rsi import TrainerPort, TrainResult


class DummyTrainer:
    def train(self, *, parent_ref, records, recipe_config, output_model_id, slice_scores_hint=None) -> TrainResult:
        raise NotImplementedError("Invoke external SFT/RL backend and return TrainResult")

    def merge(self, *, parent_refs, recipe_config, output_model_id, slice_scores_hint=None) -> TrainResult:
        raise NotImplementedError("Merge checkpoints and return TrainResult")
```

### ModelCatalogReadPort

供算子只读检索历史模型及其权重文件的目录端口。

```python
class ModelCatalogReadPort(Protocol):
    def list_entries(self, *, promoted_only: bool = False) -> tuple[ModelCatalogEntry, ...]: ...
    def get(self, model_id: str) -> ModelCatalogEntry | None: ...
    def get_by_snapshot(self, snapshot_id: str) -> ModelCatalogEntry | None: ...
    def select_complementary(self, slice_keys: tuple[str, ...], *, top_k: int = 2) -> tuple[ModelCatalogEntry, ...]: ...
    def resolve_blob_path(self, blob_sha256: str) -> Path: ...
```

### ModelRef

存入快照清单、指向 `BlobStore` 大权重对象的轻量指针。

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

模型训练与合并超参数配置对象。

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

单次训练或合并任务返回的结果与证据回执。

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

训练算力消耗计量（GPU 秒、步数、峰值显存与卡数）。

```python
@dataclass(frozen=True)
class TrainingComputeUsage:
    gpu_seconds: float
    train_steps: int
    peak_vram_mb: float
    device_count: int
```

### DecontaminationReceipt

训练数据相对于验证集与盲测集的去污染核验回执。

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

相关指南与参考：[配置与运行模型参数演进](../../how-to/configure/model-rsi.md) · [配置 LiteAgent 候选资源](../../how-to/configure/liteagent.md) · [评估、版本比较与结果解释](../../explanation/evaluation-and-comparison.md)
