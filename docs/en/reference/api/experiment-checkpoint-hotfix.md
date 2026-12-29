# Experiment, checkpoint, and hotfix Python API

This reference documents the stable Python entry points for scripting and platform integration: experiment loading/planning/preparation, checkpoint branching, algorithm checkpoint base classes, `ModelRef` loading, in-run hotfix patches, and `ScopeGuard`. Internal formatting and hashing helpers are excluded.

## [corsi/application/experiment.py](../../../../corsi/application/experiment.py)

### load_experiment

Loads a canonical YAML Experiment configuration (without top-level `schema_version`).

```python
def load_experiment(path, *, content=None, pythonpath_override=None)
```

Raises: `ExperimentError` on invalid schema or removed legacy keys.

### validate_experiment

Validates an Experiment configuration and resolves effective parameters and bindings.

```python
def validate_experiment(path, destination, *, run_dir=None, dataset_cache=None, offline=False, cancelled=..., frozen=None, operation=None, transfer=None, pythonpath_override=None)
```

### plan_experiment

Compiles and previews an experiment plan without creating output directories.

```python
def plan_experiment(path, destination, *, frozen=None, operation=None, transfer=None, cancelled=...)
```

Minimal example:

```python
from corsi.application.experiment import plan_experiment

plan = plan_experiment("examples/searchqa/recipe.yaml", "/tmp/preview-run")
```

### prepare_experiment

Creates the run directory, freezes dataset splits, and writes the run identity.

```python
def prepare_experiment(path, destination, *, dataset_cache=None, offline=False, transfer=None, cancelled=...)
```

### effective_experiment_config

Projects a complete author config onto its effective operation mode.

```python
def effective_experiment_config(config, operation)
```

### ExperimentError

Raised when loading, validating, or preparing an Experiment fails.

```python
class ExperimentError(ValueError): ...
```

## [corsi/kernel/checkpoint/branch.py](../../../../corsi/kernel/checkpoint/branch.py)

### BranchPlan

Immutable plan shared between checkpoint branch preview and creation.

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

Previews effective config and inherited state for a branch without writing to disk.

```python
def preview(directory, *, selection, overrides=None, output=None, base_dir=None, pythonpath_override=None)
```

### create

Creates a separate branch directory from a historical checkpoint while leaving the source run untouched.

```python
def create(directory, output, *, selection, overrides=None, base_dir=None, cancelled=..., pythonpath_override=None)
```

Minimal example:

```python
from corsi.kernel.checkpoint.branch import create, preview

plan = preview("runs/source", selection="latest")
create("runs/source", "runs/branch-v2", selection="latest")
```

## [corsi/kernel/checkpoint/algorithm.py](../../../../corsi/kernel/checkpoint/algorithm.py)

### BaseCheckpoint

Base class for custom algorithm round-end checkpoint export, loading, and branch compatibility.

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

Default JSON state serializer for algorithms without a custom checkpoint module.

```python
class JsonCheckpoint(BaseCheckpoint): ...
```

## [corsi/kernel/checkpoint/model_ref.py](../../../../corsi/kernel/checkpoint/model_ref.py)

### load_model_ref

Loads and validates a `ModelRef` pointer from a snapshot file mapping.

```python
def load_model_ref(files)
```

## [corsi/application/hotfix.py](../../../../corsi/application/hotfix.py)

### inspect

Reads the active revision watermark and queued hotfix patches for a run directory.

```python
def inspect(directory)
```

### configuration

Resolves effective Recipe configuration at an inspected revision watermark.

```python
def configuration(directory, *, revisions=None)
```

### preview

Validates a hotfix patch and returns before/after diffs without publishing.

```python
def preview(directory, patch, *, expected_revision=None, pythonpath_override=None)
```

### submit

Enqueues a validated hotfix patch; invalid patches emit no request or archive record.

```python
def submit(directory, patch, *, reason="", expected_revision=None, pythonpath_override=None)
```

Minimal example:

```python
from corsi.run import hotfix

state = hotfix.inspect("runs/my-experiment")
diff = hotfix.preview("runs/my-experiment", {"loop": {"max_attempts": 10}}, expected_revision=state["revision"])
hotfix.submit("runs/my-experiment", {"loop": {"max_attempts": 10}}, reason="extend budget", expected_revision=state["revision"])
```

## [corsi/substrate/storage/scope_guard.py](../../../../corsi/substrate/storage/scope_guard.py)

### ScopeGuard

Validated permission checker fixed for a single attempt.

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

### ScopeConfigurationError

Raised when a `ScopeSpec` contains invalid or conflicting rules.

```python
class ScopeConfigurationError(ValueError): ...
```

## [corsi/substrate/storage/snapshot_store.py](../../../../corsi/substrate/storage/snapshot_store.py)

### ScopeViolation

Raised when candidate diff verification detects writes to `Readonly` or `NoAccess` paths.

```python
class ScopeViolation(Exception):
    def __init__(self, paths: Iterable[str], *, violations: tuple[ScopeViolationDetail, ...] = (), unmanaged_paths: tuple[str, ...] = ()) -> None: ...
```

Related docs: [Checkpoints and branching](../../how-to/operations/branch-from-checkpoint.md) · [Run identity, commits, and recovery](../../explanation/execution-and-recovery.md)
