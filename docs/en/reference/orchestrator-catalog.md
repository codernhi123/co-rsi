# Built-in orchestrators and algorithms

This page is the single source of truth for Co-RSI's 32 built-in orchestrators (`corsi.orchestration.orchestrator.BUILTINS`) and 25 directories under `corsi/algorithm/`. See [Operator catalog](operator-catalog.md) for stage operators and [Supported components](supported-components.md) for Harnesses and Benchmarks.

## General-purpose orchestrators

| Name | Category | Purpose | Source |
| --- | --- | --- | --- |
| `default` | General | Generate and evaluate one candidate per round | [default.py](../../../corsi/orchestration/orchestrator/default.py) |
| `multi_candidate` | General | Share one diagnosis across multiple candidates, filtering and admitting separately | [multi_candidate.py](../../../corsi/orchestration/orchestrator/multi_candidate.py) |
| `evaluation` | General | Run evaluation only without evolution edits | [evaluation.py](../../../corsi/orchestration/orchestrator/evaluation.py) |
| `artifact_group` | General | Coordinate collaborative optimization of group artifacts | [artifact_group.py](../../../corsi/orchestration/orchestrator/artifact_group.py) |
| `tree_exploration` | General | Organize multi-parent tree exploration | [tree_exploration.py](../../../corsi/orchestration/orchestrator/tree_exploration.py) |
| `composite` | General | Compose stages as a sequence, DAG, or agent router with per-stage Scope | [composite.py](../../../corsi/orchestration/orchestrator/composite.py) |
| `six_stage` | General | Six-stage evolution orchestrator built on orthogonal primitives (`compute`/`edit`/`rollout`/`evaluate`/`retain`) and `RunState` | [six_stage.py](../../../corsi/orchestration/orchestrator/six_stage.py) |
| `pipeline` | Compat | Compatibility entry for legacy pipeline Recipes (new runs use platform execution) | [pipeline.py](../../../corsi/orchestration/orchestrator/pipeline.py) |

## Algorithm orchestrators

Algorithm recipes define strategy combinations while experiment configs select Target, Scope, Benchmark, and Worker. `population` maps to the `gepa` algorithm directory.

