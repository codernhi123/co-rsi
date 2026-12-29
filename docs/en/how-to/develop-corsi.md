# Develop Co-RSI

Co-RSI composes evolution strategies, task scoring, and execution backends through declarative Recipes. Before adding new functionality, identify which component changes, then implement and register it in the matching module. This guide walks through three repository examples—GEPA, SearchQA, and JiuwenSwarm—covering Operators, Orchestrators, Benchmarks, and Harnesses.

| Behavior to change | Extension point | Example |
| --- | --- | --- |
| How parents are selected, failures diagnosed, and candidates modified or filtered | Operator | GEPA Pareto selector |
| How stages are ordered, populations maintained, and iterations stopped | Orchestrator | GEPA population orchestrator |
| How tasks are prepared, outputs interpreted, and scores computed | Benchmark | SearchQA |
| How candidates execute or edits are applied | Harness Target / Worker | JiuwenSwarm |

Paths below are relative to the repository root. Complete [source installation](setup/install.md#install-from-source) first; see [module reference](../reference/README.md) and [execution and recovery](../explanation/execution-and-recovery.md) for contracts and runtime mechanics.

Default policies shipped in the package live under `corsi/substrate/defaults/`. Deployment configs are loaded by service entrypoints such as `corsi/substrate/sandbox/broker.yaml`. Task members, model budgets, and source scopes are specified in scenario recipes under `examples/`, with SWE-bench research recipes under `examples/swebench/`. Backend seeds and resource manifests live alongside each backend. After editing default policies, verify from an installed wheel via real consumers.

## 1. Add an algorithm: Operator and Orchestrator

```text
corsi/orchestration/
├── operator/{select,rollout,diagnose,optimize,filter,gate}/
├── orchestrator/                       # Reusable stage compositions
├── experience/                         # Shared history utilities
└── recipe.example.yaml                 # Generic recipe example
corsi/algorithm/gepa/
├── config.py                           # Parameter and runtime validation
├── manifest.py                         # Algorithm metadata and capabilities
├── orchestrator.py                     # Population, loop, and stopping rules
├── checkpoint.py                       # Checkpoint state export, resume, and branching
├── recipe.yaml                         # Algorithm preset recipe
└── operators/
    ├── select/gepa_pareto_selector.py
    ├── rollout/gepa_minibatch_sampler.py
    ├── diagnose/gepa_reflection_diagnoser.py
    ├── optimize/gepa_instruction_mutator.py
    ├── filter/gepa_minibatch_guard.py
    └── gate/population_admission_gate.py
    └── recipe.yaml                     # scope_limit, default bindings, and loop defaults
corsi/
├── contracts/interfaces.py             # Stage interfaces
├── kernel/registry.py                  # Operator short-name registry
└── orchestration/                      # Recipe assembly and managed stage calls
tests/unit_tests/corsi/orchestration/
├── common/                             # Generic policy tests
└── algorithms/gepa/                    # GEPA policy tests
tests/system_tests/corsi/algorithm/gepa/ # GEPA evolution and recovery
```

### 1.1 Separate strategy from control flow

An Operator defines how one stage transforms its inputs; an Orchestrator defines when each stage runs. Reuse existing orchestrators when only changing diagnosis or mutation; write a new orchestrator when you need population maintenance, custom branching, or distinct stopping rules. Algorithm-specific code lives under `algorithms/<name>/`; reusable strategies live under `common/`.

Six operator roles form the extension surface—implement only what your algorithm customizes. GEPA overrides all six; other algorithms may bind generic operators or skip unused stages. Exact signatures live in [interfaces.py](../../../corsi/contracts/interfaces.py).

| Stage | Responsibility | Primary method |
| --- | --- | --- |
| Select | Choose the parent version for this round | `select` |
| Rollout | Select training tasks to gather feedback | `plan_rollout` |
| Diagnose | Turn feedback into edit evidence | `diagnose` |
| Optimize | Edit the candidate workspace | `optimize` |
| Filter | Screen candidate edits against guardrails | `check` |
| Gate | Admit or reject scored candidates | `decide` |

A standard GEPA iteration picks a parent from the population, rolls out on a training minibatch, reflects and mutates instructions, filters on the minibatch, and gates by validation score. The orchestrator handles perfect-score early exit, budget exhaustion, and final selection. Compare these steps against the [GEPA orchestrator](../../../corsi/algorithm/gepa/orchestrator.py).

### 1.2 Implement a stage operator

In [GEPAParetoSelector](../../../corsi/algorithm/gepa/operators/select/gepa_pareto_selector.py), `versions` carries each candidate's aggregate score, per-task scores, and evaluation condition identity, and `Selection` returns the chosen parent. It rejects inputs missing per-task scores or mixing evaluation conditions, constructs the per-task frontier, and samples using the configured seed.

To add a Select strategy, subclass `SelectOperator`, implement `select(versions, history, ctx)` returning `Selection`, validate options in `normalize_config`, and source randomness from an explicit seed.

Other stages follow the same contract: Diagnose returns `DiagnosisReport`; Optimize mutates the provided `CandidateWorkspace` within Recipe Scope permissions. When two stages share a custom plan format, declare `provided_plan_formats` and `required_plan_format` so assembly validates compatibility.

Below is a standalone Filter example for `corsi/orchestration/operator/filter/prompt_length.py` enforcing a UTF-8 byte cap on the system prompt:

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

Setting `retry_safe = True` declares that the operator reads only fixed inputs and has no external side effects when retried. With a limit of 3, UTF-8 `好` passes, `好!` fails, and missing or empty prompts are rejected.

### 1.3 Organize control flow with managed calls

[GEPA config.py](../../../corsi/algorithm/gepa/config.py) validates reflection batch size, budget, and selection options, and verifies task and scoring conditions in `prepare`. The orchestrator module exports `Orchestrator = PopulationOrchestrator` and `RETIRES_ORCHESTRATOR_SEED = True`, reads runtime seed from `ctx.runtime.run_seed` (`loop.run_seed`), and reads outer iteration caps from `loop.max_attempts`.

The excerpt below shows GEPA's parent selection call dispatching a Recipe-bound operator through `runtime`:

```python
ops = runtime.resolve_operators()
choice = runtime.compute(
    f"{attempt}:select",
    ops["select"],
    role="select",
    slot="select",
    request=SelectInput(
        versions=runtime.versions(versions),
        history=tuple(history),
    ),
)
parent = choice.parent_id
runtime.register_parent(attempt, parent)
```

Each logical step uses a stable `key` so crash recovery locates committed calls. GEPA reads round outcomes via `runtime.terminal`, persists population and history via `runtime.commit_round`, and picks the final winner on exit. New orchestrators should define terminal states and stop conditions for every branch while reusing framework execution, snapshots, and recovery.

When successors depend only on whichever branch completes first, use async handles inside custom orchestrators (`jobs` maps stable call keys to stage inputs):

```python
pending = {
    runtime.submit_compute(key, ops["select"], role="select", slot="select", request=item)
    for key, item in jobs.items()
}
while pending:
    handle = runtime.wait_any(pending)
    pending.remove(handle)
    outcome = handle.result()
    if not outcome.failed:
        # Dispatch follow-up submit_compute, submit_edit, or submit_evaluation calls here
        # and add new handles to pending.
        use_selection(outcome.value)
```

`submit_evaluation(key, snapshot_id, split, ...)` accepts the same parameters as `evaluate` and returns the formal report via `handle.result().value`. After `cancel(handle)`, wait for completion with `wait_any`; calling `result()` on a cancelled handle raises `CancelledError`. Handles are process-local—drain all in-flight handles before publishing a terminal run state. Keep using `map` when ordered batch results are required.

Completion-ordered decision streams (`runtime.search`), candidate lineage and decision commits, and restricted `Optimize` history queries (`history_query`) are covered in [5. Advanced orchestration and external Target contracts](#5-advanced-orchestration-and-external-target-contracts).

### 1.4 Register and assemble a Recipe

Operator short names register in [builtin_registry](../../../corsi/orchestration/registry.py) mapping to module and class; Recipes also accept explicit `module` and `name`. Orchestrator short names register in [BUILTINS](../../../corsi/orchestration/orchestrator/__init__.py) (for example, `population` maps to `corsi.algorithm.gepa.orchestrator`). If an orchestrator persists custom `archive` state through `commit_round`, provide `checkpoint.py` in the same package and register it in [checkpoint binding](../../../corsi/kernel/checkpoint/binding.py).

[GEPA recipe.yaml](../../../corsi/algorithm/gepa/recipe.yaml) declares the algorithm's editable boundary and default bindings:

```yaml
scope_limit:
  editable: [prompt]
  readonly: []
orchestrator:
  use: population
  operators:
    select: {use: gepa_pareto_selector}
    rollout: {use: gepa_minibatch_sampler}
    diagnose: {use: gepa_reflection}
    optimize: {use: gepa_instruction}
    filter: {use: gepa_minibatch_guard}
    gate: {use: population_admission_gate}
loop:
  max_attempts: 100
  run_seed: 42
```

Algorithm templates (`corsi/algorithm/<algo>/recipe.yaml`) must declare top-level `scope_limit` (`editable`/`readonly` set to `"any"` or subsets of `prompt`, `skill`, `tool`, `plugin`, `code`, `config`), `orchestrator`, and `loop` (omitting `orchestrator.config.seed`). Full user configs must declare `target.kind` (`agent` or `workspace`), `scope`, `evaluation`, and related sections, and must **not** declare top-level `scope_limit`.

Custom implementations can be bound directly in full configs by module and class:

```yaml
filter:
  module: corsi.orchestration.operator.filter.prompt_length
  name: PromptLengthLimit
  config: {max_bytes: 2048}
```

To register short names programmatically via Python API:

```python
from corsi.orchestration.registry import builtin_registry
from corsi.kernel.recipe import load_recipe

registry = builtin_registry()
registry.register(
    "filter", "prompt_length", module="corsi.orchestration.operator.filter.prompt_length",
    implementation="PromptLengthLimit",
)
recipe = load_recipe("recipe.yaml", registry=registry)
```

The default ACE recipe stores its Playbook at the tail of `prompts/system.md`. To seed a Playbook, add a blank line after the instruction text, a standalone line containing `<!-- flashrsi:ace-playbook -->`, and Playbook entries below it. [Default ACE recipe](../../../corsi/algorithm/ace/recipe.yaml)

For a standalone JSON Playbook, create `knowledge/playbook.json` initialized with `{"entries": []}`. Under the `default` orchestrator, bind `ace_reflection` and `ace_playbook` with `optimization_object: {kind: playbook, paths: [knowledge/playbook.json]}`, point `components.playbook` at the same path, and mark it editable in Scope.

### 1.5 Interface and behavior requirements

Operators conform to stage interfaces and validate configuration during assembly. Orchestrators invoke stages through the managed runtime with stable call keys and explicit branch terminal and stopping conditions.

Optimize operators backed by a managed Agentic Worker can return a stable object or role identity from `session_scope(ctx)` and enable continuation via `config.session.enabled`. The operator shapes edit requests and interprets outputs; the Worker manages session leases, workspaces, and receipts. [Continuous session configuration](../../../corsi/orchestration/README.md)

## 2. Add a Benchmark

Adding a Benchmark defines what a Target sees for each task, how responses are scored, and how task scores aggregate. The framework handles assembly, execution, and archiving.

```text
corsi/adapters/benchmark/
└── <name>/
    ├── benchmark.py   # Config, task preparation, and single-task grading
    ├── data.py        # Optional: dataset loading and conversion
    ├── tools.py       # Optional: stage Agent tools
    └── assets/        # Optional: bundled assets and provenance notes
```

### 2.1 Convert data into verifiable tasks

Assign every task a stable identity and separate public inputs seen by the Target from private grading artifacts. For sampled datasets, record source, split, seed, and member order so recovery replays the exact same tasks.

For example, SearchQA places question and context in public inputs and saves reference answers as private artifacts read during grading.

To run inside a Git repository, declare workspace and result formats under `conditions.execution` in `prepare()`:

```yaml
conditions:
  execution:
    workspace:
      kind: git
    result:
      kind: git_patch
```

Each task provides `base_commit` and a repository artifact receipt (`key`, `sha256`) in `Task.execution_input.workspace`. The prompt remains in `public_input` while reference answers and official tests stay private. For repository Q&A, declare `workspace.kind: git` and `result.kind: text`; omitting execution declarations uses the standard Harness working directory and collects text answers. [Benchmark contract](../../../corsi/contracts/benchmark.py)

### 2.2 Implement the scoring protocol

Implement the four [Benchmark contract](../../../corsi/contracts/benchmark.py) methods in `benchmark.py`:

- `resolve_config(config, *, base_dir)` validates custom config and resolves relative paths.
- `prepare(config, context) -> PreparedBenchmark` emits tasks, stores artifacts, and declares the primary metric, unit, aggregation, and execution-failure substitute score.
- `create(prepared, context)` constructs a runnable instance from prepared tasks, conditions, and runtime context.
- `grade(task, result, *, timeout) -> TaskScore` interprets execution results and returns task score and evidence. The framework aggregates via mean, min, or max as declared.

External environments may score during execution and attach a top-level `score_receipt` bound to snapshot, task content, repetition, conditions, metric, and evidence references. The framework validates handoff structure only; the Benchmark must still verify conditions, protocol, and raw evidence before returning `TaskScore`. See [Target bridge example](../../../examples/target_bridge/README.md). CANN Target executes and measures; the Benchmark accepts verified receipts or invokes the same evaluator once without looping on failure.

Text graders read `ExecutionResult.answer`. For Git patches, the framework publishes `result_artifacts.git_patch`; graders read verified bytes via `context.read_execution_artifact(result, "git_patch")`. [SWE-bench grader](../../../corsi/adapters/benchmark/swebench/benchmark.py)

Verify scoring rules against concrete cases: for reference `New York` and prediction `York`, SearchQA `skillopt-hard-f1` outputs Hard `0` and token F1 `2/3`—a legitimate graded zero.

### 2.3 Register names and evaluation modes

Bind canonical names in the [Benchmark registry](../../../corsi/adapters/benchmark/registry.py) so users select them via `use`. Distinguish multiple scoring or split modes with `variant` and document what each score represents:

```yaml
evaluation:
  benchmark:
    use: searchqa
    variant: text-em-f1
    config:
      source: local
      manifest: dataset/manifest.json
```

Custom implementations can also be referenced directly via `module`, `name`, and `config` under `evaluation.benchmark`.

### 2.4 Optional: expose tools to stage Agents

Declare tool names, parameters, output schema, and handlers in `tools.py`, then return supported tools from `stage_tools(config)`. Tools receive `invoke(arguments, *, context)` and return `ToolResult`, with framework-supplied workspace, deadline, and shared stage state. See [tool contract](../../../corsi/contracts/benchmark_tools.py).

Recipes enable stage tools via `benchmark_tools` inside operator config, such as CANNBench's fixed-operator Optimize stage:

```yaml
optimize:
  config:
    benchmark_tools: [validate_public]
```

If an Agent edits source after running `validate_public`, the receipt applies only to the earlier version and cannot validate subsequent edits.

### 2.5 Verify and publish

Validate three areas via real user entry points:

- **Preparation and recovery**: Load by canonical name or module; verify task membership, public inputs, and private artifacts; confirm crash recovery restores identical tasks and conditions.
- **Scoring and aggregation**: Verify task scores, aggregates, and failure handling against known cases, distinguishing real zeros from substitute failure scores.
- **Out-of-tree installation**: Bundle data, prompts, and licenses; load the canonical name from an installed wheel on a representative task and update the [supported components list](../reference/supported-components.md).

Container-based external Targets declaring `broker_requirements` are documented in [5.4 Declare container Broker requirements for external Targets](#54-declare-container-broker-requirements-for-external-targets).

## 3. Add a Harness: JiuwenSwarm walkthrough

```text
corsi/
├── harness/
│   ├── registry.py                     # Name, roles, and entrypoints
│   └── jiuwenswarm/
│       ├── __init__.py                  # Config, initial resources, and validation
│       ├── runner.py                    # Candidate loading and backend execution
│       ├── environment.py               # Environment setup, loading, and checks
│       ├── resources.yaml               # Evolvable resource categories
│       ├── sources.json                # Upstream provenance
│       ├── seed/                       # Initial candidate assets
│       └── runtime/                    # Backend runtime code
└── adapters/
    ├── target/
    │   ├── harness/
    │   │   ├── agent.py                # Shared AgentTarget
    │   │   ├── dispatch.py             # Host and container dispatch
    │   │   └── jiuwenswarm.py          # JiuwenSwarm container task entrypoint
    └── worker/                         # Shared execution, workspace, and session helpers
        └── jiuwenswarm/
            ├── worker.py                # Worker calls and edit receipts
            ├── prompts.py               # Worker prompt templates
            └── session.py               # Native continuous session driver
tests/
├── unit_tests/
│   ├── harness/jiuwenswarm/             # Resource loading, env, and backend runs
│   └── adapters/worker/jiuwenswarm/     # Editing, Broker, and receipt behavior
└── system_tests/harness/jiuwenswarm/     # Assembly, real backend calls, and recovery
```

### 3.1 Define Target and Worker roles

To run locally or bridge a custom runtime, subclass `corsi.adapters.target.base.SnapshotTarget` and implement `run_candidate`. The base class prepares actual parent resources and remaining timeout; subclasses receive public tasks and handle execution, stop, and result reporting. See [Target bridge example](../../../examples/target_bridge/README.md). Native execution uses `corsi.adapters.target.local.LocalTarget` (preserving the full `AgentTarget` flow); simple commands can use `corsi.adapters.target.command.LocalCommandTarget` passing task JSON over stdin.

Targets execute evaluated candidates; Workers handle diagnosis or edit tasks. A Harness may supply either role or both. JiuwenSwarm registers both a task runner and a Worker so solver and editor backends can be chosen independently.

When adding a Harness, reuse `AgentTarget` and shared Worker execution helpers before adding backend-specific entrypoints. See [Harness module conventions](../../../corsi/harness/AGENTS.md).

### 3.2 From initial resources to candidate execution

JiuwenSwarm's `materialize_benchmark` prepares initial directories, and `resources.yaml` declares evolvable categories such as `prompt` and `skill`. After preparation, the framework versions candidates and passes the actual evaluated snapshot directory to the runner.

For example, when Optimize edits `prompts/system.md` from A to B, `JiuwenSwarmAdapter` reads B from the candidate directory passed to it—never back from seed A. [Resource setup](../../../corsi/harness/jiuwenswarm/__init__.py) · [ACP transport](../../../corsi/harness/transport/acp.py)

New runners accept candidate directory, question, working directory, and execution context, returning answer, trace, usage, and errors. JiuwenSwarm implements async execution in `arun_task` while the base class provides sync wrappers. Clean up launched resources on timeout or cancellation.

### 3.3 Register resources, environments, and entrypoints

Register capabilities in the [Harness registry](../../../corsi/harness/registry.py) following `jiuwenswarm`:

| Field | Role in JiuwenSwarm |
| --- | --- |
| `resources` | Calls `materialize_benchmark` to prepare initial assets |
| `resource_manifest` | Points to `jiuwenswarm/resources.yaml` |
| `task` | Loads `runner:JiuwenSwarmAdapter` |
| `candidate_check` | Validates whether a full candidate loads in the backend |
| `scoped_resource_check` | Validates backend-specific constraints on Filter-visible resources |
| `container_entry` | Points to `corsi.adapters.target.harness.jiuwenswarm:main` |
| `workspace_entry` | Optional: executes candidates in a framework-prepared Git workspace |
| `workspace_validate` | Optional: checks candidate assets before Git workspace dispatch |
| `worker` | Selects `JiuwenSwarmBrokerWorker` |
| `environment_setup` | Explicitly prepares managed environments |
| `environment_load` | Reads metadata and paths during planning |
| `environment_check` | Checks dependencies, sources, and executability |

Backend checks cover format and loading only. Shared permission, syntax, and deduplication checks live in [ResourceGuard](../../../corsi/orchestration/operator/filter/resource_guard.py) alongside independent substrate Scope enforcement. Setup installs environments explicitly; planning only reads prepared metadata.

Workspace entrypoints receive candidate assets and the prepared checkout, returning answer, trace, usage, error, and boolean `ready_for_result`. The framework extracts text or patches as declared by the Benchmark after verifying Broker cleanup and trusted gateway evidence. [Harness spec](../../../.agents/agent-docs/specs/S-15-agent-components.md)

### 3.4 Connect editing capabilities

The [JiuwenSwarm Worker adapter](../../../corsi/adapters/worker/jiuwenswarm/worker.py) handles edit calls and receipts via container tasks. Under `corsi/adapters/worker/<backend>/`, `worker.py` handles standard calls and `session.py` declares `SESSION_DRIVER` (implement `SessionDriver` for native continuation, or set `None` so assembly fails cleanly when continuous sessions are requested). Shared session management lives in `corsi/adapters/worker/continuous_session/`.

Reuse staging, managed execution, and receipt mechanisms when adding a Worker. Target and Worker can use different backends; see [JiuwenSwarm Target with LiteAgent Worker](../../../examples/searchqa/README.md#切换算法与-harness无需复制-yaml).

### 3.5 Interface and behavior requirements

Harnesses must load the actual selected candidate assets, return outputs, usage, and execution status per Target/Worker interfaces, and honor edit scopes and process cleanup contracts.

## 4. Sandbox SPI, Model RSI, and verification

- **Custom sandbox and admission**: Implement `SandboxBackend` (`corsi.sandbox_backends`) or `AdmissionController` (`corsi.sandbox_admissions`); see [Configure sandbox](configure/sandbox.md) and [Sandbox and admission SPI](../reference/api/sandbox-and-isolation.md).
- **Declarative grading and Harbor two-stage**: `configured` ([ConfiguredBenchmark](../../../corsi/adapters/benchmark/configured/benchmark.py)) supports rule/LLM/VLM checks; `harbor` ([Harbor example](../../../examples/harbor/README.md)) uses Stage A sandbox execution plus Stage B offline verification.
- **Model RSI**: Evolve weights via `ModelRef`, `BlobStore`, and `TrainerPort`; see [Configure and run Model RSI](configure/model-rsi.md) and [Adapters and harnesses API](../reference/api/adapters-and-harnesses.md).

Verify extensions with targeted offline unit tests followed by `uv run corsi doctor --config <config.yaml> --components`, confirming exit code `0` with no binding, capability, or resource errors.

## 5. Advanced orchestration and external Target contracts

This section targets developers building async decision streams, search verdict archives, `Optimize` history queries, or standalone container Broker bridges. Prerequisites include familiarity with [managed runtime](../../../corsi/orchestration/runtime.py) call-key stability and Brokers advertising capabilities such as `worker_history_v1` or `external_tasks_v1`.

### 5.1 Recover completion-ordered search

When successors depend on completion order, open a decision stream via `runtime.search(name, initial)` using the same name and root requests on every entry:

```python
search = runtime.search(
    "tree",
    [dict(kind="evaluation", key="A", snapshot_id=root, split="train")],
)
while search.pending:
    completed = search.wait_completed()
    state, successors, abandoned = decide(search.state, completed)
    search.commit(state=state, successors=successors, cancel=abandoned)
search.drain_cancelled()
```

- Assign every successor a unique key; evaluation requests use `kind="evaluation"`, and operator calls use `kind="call"` with `operator` and `stage_input`.
- If making the decision itself requires a model, call `search.call_for_decision(child_key, operator, stage_input=...)` with a stable child key.
- Call `drain_cancelled()` to settle cancelled work before publishing a terminal run state.

### 5.2 Record candidate provenance and search decisions

When recording candidate generation, register source attempts and referenced Train evaluations alongside the mutation:

```python
runtime.record_candidate(
    attempt,
    edit_base,
    mutation,
    rollout_report,
    additional_sources=[source_attempt],
    reference_evaluations=[reference_train_evaluation_id],
)
```

Publish custom verdict states (such as `dead`, `specialist`, or `promoted`) and references via `runtime.commit_candidate_decision(...)` and `runtime.finish_candidate_search(...)`. Publish the final selection with formal evidence via `finish_selected(reason, versions, selected, selected_evaluation=val_id)`, where `val_id` points to a full Recipe Validation report.

### 5.3 Query restricted training history during Optimize

Enable `history_enabled: true` in a custom `Optimize` config (optional defaults: `history_max_queries: 8`, `history_max_chars: 12000`) to let operators issue read-only queries via `ctx.history_query.query(...)`:

| Query type | Required fields | Returned content |
| --- | --- | --- |
| `candidates` | None (optional `status` filter) | Candidate summaries and Train evaluation IDs |
| `evaluation` | `evaluation_id` | Per-task public feedback for that Train evaluation |
| `snapshot_view` | `snapshot_id` (optional `path`) | Redacted text readable under both run Scope and edit Scope |
| `execution_artifacts` | `evaluation_id`, `task_id`, `repetition` | Digests published by Benchmark in `public_feedback["execution_artifacts"]` |

Manual evaluations, Validation, Test, private grading content, raw logs, and archive references are excluded. When bound to `NativeOptimize` with a LiteAgent container Worker, the model can invoke the `history_query` tool directly.

### 5.4 Declare container Broker requirements for external Targets

Containerized Targets declare image, gateway binding, request allowance, and artifact collection via classmethod `broker_requirements(cls, config)`:

```python
@classmethod
def broker_requirements(cls, config):
    return {
        "container_image": config["image"],
        "gateway_binding": "solver",
        "max_calls": 1,
        "execution_artifacts": {"result.json": True},
    }
```

- Custom images must supply `/opt/corsi-env/bin/python` and be permitted by the target container runtime or external Broker configuration.
- When calling `BrokerClient.execute(request, artifact_archive=archive)`, pass `CORSI_EXECUTION_ID` into `execution_id` and clamp timeouts to the earlier of the current timeout and `CORSI_EXECUTION_DEADLINE`.
- Report container infrastructure failures via `AdapterError(..., fatal=True, facts=...)`, preserving known usage and published artifact references.

Confirm readiness with `uv run corsi doctor --recipe recipe.yaml --components` exiting `0` and advertising required Broker capabilities. If recovery reports decision-stream identity conflicts, keep `decide` deterministic and persist RNG state in `search.state`. If `history_query` rejects a request, confirm it targets only archived non-manual Train evaluations and explicit digests.

Related reference: [Operators and managed runtime API](../reference/api/operators-and-runtime.md) · [Run identity, scheduling, leases, and recovery](../explanation/execution-and-recovery.md)

Directory and source links above use repository examples; Recipe excerpts must be integrated into full configs, and custom modules and resources must exist in the runtime environment.
