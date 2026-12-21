# Co-RSI architecture

Co-RSI runs interchangeable evolution strategies on a common execution and evaluation substrate. Starting from a known version and fixed evaluation conditions, a declarative recipe binds the orchestrator, stage operators, editing scope, and adapters. Isolation, version lineage, and cost accounting apply throughout candidate generation, screening, validation, and promotion.

---

## 1. Evolving one layer or coordinating several

A task can improve an artifact, an agent harness, or a model independently. When progress depends on another layer, the orchestrator can switch the editing scope and hold the other layers fixed.

Consider an agent optimizing a compute kernel. It can start by editing the kernel source. If its changes repeatedly fail to compile or miss a performance target, the next stage can improve the harness by adding compilation and profiling skills. Fresh traces from that harness can then supply training data for the model. After a model update, the team can evaluate the combination under the original conditions and remove redundant prompt instructions.

Co-RSI distinguishes three forms of evolution.

- **Auto-Evolve** improves artifacts such as compute kernels, application code, papers, policy scripts, and static datasets.
- **Auto-Harness** improves prompts, skills, tools, memory, workflows, and framework source.
- **Continual Learning** uses fresh trajectories and contamination-controlled data to update lightweight gating models or specialized model weights.

---

## 2. Mapping the four layers to the framework

The table maps each layer in the diagram to the components that implement it and their roles during a run.

![Co-RSI collaborative self-improvement architecture](../images/architecture/architecture-overview.svg)

| Layer | Implementation | Responsibility |
| --- | --- | --- |
| **Evolution coordination** | **Programmable Orchestrator** | Arrange stage pruning, local loops, branching, evolution trees, and group search. Coordinate alternating updates across layers. |
| **Evolution engine** | **Recipe, six operator types, Scope** | Freeze run identity and bindings, restrict editable resources, and supply selection, sampling, diagnosis, modification, precheck, and admission policies. |
| **Shared capabilities** | **Substrate and kernel** | Check actual diffs, store snapshots and traces, isolate evaluation and credentials, and meter costs. The kernel commits steps under stable keys for recovery. |
| **Platform adaptation** | **Adapter contracts** | Target executes candidates, Benchmark prepares and scores tasks, and Worker invokes editing backends. Trainer is a proposed extension for model evolution. |

---

## 3. Core primitives and responsibility boundaries

Operators define policy, the kernel schedules execution, and the substrate enforces runtime rules.

1. **Editing scope (`Scope`).** Workspace paths fall into three categories: **`Editable`** paths can be changed, **`Readonly`** paths provide reference material, and **`NoAccess`** paths are hidden. In cross-layer evolution, each stage narrows the editable set to its target. Evaluation scripts and sealed test data stay in `NoAccess` throughout.
2. **Stage operators (`Operator`).** Each of the six operators implements a stage policy.

| Stage | Inputs | Output | Decision |
| --- | --- | --- | --- |
| **Select** | Eligible versions and attempt history | One or more parents | Choose a starting point using greedy selection, a Pareto frontier, or tree search. |
| **Rollout** | Parent, training task pool, and existing feedback | Sampling plan and feedback to reuse | Select the full training set or a batch, for example with `EpochBatchSampler`. |
| **Diagnose** | Parent and training feedback | Structured findings and suggested edits | Analyze failure traces and cost bottlenecks using read-only access, or pass feedback through directly. |
| **Optimize** | Diagnosis and scoped candidate workspace | File changes and an account of the edits | Generate a candidate through a patch, a continuous editing session, or a hotfix proposal. |
| **Filter** | Candidate changes, parent, and stage context | Precheck decision and rationale | After the kernel checks Scope, screen for syntax or compilation errors, duplicates, or issues found by probing candidates in the same batch. |
| **Gate** | Comparable parent and candidate evaluation reports | Promotion, archival, or rollback decision and rationale | Apply admission criteria to independent validation scores, retention on previously solved tasks, and cost. |

3. **Declarative recipe (`Recipe`).** A recipe binds the evolution object, benchmark, Scope, orchestrator, operators, and resource limits. Preparation resolves implementations and freezes run identity and dataset fingerprints for reproducibility.

> **Three boundaries determine where a change belongs.**
> - **Scope and Filter.** The substrate enforces file access and editing permissions. Filter screens candidates before formal evaluation. Changing or disabling Filter leaves Scope in force.
> - **Optimize and Worker.** Optimize plans and revises edits. Worker manages backend processes, sessions, and workspace handoff. After an interruption, the kernel decides whether to dispatch the call again.
> - **Benchmark and Gate.** Benchmark defines how to score each task. Gate uses those scores, retention on previously solved tasks, and cost to decide whether to promote a candidate.

