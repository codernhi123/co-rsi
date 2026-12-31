# 算子契约与受管运行时 API

本页收录面向算法与编排扩展开发者的公开 SPI：六类阶段算子抽象基类、上下文与能力协议、阶段数据模型及 `OrchestrationRuntime` 关键方法。内部调度与编码辅助函数不收录在此页。

## [corsi/contracts/interfaces.py](../../../../corsi/contracts/interfaces.py)

### SelectOperator

决定本轮演进使用的一个或多个父版本。

```python
class SelectOperator(ABC):
    def select(self, versions: tuple[VersionSummary, ...], history: tuple[AttemptSummary, ...], ctx: OperatorContext) -> Selection | ParentSelection: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `versions` | `tuple[VersionSummary, ...]` | 必填 | 当前可选的历史版本集合 |
| `history` | `tuple[AttemptSummary, ...]` | 必填 | 历次尝试摘要（含失败尝试） |
| `ctx` | `OperatorContext` | 必填 | 阶段调用上下文与算子配置 |

返回：`Selection`（单父本）或 `ParentSelection`（多父本，附带各自选择理由）。

### RolloutOperator

规划本轮 Train 任务执行范围，或请求复用已有兼容评测结果。

```python
class RolloutOperator(ABC):
    def plan_rollout(self, parent: VersionSummary, train_tasks: tuple[TrainTask, ...], cached_results: tuple[CachedRollout, ...], ctx: OperatorContext) -> RolloutPlan: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `parent` | `VersionSummary` | 必填 | 本轮父版本摘要 |
| `train_tasks` | `tuple[TrainTask, ...]` | 必填 | 可用训练集任务池 |
| `cached_results` | `tuple[CachedRollout, ...]` | 必填 | 历史可复用的 Train 评测记录 |
| `ctx` | `OperatorContext` | 必填 | 阶段调用上下文 |

返回：`RolloutPlan`（待执行任务 ID 列表或可复用评测 ID）。

### DiagnoseOperator

只读分析父本可见文件与公开 Train 反馈，产出结构化诊断报告。

```python
class DiagnoseOperator(ABC):
    provided_plan_formats: tuple[str, ...]
    def diagnose(self, parent: ScopeView, rollout: EvalReport, ctx: OperatorContext) -> DiagnosisReport: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `provided_plan_formats` | `tuple[str, ...]` | `()` | 该算子承诺在 `DiagnosisReport.plan` 中输出的格式标识 |
| `parent` | `ScopeView` | 必填 | 按当前 Scope 过滤后的父本只读文件视图 |
| `rollout` | `EvalReport` | 必填 | 本轮公开 Train 反馈 |
| `ctx` | `OperatorContext` | 必填 | 统一上下文，含只读 `StateView`、模型/Agent 端口与 `record` 回调 |

返回：`DiagnosisReport`。

### OptimizeOperator

通过受 `Scope` 约束的 `CandidateWorkspace` 生成候选文件修改。

```python
class OptimizeOperator(ABC):
    def optimize(self, candidate: CandidateWorkspace, diagnosis: DiagnosisReport, ctx: OperatorContext) -> None: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `candidate` | `CandidateWorkspace` | 必填 | 受权限约束的候选编辑工作区 |
| `diagnosis` | `DiagnosisReport` | 必填 | 上游诊断报告 |
| `ctx` | `OperatorContext` | 必填 | 统一上下文，含 `StateView`、模型、Agent 与训练器端口 |

返回：`None`；实际改动由底座通过文件差异校验后封存为候选快照。

### FilterOperator

在底座硬性 `Scope` 校验通过后，执行前置候选快筛。

```python
class FilterOperator(ABC):
    def check(self, parent: ScopeView, candidate: ScopeView, diff: tuple[FileChange, ...], rollout: EvalReport, ctx: OperatorContext) -> Decision: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `parent` | `ScopeView` | 必填 | 父本可见文件视图 |
| `candidate` | `ScopeView` | 必填 | 候选可见文件视图 |
| `diff` | `tuple[FileChange, ...]` | 必填 | 底座计算出的真实文件差异 |
| `rollout` | `EvalReport` | 必填 | 父本 Train 反馈 |
| `ctx` | `OperatorContext` | 必填 | 统一上下文，含只读 `StateView` 与 `record` 回调 |

返回：`Decision(accepted, reason)`。

最小示例：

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

依据可比较的正式评测报告作出纯逻辑准入裁决。

```python
class GateOperator(ABC):
    def decide(self, candidate_val: EvalReport, parent_val: EvalReport, ctx: OperatorContext) -> Decision: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `candidate_val` | `EvalReport` | 必填 | 候选版本的正式 Validation 报告 |
