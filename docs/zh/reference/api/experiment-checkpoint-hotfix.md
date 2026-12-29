# 实验装配、检查点与热修复 Python API

本页收录面向脚本与平台集成开发者的稳定 Python 入口：实验加载/规划/准备、检查点分支、算法检查点基类、`ModelRef` 读取、轮间热修复与 `ScopeGuard`。内部 CLI 排版与哈希辅助函数不收录在此页。

## [corsi/application/experiment.py](../../../../corsi/application/experiment.py)

### load_experiment

加载单个规范 YAML 实验配置（不含顶层 `schema_version`）。

```python
def load_experiment(path, *, content=None, pythonpath_override=None)
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `path` | `str \| Path` | 必填 | YAML 配置文件路径（相对路径以此为基准解析） |
| `content` | `str \| None` | `None` | 可选的已读取 YAML 文本 |

异常：配置非法或使用已移除字段时抛出 `ExperimentError`。

### validate_experiment

校验实验配置并准备运行所需的有效参数与组件绑定。

```python
def validate_experiment(path, destination, *, run_dir=None, dataset_cache=None, offline=False, cancelled=..., frozen=None, operation=None, transfer=None, pythonpath_override=None)
```

### plan_experiment

在不创建输出目录的前提下，编译并预览实验计划。

```python
def plan_experiment(path, destination, *, frozen=None, operation=None, transfer=None, cancelled=...)
```

最小示例：

```python
from corsi.application.experiment import plan_experiment

plan = plan_experiment("examples/searchqa/recipe.yaml", "/tmp/preview-run")
```

### prepare_experiment

创建运行目录、冻结数据集切分与运行身份。

```python
def prepare_experiment(path, destination, *, dataset_cache=None, offline=False, transfer=None, cancelled=...)
```

### effective_experiment_config

将完整作者配置投影到指定操作模式（如基线评测或演进）的有效配置。

```python
def effective_experiment_config(config, operation)
```

### ExperimentError

实验配置加载、校验或准备失败时抛出的异常类。

```python
class ExperimentError(ValueError): ...
```

## [corsi/kernel/checkpoint/branch.py](../../../../corsi/kernel/checkpoint/branch.py)

### BranchPlan

历史分支预览与创建共用的不可变分支计划对象。

```python
@dataclass(frozen=True)
class BranchPlan:
    source: object
    recipe: object
    config: object
    state: object
    prepared: object
    pricing: object
    snapshots: object
    root_id: object
    reports: object
    summary: object
```

### preview

预览从历史检查点分叉后的有效配置与继承状态，不写入目标目录。

```python
def preview(directory, *, selection, overrides=None, output=None, base_dir=None, pythonpath_override=None)
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `directory` | `str \| Path` | 必填 | 原运行根目录 |
| `selection` | `str \| dict` | 必填 | 源检查点或历史候选选择条件 |
| `overrides` | `Mapping \| None` | `None` | 新分支允许覆盖的配置映射 |
| `output` | `str \| Path \| None` | `None` | 预估的新分支输出目录 |
| `base_dir` | `str \| Path \| None` | `None` | 解析覆盖配置相对路径的基准目录 |
| `pythonpath_override` | `Sequence[str \| Path] \| None` | `None` | 可选的临时工作区模块路径覆盖（不写入冻结身份） |

### create

基于历史检查点创建独立分支目录，原运行字节保持不变。

```python
def create(directory, output, *, selection, overrides=None, base_dir=None, cancelled=..., pythonpath_override=None)
```

最小示例：

```python
from corsi.kernel.checkpoint.branch import create, preview

plan = preview("runs/source", selection="latest")
create("runs/source", "runs/branch-v2", selection="latest")
```

## [corsi/kernel/checkpoint/algorithm.py](../../../../corsi/kernel/checkpoint/algorithm.py)

### BaseCheckpoint

自定义算法实现轮末检查点导出、恢复与分支兼容的基类。

```python
class BaseCheckpoint:
    def lineage_mode(self, diagnosis_history): ...
    @staticmethod
    def dump(state, *, index=0, baseline="baseline"): ...
    def load(self, payload, version): ...
    @staticmethod
    def plan_import(state, context): ...
    @staticmethod
    def display(state): ...
    @staticmethod
    def witness_id(completed_round): ...
    @staticmethod
    def decision_rounds(archive): ...
    def projections(self, archive): ...
    @staticmethod
    def round_number(node, match, decisions): ...
```

