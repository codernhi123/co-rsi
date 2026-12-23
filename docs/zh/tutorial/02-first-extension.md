# 第一次扩展 Co-RSI：实现自定义 Filter 算子

> 目标：实现一个按 UTF-8 字节数限制系统提示词的 `FilterOperator`，通过 Recipe 或 `OperatorRegistry` 绑定，并完成离线验证。
> 预计耗时：15 分钟。
> 交付物：自定义算子文件、通过的离线单元测试与 `corsi doctor` 装配预检结果。

## 前置条件

- 已完成源码安装并可执行 `uv run pytest`。无需 Docker 或外部模型服务。

## 1. 编写算子实现

在 `corsi/orchestration/operator/filter/prompt_length.py` 创建新文件，继承 [FilterOperator](../../../corsi/contracts/interfaces.py) 并实现 `normalize_config` 与 `check`：

```python
from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision
from corsi.substrate.configuration import fields, integer


class PromptLengthLimit(FilterOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {"max_bytes": 2048})
        integer(result["max_bytes"], "max_bytes", 1)
        return result

    def __init__(self, max_bytes=2048):
        self.max_bytes = max_bytes

    def check(self, parent, candidate, diff, rollout, ctx):
        prompt = candidate.files.get("prompts/system.md")
        if not prompt:
            return Decision(False, "System prompt is missing")
        size = len(prompt)
        return Decision(size <= self.max_bytes, f"System prompt is {size} bytes")
```

`retry_safe = True` 声明该算子只读取固定输入、无外部副作用；`Scope` 权限校验仍由底座强制执行。

## 2. 绑定到 Recipe 或注册表

无需修改框架核心即可在配置中按模块和类名直接绑定：

```yaml
orchestrator:
  operators:
    filter:
      module: corsi.orchestration.operator.filter.prompt_length
      name: PromptLengthLimit
      config:
        max_bytes: 2048
```

如需以短名复用，可在 Python 装配入口注册到 `OperatorRegistry`（内置算子登记在 [builtin_registry](../../../corsi/orchestration/registry.py)）：

```python
from corsi.kernel.recipe import load_recipe
from corsi.orchestration.registry import builtin_registry

registry = builtin_registry()
registry.register(
    "filter",
    "prompt_length",
    module="corsi.orchestration.operator.filter.prompt_length",
    implementation="PromptLengthLimit",
)
recipe = load_recipe("recipe.yaml", registry=registry)
```

## 3. 编写并运行离线单元测试

在 `tests/unit_tests/corsi/orchestration/common/test_prompt_length.py` 构造真实 `ScopeView` 覆盖达标、超限与缺失三种情形：

```python
from corsi.contracts.models import ScopeView
from corsi.orchestration.operator.filter.prompt_length import PromptLengthLimit


def test_prompt_length_limit():
    op = PromptLengthLimit(max_bytes=3)
    ok = ScopeView(snapshot_id="s1", files={"prompts/system.md": "好".encode("utf-8")})
    too_long = ScopeView(snapshot_id="s2", files={"prompts/system.md": "好!".encode("utf-8")})
    missing = ScopeView(snapshot_id="s3", files={})

    assert op.check(ok, ok, (), {}, None).accepted is True
    assert op.check(ok, too_long, (), {}, None).accepted is False
    assert op.check(ok, missing, (), {}, None).accepted is False
```

运行测试：

```sh
uv run pytest tests/unit_tests/corsi/orchestration/common/test_prompt_length.py
```

预期输出：

```text
1 passed
```

## 4. 用 CLI 校验组件装配

将绑定合入完整配置后，执行组件级预检（不会调用模型）：

```sh
uv run corsi doctor --config my-config.yaml --components
```

预期输出：退出码 `0` 且无组件加载或配置错误。

## 下一步

- [开发 Co-RSI：算法、Benchmark 与 Harness](../how-to/develop-corsi.md)
- [高级编排与外部 Target 契约](../how-to/develop-corsi.md#5-高级编排与外部-target-契约)
- [运行身份、提交与恢复](../explanation/execution-and-recovery.md)