---

## 4. Extending algorithms through programmable orchestration

<a id="search-within-one-layer"></a>

### 1. Search within one layer

The default orchestrator attempts one edit at a time. The multi-candidate orchestrator shares selection, rollout, and diagnosis, then branches at Optimize according to `candidate_count`. Branches A and B in the figure each produce a candidate. Each candidate that passes Filter proceeds to independent validation and then to Gate.

![Two search flows using the same operators](../images/architecture/orchestrator-search.svg)

Other orchestrators include `tree_exploration` for multi-parent evolution trees, `artifact_group` for collaborative group optimization, `composite` for cross-layer flows, and `evaluation` for evaluation alone. The repository also ships 17 algorithm orchestrators plus the `model_harness_rsi` operator pack (including GEPA, ACE, AHE, OPRO, RRSI, SkillOpt, and AutoSaddler; see [Built-in orchestrators and algorithms](../reference/orchestrator-catalog.md)). Between rounds, `corsi hotfix` can change operators, workers, and budget limits. [Default](../../../library/common/orchestrators/default.py) · [Multi-candidate](../../../library/common/orchestrators/multi_candidate.py) · [Tree exploration](../../../library/common/orchestrators/tree_exploration.py)

<a id="alternating-across-layers"></a>

### 2. Alternating across layers

In Harness–Model or Artifact–Harness evolution, changes to an outer layer can make historical trajectories unrepresentative. A composite orchestrator freezes the other layers and switches Scope and operators at stage boundaries. For example, after updating a harness it can collect fresh trajectories, train a model, and then simplify the outer prompts. The cross-layer design includes three scheduling modes: alternate after a fixed number of rounds, switch when a bottleneck metric reaches a threshold, or let a routing agent choose the next layer. These modes are under development.

![Within-stage search strategies and three designs for switching layers](../images/architecture/orchestrator-dual-scale.svg)

<a id="choosing-an-extension-point"></a>

### 3. Choosing an extension point

| Desired change | Extension point | Example |
| --- | --- | --- |
| Change one policy within the same flow | **Operator** | Apply a new cost or retention threshold in Gate. |
| Change call counts, concurrency, or transitions | **Orchestrator** | Share one diagnosis across branches or switch stages when progress stalls. |
| Change both topology and policy | **Orchestrator and Operator** | Select multiple parents with a dedicated operator and allocate branch budgets in the orchestrator. |

Custom orchestrators invoke stages through the managed runtime with stable logical call keys. The kernel commits results by key so recovery can reuse completed stages and distinguish the edits and decisions of different branches. [Managed runtime](../../../src/corsi/orchestration/runtime.py) · [Execution and recovery](execution-and-recovery.md)

---

## 5. Shared runtime substrate

Algorithms use common accounting and execution rules so outcomes and costs can be compared under the same tasks, scoring protocol, and budget.

![Scope checks, sandboxed evaluation, and stage recovery from checkpoints](../images/architecture/substrate-isolation-recovery.svg)

| Service | Mechanism |
| --- | --- |
| **Version management** | Dual-line content-addressed storage under `.corsi-store/` (CAS `TreeManifest` objects + read-only `BlobStore` leaf pool). Large model weights are linked via lightweight `model/checkpoint_ref.json` pointers and protected by `PinRegistry`. [Storage and workspaces](storage-and-workspace.md) |
| **Scheduling and recovery** | `Coordinator` implements a 4-stage lifecycle, dual clocks (`wall_deadline` / `working_limit`), and 4-D orthogonal quotas (`loop.scheduling`). `scheduling.sqlite3` (WAL + fencing tokens) owns runtime/lease state separately from `archive.jsonl`. |
| **Trajectories and data** | Associate execution traces, tool calls, and stage outputs with tasks, versions, and call keys for diagnosis and training data preparation. |
| **Independent evaluation** | Separate Train, Validation, and Sealed Test for reference-answer benchmarks; two-stage Stage A/B sandboxed execution and offline regrading (`ArtifactManifest`) for container/Harbor tasks; declarative checks and swapped-order blind judging for open-ended tasks. [Evaluation and metering](evaluation-and-comparison.md) |
| **Isolation** | V2 three-boundary clean sandbox separating host control plane, execution backends (`os_light` `bwrap`+seccomp / `seatbelt`, `docker` `runc`/`runsc`, `remote_broker`), and trusted Egress Vault, fail-closed along `ISOLATION_RANK`. [Sandbox architecture](sandbox-architecture.md) |
| **Costs and metrics** | Track tokens, time, and budgets separately for Target inference and Worker development. Run preflight checks with `doctor` and audit four comparability conditions after execution. |

