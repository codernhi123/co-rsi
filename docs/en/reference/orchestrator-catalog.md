# Built-in orchestrators and algorithms

This page is the single source of truth for Co-RSI's 28 built-in orchestrators (`library.common.orchestrators.BUILTINS`) and 22 directories under `library/algorithms/`. See [Operator catalog](operator-catalog.md) for stage operators and [Supported components](supported-components.md) for Harnesses and Benchmarks.

## General-purpose orchestrators

| Name | Category | Purpose | Source |
| --- | --- | --- | --- |
| `default` | General | Generate and evaluate one candidate per round | [default.py](../../../library/common/orchestrators/default.py) |
| `multi_candidate` | General | Share one diagnosis across multiple candidates, filtering and admitting separately | [multi_candidate.py](../../../library/common/orchestrators/multi_candidate.py) |
| `evaluation` | General | Run evaluation only without evolution edits | [evaluation.py](../../../library/common/orchestrators/evaluation.py) |
| `artifact_group` | General | Coordinate collaborative optimization of group artifacts | [artifact_group.py](../../../library/common/orchestrators/artifact_group.py) |
| `tree_exploration` | General | Organize multi-parent tree exploration | [tree_exploration.py](../../../library/common/orchestrators/tree_exploration.py) |
| `composite` | General | Compose stages as a sequence, DAG, or agent router with per-stage Scope | [composite.py](../../../library/common/orchestrators/composite.py) |
| `pipeline` | Compat | Compatibility entry for legacy pipeline Recipes (new runs use platform execution) | [pipeline.py](../../../library/common/orchestrators/pipeline.py) |

## Algorithm orchestrators

Algorithm recipes define strategy combinations while experiment configs select Target, Scope, Benchmark, and Worker. `population` maps to the `gepa` algorithm directory.

| Name | Algorithm | Purpose | Recipe & source |
| --- | --- | --- | --- |
| `ace` | ACE | Update a reusable Playbook from task feedback | [Recipe](../../../library/algorithms/ace/recipe.yaml) · [Source](../../../library/algorithms/ace/orchestrator.py) |
| `adas` | ADAS | Code-space Meta Agent Search: architecture archive (95% Bootstrap CI), self-reflection, and debug loop | [Docs](../../../library/algorithms/adas/README.md) · [Source](../../../library/algorithms/adas/orchestrator.py) |
| `ahe` | AHE | Modify the Harness from failure diagnosis with attribution-based admission | [Recipe](../../../library/algorithms/ahe/recipe.yaml) · [Source](../../../library/algorithms/ahe/orchestrator.py) |
| `arbor` | Arbor | Persistent hypothesis tree (IdeaTree), bottom-up insight backpropagation, and held-out merge gate | [Docs](../../../library/algorithms/arbor/README.md) · [Source](../../../library/algorithms/arbor/orchestrator.py) |
| `autosaddler` | AutoSaddler | Trace-driven mini-batch harness optimization, Capability-to-Steering scheduling, and EvoDAG composition | [Docs](../../../library/algorithms/autosaddler/README.md) · [Source](../../../library/algorithms/autosaddler/orchestrator.py) |
| `darwinx` | DarwinX | Natural-selection population evolution, anti-cheat guards, semantic verifier, and QD archiving | [Docs](../../../library/algorithms/darwinx/README.md) · [Source](../../../library/algorithms/darwinx/orchestrator.py) |
| `dgm` | DGM | Open-ended archive evolution, score-and-children-weighted sampling, and staged Train evaluation | [Recipe](../../../library/algorithms/dgm/recipe.yaml) · [Source](../../../library/algorithms/dgm/orchestrator.py) |
| `dynamic_cheatsheet` | Dynamic Cheatsheet (offline cumulative) | Accumulate a cheatsheet across Train tasks and evaluate the frozen version | [Docs](../../../library/algorithms/dynamic_cheatsheet/README.md) · [Source](../../../library/algorithms/dynamic_cheatsheet/orchestrator.py) |
| `evo_harness` | Evo-Harness | Batch execution reflection and two-level skill curation with `offline` and `online` modes | [Docs](../../../library/algorithms/evo_harness/README.md) · [Source](../../../library/algorithms/evo_harness/orchestrator.py) |
| `evoprompt` | EvoPrompt | Discrete prompt population optimization with LLM-driven GA/DE operators and Validation selection | [Docs](../../../library/algorithms/evoprompt/README.md) · [Source](../../../library/algorithms/evoprompt/orchestrator.py) |
| `harness2` | Harness² | Open-world two-level recursive agent harnessing with label-free Propose–Probe–Compose, blind selection, and domain improvement library | [Docs](../../../library/algorithms/harness2/README.md) · [Source](../../../library/algorithms/harness2/orchestrator.py) |
| `hgm` | HGM (simplified) | Clade-evidence parent sampling with asynchronous single-task binary Train evaluations | [Docs](../../../library/algorithms/hgm/README.md) · [Source](../../../library/algorithms/hgm/orchestrator.py) |
| `hyperagents` | HyperAgents | Metacognitive co-evolution (Task + Meta), dynamic top-k midpoint sampling, and staged Train eval | [Recipe](../../../library/algorithms/hyperagents/recipe.yaml) · [Source](../../../library/algorithms/hyperagents/orchestrator.py) |
| `memevolve` | MemEvolve (offline adaptation) | Evolve declarative memory snapshots using two-stage Train tournaments | [Docs](../../../library/algorithms/memevolve/README.md) · [Source](../../../library/algorithms/memevolve/orchestrator.py) |
| `meta_harness` | Meta-Harness | Full-history experience filesystem, multi-candidate Pareto frontier search, and smoke screening | [Recipe](../../../library/algorithms/meta_harness/recipe.yaml) · [Source](../../../library/algorithms/meta_harness/orchestrator.py) |
| `modular_rsi` | ModularRSI | Contrastive trajectory bucketing, scope-isolated module evolution, two-lane rebase, and triple gates | [Docs](../../../library/algorithms/modular_rsi/README.md) · [Source](../../../library/algorithms/modular_rsi/orchestrator.py) |
| `opro` | OPRO | Generate new candidates from candidate text and training score history | [Recipe](../../../library/algorithms/opro/recipe.yaml) · [Source](../../../library/algorithms/opro/orchestrator.py) |
| `population` | GEPA | Evolve instructions with training reflection and Validation Pareto selection | [Recipe](../../../library/algorithms/gepa/recipe.yaml) · [Source](../../../library/algorithms/gepa/orchestrator.py) |
| `rrsi` | RRSI | Coordinate candidate proposal, critic filtering, and scoring feedback | [Recipe](../../../library/algorithms/rrsi/recipe.yaml) · [Source](../../../library/algorithms/rrsi/orchestrator.py) |
| `skilladam` | SkillAdam | Compare skills on paired Train batches and adjust edit budgets from score variance | [Docs](../../../library/algorithms/skilladam/README.md) · [Source](../../../library/algorithms/skilladam/orchestrator.py) |
| `skillopt` | SkillOpt | Patch path, cosine edit budgets, and cross-epoch slow guidance delivering Validation-best snapshots | [Docs](../../../library/algorithms/skillopt/README.md) · [Source](../../../library/algorithms/skillopt/orchestrator.py) |

Note: `library/algorithms/model_harness_rsi/` provides Model RSI operator implementations (`jev_slice_diagnoser`, `jev_prob_guard`, `jev_hook_live_guard`, `model_recipe_optimizer`, `model_rsi_retention_cost_gate`) without registering a standalone orchestrator; see [Model RSI guide](../how-to/configure/model-rsi.md).