| Name | Algorithm | Purpose | Recipe & source |
| --- | --- | --- | --- |
| `ace` | ACE | Update a reusable Playbook from task feedback | [Recipe](../../../corsi/algorithm/ace/recipe.yaml) · [Source](../../../corsi/algorithm/ace/orchestrator.py) |
| `adas` | ADAS | Code-space Meta Agent Search: architecture archive (95% Bootstrap CI), self-reflection, and debug loop | [Docs](../../../corsi/algorithm/adas/README.md) · [Source](../../../corsi/algorithm/adas/orchestrator.py) |
| `ahe` | AHE | Modify the Harness from failure diagnosis with attribution-based admission | [Recipe](../../../corsi/algorithm/ahe/recipe.yaml) · [Source](../../../corsi/algorithm/ahe/orchestrator.py) |
| `arbor` | Arbor | Persistent hypothesis tree (IdeaTree), bottom-up insight backpropagation, and held-out merge gate | [Docs](../../../corsi/algorithm/arbor/README.md) · [Source](../../../corsi/algorithm/arbor/orchestrator.py) |
| `autosaddler` | AutoSaddler | Trace-driven mini-batch harness optimization, Capability-to-Steering scheduling, and EvoDAG composition | [Docs](../../../corsi/algorithm/autosaddler/README.md) · [Source](../../../corsi/algorithm/autosaddler/orchestrator.py) |
| `darwinx` | DarwinX | Natural-selection population evolution, anti-cheat guards, semantic verifier, and QD archiving | [Docs](../../../corsi/algorithm/darwinx/README.md) · [Source](../../../corsi/algorithm/darwinx/orchestrator.py) |
| `dgm` | DGM | Open-ended archive evolution, score-and-children-weighted sampling, and staged Train evaluation | [Recipe](../../../corsi/algorithm/dgm/recipe.yaml) · [Source](../../../corsi/algorithm/dgm/orchestrator.py) |
| `dynamic_cheatsheet` | Dynamic Cheatsheet (offline cumulative) | Label-free 6-section Curator, inline/standalone cheatsheet modes, multi-round refinement, and optional Validation selection | [Docs](../../../corsi/algorithm/dynamic_cheatsheet/README.md) · [Source](../../../corsi/algorithm/dynamic_cheatsheet/orchestrator.py) |
| `evo_harness` | Evo-Harness | Batch execution reflection and two-level skill curation with `offline` and `online` modes | [Docs](../../../corsi/algorithm/evo_harness/README.md) · [Source](../../../corsi/algorithm/evo_harness/orchestrator.py) |
| `evoprompt` | EvoPrompt | Discrete prompt population optimization with LLM-driven GA/DE operators and Validation selection | [Docs](../../../corsi/algorithm/evoprompt/README.md) · [Source](../../../corsi/algorithm/evoprompt/orchestrator.py) |
| `harness2` | Harness² | Open-world two-level recursive agent harnessing with label-free Propose–Probe–Compose, blind selection, and domain improvement library | [Docs](../../../corsi/algorithm/harness2/README.md) · [Source](../../../corsi/algorithm/harness2/orchestrator.py) |
| `hgm` | HGM (simplified) | Clade-evidence parent sampling with asynchronous single-task binary Train evaluations | [Docs](../../../corsi/algorithm/hgm/README.md) · [Source](../../../corsi/algorithm/hgm/orchestrator.py) |
| `hyperagents` | HyperAgents | Metacognitive co-evolution (Task + Meta), dynamic top-k midpoint sampling, and staged Train eval | [Recipe](../../../corsi/algorithm/hyperagents/recipe.yaml) · [Source](../../../corsi/algorithm/hyperagents/orchestrator.py) |
| `meta_harness` | Meta-Harness | Full-history experience filesystem, multi-candidate Pareto frontier search, and smoke screening | [Recipe](../../../corsi/algorithm/meta_harness/recipe.yaml) · [Source](../../../corsi/algorithm/meta_harness/orchestrator.py) |
| `memevolve` | MemEvolve | 4-phase memory architecture meta-evolution (LiteAgent Python Memory Rail / declarative compat), AST validation + repair, and two-stage multi-objective tournament | [Docs](../../../corsi/algorithm/memevolve/README.md) · [Source](../../../corsi/algorithm/memevolve/orchestrator.py) |
| `miprov2` | MIPROv2 | Train demo bootstrapping, grounded instruction proposal, and multivariate categorical TPE joint search | [Docs](../../../corsi/algorithm/miprov2/README.md) · [Source](../../../corsi/algorithm/miprov2/orchestrator.py) |
| `modular_rsi` | ModularRSI | Contrastive trajectory bucketing, scope-isolated module evolution, two-lane rebase, and triple gates | [Docs](../../../corsi/algorithm/modular_rsi/README.md) · [Source](../../../corsi/algorithm/modular_rsi/orchestrator.py) |
| `opro` | OPRO | Generate new candidates from candidate text and training score history | [Recipe](../../../corsi/algorithm/opro/recipe.yaml) · [Source](../../../corsi/algorithm/opro/orchestrator.py) |
| `population` | GEPA | Evolve instructions with training reflection and Validation Pareto selection | [Recipe](../../../corsi/algorithm/gepa/recipe.yaml) · [Source](../../../corsi/algorithm/gepa/orchestrator.py) |
| `rrsi` | RRSI | Coordinate candidate proposal, critic filtering, and scoring feedback | [Recipe](../../../corsi/algorithm/rrsi/recipe.yaml) · [Source](../../../corsi/algorithm/rrsi/orchestrator.py) |
| `skilladam` | SkillAdam | Stage 0 cold-start, variance-driven EMA edit budget, multi-tier fallback diff, and 6-action MomentumTracker | [Docs](../../../corsi/algorithm/skilladam/README.md) · [Source](../../../corsi/algorithm/skilladam/orchestrator.py) |
| `skillopt` | SkillOpt | Patch path, cosine edit budgets, and cross-epoch slow guidance delivering Validation-best snapshots | [Docs](../../../corsi/algorithm/skillopt/README.md) · [Source](../../../corsi/algorithm/skillopt/orchestrator.py) |
| `textgrad` | TextGrad | Two-hop textual backpropagation, batch gradient reduction, TGD with momentum/gradient memory, and Validation Revert | [Docs](../../../corsi/algorithm/textgrad/README.md) · [Source](../../../corsi/algorithm/textgrad/orchestrator.py) |
| `wallace` | Wallace | Search a tree of Harness edits with adaptive Train measurement and held-out selection | [Docs](../../../corsi/algorithm/wallace/README.md) · [Source](../../../corsi/algorithm/wallace/orchestrator.py) |

Note: `corsi/algorithm/model_harness_rsi/` provides Model RSI operator implementations (`jev_slice_diagnoser`, `jev_prob_guard`, `jev_hook_live_guard`, `model_recipe_optimizer`, `model_rsi_retention_cost_gate`) without registering a standalone orchestrator; see [Model RSI guide](../how-to/configure/model-rsi.md).