| `parent_val` | `EvalReport` | 必填 | 父版本的正式 Validation 报告 |
| `ctx` | `OperatorContext` | 必填 | 阶段调用上下文 |

返回：`Decision(accepted, reason)`；禁止在 `Gate` 内写正式状态。

### ExperienceOperator

从公开证据中提炼可跨轮复用的经验摘要。

```python
class ExperienceOperator(ABC):
    def summarize(self, evidence: ExperienceInput, ctx: OperatorContext) -> ExperienceSummary: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `evidence` | `ExperienceInput` | 必填 | 公开尝试证据输入 |
| `ctx` | `OperatorContext` | 必填 | 统一上下文，含模型调用与记录回调 |

返回：`ExperienceSummary`。

### PairwiseEvaluator

可选的 `evaluation.pairwise` 扩展端口，直接对比父本与候选快照。

```python
class PairwiseEvaluator(ABC):
    def compare(self, parent: str, candidate: str, *, context: dict) -> dict: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `parent` | `str` | 必填 | 父本快照 ID |
| `candidate` | `str` | 必填 | 候选快照 ID |
| `context` | `dict` | 必填 | 冻结 Benchmark 准备上下文 |

返回：含字符串 `outcome` 字段的 JSON 对象（可选 `token_usage` 计入 `grading_usage`）。

### PairedGateOperator

配置了 `PairwiseEvaluator` 时使用的可选 Gate 协议。

```python
class PairedGateOperator(Protocol):
    def decide_paired(self, candidate_gate: EvalReport, parent_gate: EvalReport, pairwise: dict, ctx: OperatorContext) -> Decision: ...
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `candidate_gate` | `EvalReport` | 必填 | 候选评测报告 |
| `parent_gate` | `EvalReport` | 必填 | 父本评测报告 |
| `pairwise` | `dict` | 必填 | `PairwiseEvaluator.compare` 的归档结果 |
| `ctx` | `OperatorContext` | 必填 | 阶段调用上下文 |

返回：`Decision(accepted, reason)`。

### CandidateWorkspace

面向 `OptimizeOperator` 的受限候选工作区协议。

```python
class CandidateWorkspace(Protocol):
    parent_id: str
    def list_paths(self) -> tuple[str, ...]: ...
    def access(self, path: str) -> str: ...
    def read_bytes(self, path: str) -> bytes: ...
    def write_bytes(self, path: str, content: bytes) -> None: ...
    def delete(self, path: str) -> None: ...
```

| 成员 | 类型 / 签名 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `parent_id` | `str`（只读属性） | － | 物化当前工作区的父快照 ID |
| `list_paths` | `() -> tuple[str, ...]` | － | 返回当前 Scope 下可见路径 |
| `access` | `(path: str) -> str` | － | 返回 `editable`、`readonly` 或 `no_access` |
| `read_bytes` | `(path: str) -> bytes` | － | 读取可见文件；不可访问路径直接拒绝 |
| `write_bytes` | `(path: str, content: bytes) -> None` | － | 仅允许写入 `Editable` 路径 |
| `delete` | `(path: str) -> None` | － | 仅允许删除已有 `Editable` 路径 |

### ModelCalls

已绑定底座用量归因的模型调用协议。

```python
class ModelCalls(Protocol):
    def invoke(self, **kwargs) -> object: ...
    def stream(self, **kwargs) -> AsyncIterator[object]: ...
```

| 方法 | 说明 |
| --- | --- |
| `invoke(**kwargs)` | 异步调用绑定模型，用量自动归属当前算子操作 |
| `stream(**kwargs)` | 流式读取绑定模型输出并归属用量 |

## [corsi/contracts/models.py](../../../../corsi/contracts/models.py)

### OperatorContext

所有算子共用的不可变统一上下文，不再区分 `DiagnoseContext` / `OptimizeContext` / `FilterContext` / `GateContext` / `ExperienceContext` 等阶段子类，亦不再携带 `inputs` 字典。跨算子扩展参数统一通过带类型的请求 dataclass（如 `SelectInput` / `DiagnoseInput` / `EditTask` / `FilterInput` / `GateInput` 或 `@wire_dataclass` 注册类型）传递；历史记录、洞察与公开 Train 报告统一通过 `ctx.state`（`StateView`）按角色权限读取。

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

单父本 `SelectOperator` 返回值。

```python
@dataclass(frozen=True)
class Selection:
    parent_id: str
