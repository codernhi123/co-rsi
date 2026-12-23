# Your first Co-RSI extension: a custom Filter operator

> Goal: implement a `FilterOperator` that bounds the system prompt by UTF-8 byte length, bind it in a Recipe or `OperatorRegistry`, and verify it offline.
> Estimated time: 15 minutes.
> Deliverable: operator implementation, passing unit test, and a clean `corsi doctor --components` check.

## Prerequisites

- A source installation where `uv run pytest` succeeds. No Docker or external model endpoint is required.

## 1. Implement the operator

Create `corsi/orchestration/operator/filter/prompt_length.py`, subclass [FilterOperator](../../../corsi/contracts/interfaces.py), and implement `normalize_config` and `check`:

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

`retry_safe = True` declares that the operator reads fixed inputs with no external side effects. `Scope` enforcement remains handled by the substrate.

## 2. Bind in a Recipe or registry

Bind directly by module and class name without touching framework internals:

```yaml
orchestrator:
  operators:
    filter:
      module: corsi.orchestration.operator.filter.prompt_length
      name: PromptLengthLimit
      config:
        max_bytes: 2048
```

To expose a short name programmatically, register it on an `OperatorRegistry` (bundled operators live in [builtin_registry](../../../corsi/orchestration/registry.py)):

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

## 3. Write and run an offline unit test

Create `tests/unit_tests/corsi/orchestration/common/test_prompt_length.py` using real `ScopeView` objects to assert boundary, overflow, and missing-file cases:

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

Run the test:

```sh
uv run pytest tests/unit_tests/corsi/orchestration/common/test_prompt_length.py
```

Expected output:

```text
1 passed
```

## 4. Validate assembly via CLI

After adding the binding to a full configuration, run component validation without calling any model:

```sh
uv run corsi doctor --config my-config.yaml --components
```

Expected output: exit code `0` with no component loading or configuration errors.

## Next steps

- [Developing Co-RSI](../how-to/develop-corsi.md)
- [Advanced orchestration and external Target contracts](../how-to/develop-corsi.md#5-advanced-orchestration-and-external-target-contracts)
- [Run identity, commits, and recovery](../explanation/execution-and-recovery.md)