For Optimize, the kernel checks the workspace diff against Scope and stores the candidate snapshot before committing the stage. After a network interruption or container timeout, `--resume` checks saved records against stable call keys to reuse completed work and avoid duplicate dispatch. [Execution and recovery](execution-and-recovery.md) · [Evaluation and comparison](evaluation-and-comparison.md)

---

## 6. Platform contracts and repository map

<a id="adapter-contracts"></a>

### 1. Adapter contracts

A recipe can replace external components independently while retaining the orchestration loop.

| External change | Contract | Responsibility and deliverable |
| --- | --- | --- |
| Harness, artifact, or execution environment | **Target** | Execute a specified snapshot and return outputs for scoring. |
| Agent backend for diagnosis or editing | **Worker** | Accept editing tasks from Optimize, manage a process or continuous session, and return workspace changes and usage receipts. |
| Dataset, task environment, or scoring protocol | **Benchmark** | Prepare fixed task splits, deliver isolated environment payloads, and generate comparable evaluation reports. |
| Fine-tuning, reinforcement learning, or weight merging | **Trainer** *(model evolution extension)* | Receive decontaminated training data and a parent model reference, and return updated weight references and compute usage. |

A harness such as LiteAgent, JiuwenSwarm, or Codex can take the Target role, the Worker role, or both, according to its supported interfaces. For example, LiteAgent acting as Target answers a SearchQA question using the specified snapshot. Acting as Worker, it edits a prompt and returns the workspace changes. Each role has its own configuration and usage accounting. [Contracts](../../../src/corsi/contracts/) · [Adapters](../../../src/corsi/adapters/)

<a id="source-directories"></a>

### 2. Source directories

| Directory | Responsibility |
| --- | --- |
| [`src/corsi/contracts/`](../../../src/corsi/contracts/) | Operator interfaces, stage models, and input/output validation |
| [`src/corsi/orchestration/`](../../../src/corsi/orchestration/) | Operator binding, input adaptation, and managed calls |
| [`src/corsi/kernel/`](../../../src/corsi/kernel/) | Scheduling (`scheduling/`), commits, stable call keys, and recovery |
| [`src/corsi/checkpoint/`](../../../src/corsi/checkpoint/) | Round manifests (schema 2), branch preview/creation, trainer step journals, session state, and `ModelRef` loading |
| [`src/corsi/substrate/`](../../../src/corsi/substrate/) | Scope enforcement, dual-line CAS snapshots (`storage/`), V2 sandbox (`sandbox/{backends,control,egress}/`), two-stage evaluation (`evaluation/`), SQLite leasing (`leasing/`), metering, and observability |
| [`src/corsi/adapters/`](../../../src/corsi/adapters/) · [`src/corsi/agents/`](../../../src/corsi/agents/) | Shared adapter utilities, model Targets (`causal_lm/`, `jev_model/`, `harness/`), and harness backend environments |
| [`adapters/`](../../../adapters/) | Top-level official adapters: `benchmarks/`, `targets/`, and `workers/` |
| [`library/`](../../../library/) | Shared stage operators (`common/`), built-in algorithm recipes (`algorithms/`), and domain strategies (`domains/`) |
| [`src/corsi/run/`](../../../src/corsi/run/) · [`src/corsi/views/`](../../../src/corsi/views/) | CLI, recipe assembly, sandbox configuration, hotfix entry points, archive views, and comparison reports |
| [`apps/rsi_lab/`](../../../apps/rsi_lab/) · [`plugins/rsi-lab/`](../../../plugins/rsi-lab/) | Standalone RSI Lab web app (including `LocalModelRunner` protocol) and WorkSwarm desktop plugin |

For container tasks, Target sends the task and candidate snapshot to the broker. The broker manages the task container. A separate Responses gateway holds upstream credentials and records usage. These components share process management and sandbox command handling. [Broker task client](../../../src/corsi/adapters/shared/broker_task.py) · [Broker service](../../../src/corsi/substrate/sandbox/experiment_broker.py) · [Responses gateway](../../../src/corsi/substrate/sandbox/gateways/responses.py) · [Process management](../../../src/corsi/substrate/process) · [Sandbox commands](../../../src/corsi/substrate/sandbox/process.py)

**Further reading** · [Run identity, scheduling, leases, and recovery](execution-and-recovery.md) · [Storage, dual-line snapshots, and scoped workspaces](storage-and-workspace.md) · [Evaluation and version comparison](evaluation-and-comparison.md) · [V2 three-boundary clean sandbox architecture](sandbox-architecture.md) · [Develop algorithms, benchmarks, and harnesses](../how-to/develop-corsi.md)