```

### ParentSelection

多父本 `SelectOperator` 返回值，`parent_ids` 与 `reasons` 一一对应。

```python
@dataclass(frozen=True)
class ParentSelection:
    parent_ids: tuple[str, ...]
    reasons: tuple[str, ...]
```

### RolloutPlan

`RolloutOperator` 输出的 Train 采样计划。

```python
@dataclass(frozen=True)
class RolloutPlan:
    task_ids: tuple[str, ...]
    reuse_result_id: str | None = None
```

### DiagnosisReport

`DiagnoseOperator` 输出的结构化诊断结果。

```python
@dataclass(frozen=True)
class DiagnosisReport:
    parent_snapshot_id: str
    summary: str
    findings: tuple[DiagnosticFinding, ...] = ()
    plan: str | None = None
```

### Decision

`FilterOperator` 与 `GateOperator` 的统一裁决对象。

```python
@dataclass(frozen=True)
class Decision:
    accepted: bool
    reason: str
```

### ScopeSpec

工作区读写权限规则规格，按 `NoAccess > Readonly > Editable` 解析。

```python
@dataclass(frozen=True)
class ScopeSpec:
    editable_globs: tuple[str, ...]
    readonly_globs: tuple[str, ...]
    no_access_globs: tuple[str, ...]
    allow_executable_agent_config: tuple[str, ...] = ()
```

### ScopeView

按 Scope 过滤后的不可变快照文件视图。

```python
@dataclass(frozen=True)
class ScopeView:
    snapshot_id: str
    files: Mapping[str, bytes]
```

### FileChange

底座计算的单个文件真实差异项。

```python
@dataclass(frozen=True)
class FileChange:
    path: str
    kind: Literal["added", "modified", "deleted"]
```

### VersionSummary

供 `SelectOperator` 评估的历史版本摘要。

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

单次尝试的状态、父子快照与失败阶段摘要。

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

并发或异步提交的受管调用返回包装。

```python
@dataclass(frozen=True)
class CallResult:
    key: str
    value: object = None
    error: Exception | None = None
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `key` | `str` | 必填 | 提交时使用的逻辑调用键 |
| `value` | `object` | `None` | 成功返回值 |
| `error` | `Exception \| None` | `None` | 失败异常；可用 `failed` 属性判定 |

### OrchestrationRuntime

自定义编排器发起受管阶段调用、评测、决策流与版本提交的核心运行时。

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

| 方法分组 | 核心方法 | 说明 |
| --- | --- | --- |
| 受管算子调用 | `compute`、`edit`、`map_ops`、`submit_compute`、`submit_edit` | 以稳定逻辑键 `key` 派发并提交正交原语调用，恢复时自动复用已提交结果 |
| 正式评测 | `evaluate`、`evaluate_many`、`gate_reports` | 在受管底座上执行 Train/Validation 评测（编排期拒绝访问 Test） |
| 候选与晋升 | `record_candidate`、`conclude_gate`、`promote` | 登记候选来源、记录 Gate 裁决并正式晋升版本 |
| 决策流与状态 | `work_stream`、`save_state`、`load_state` | 打开按完成顺序推进的可恢复工作流并持久化编排器状态 |
| 搜索裁决与终态 | `commit_candidate_decision`、`finish_candidate_search`、`finish`、`finish_selected` | 发布自定义裁决状态（如 `dead`/`specialist`）及最终选中版本 |

最小示例：

```python
def run_round(runtime, ops, attempt, parent_id):
    sel = runtime.compute(f"{attempt}:select", ops["select"], role="select", slot="select", request=...)
    res = runtime.evaluate(f"{attempt}:val", parent_id, "val", attempt=attempt)
    return runtime.finish_selected("done", [sel.parent_id], sel.parent_id, selected_evaluation=res["evaluation_id"])
```

相关原理与指南：[运行身份、提交与恢复](../../explanation/execution-and-recovery.md) · [开发 Co-RSI](../../how-to/develop-corsi.md)