### JsonCheckpoint

未声明专用检查点模块时的默认 JSON 状态序列化实现。

```python
class JsonCheckpoint(BaseCheckpoint): ...
```

## [corsi/kernel/checkpoint/model_ref.py](../../../../corsi/kernel/checkpoint/model_ref.py)

### load_model_ref

从快照文件映射中解析并校验 `ModelRef` 权重指针。

```python
def load_model_ref(files)
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `files` | `Mapping[str, bytes]` | 必填 | 包含 `model/checkpoint_ref.json` 的快照文件映射 |

## [corsi/application/hotfix.py](../../../../corsi/application/hotfix.py)

### inspect

读取运行目录当前已应用的修订水位与排队中的热修复请求。

```python
def inspect(directory)
```

### configuration

按指定修订水位解析当前生效的 Recipe 配置。

```python
def configuration(directory, *, revisions=None)
```

### preview

在不发布请求或归档记录的前提下校验补丁并返回前后差异。

```python
def preview(directory, patch, *, expected_revision=None, pythonpath_override=None)
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `directory` | `str \| Path` | 必填 | Experiment 根目录或 Recipe 运行目录 |
| `patch` | `Mapping` | 必填 | 基于装配后 Recipe 字段的修订补丁 |
| `expected_revision` | `int \| None` | `None` | 乐观锁期望修订号；不匹配时拒绝 |
| `pythonpath_override` | `Sequence[str \| Path] \| None` | `None` | 可选的临时工作区模块路径覆盖 |

### submit

提交经校验的热修复补丁；无效补丁不产生任何请求或归档记录。

```python
def submit(directory, patch, *, reason="", expected_revision=None, pythonpath_override=None)
```

最小示例：

```python
from corsi.run import hotfix

state = hotfix.inspect("runs/my-experiment")
diff = hotfix.preview("runs/my-experiment", {"loop": {"max_attempts": 10}}, expected_revision=state["revision"])
hotfix.submit("runs/my-experiment", {"loop": {"max_attempts": 10}}, reason="extend budget", expected_revision=state["revision"])
```

## [corsi/substrate/storage/scope_guard.py](../../../../corsi/substrate/storage/scope_guard.py)

### ScopeGuard

单次尝试内固定的路径权限校验器（规则变更需新建实例）。

```python
@dataclass(frozen=True)
class ScopeGuard:
    spec: ScopeSpec
    guardrail_globs: tuple[str, ...] = ()
    def tier_of(self, path: str) -> Literal[1, 2, 3]: ...
    def resolve(self, path: str) -> FileAccess: ...
    def visible_paths(self, paths: Iterable[str], *, warn: bool = True) -> tuple[str, ...]: ...
    def violations(self, diff: Iterable[FileChange]) -> tuple[ScopeViolationDetail, ...]: ...
    def requires_sandbox_only_execution(self, paths: Iterable[str]) -> bool: ...
```

| 方法 | 说明 |
| --- | --- |
| `resolve(path)` | 按 `NoAccess > Readonly > Editable` 解析单路径有效权限 |
| `visible_paths(paths, warn=True)` | 过滤出对当前角色可见的路径元组 |
| `violations(diff)` | 校验候选真实文件差异，返回越界违例详情 |
| `requires_sandbox_only_execution(paths)` | 判断变更是否触及须强沙箱执行的敏感路径 |

### ScopeConfigurationError

`ScopeSpec` 规则配置本身存在冲突或语法错误时抛出。

```python
class ScopeConfigurationError(ValueError): ...
```

## [corsi/substrate/storage/snapshot_store.py](../../../../corsi/substrate/storage/snapshot_store.py)

### ScopeViolation

提交候选快照时检测到绕过接口改写只读或禁止访问路径后抛出。

```python
class ScopeViolation(Exception):
    def __init__(self, paths: Iterable[str], *, violations: tuple[ScopeViolationDetail, ...] = (), unmanaged_paths: tuple[str, ...] = ()) -> None: ...
```

相关指南与参考：[检查点与分支操作指南](../../how-to/operations/branch-from-checkpoint.md) · [在轮次之间修改运行配置](../../how-to/operations/hotfix-config.md) · [运行身份、提交与恢复](../../explanation/execution-and-recovery.md)
