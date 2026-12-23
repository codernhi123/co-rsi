# Minimal Recipe Assembly and Target Model

Co-RSI compresses experiment entrypoints to ~15 declarative lines in `recipe.yaml`, resolving deterministic three-layer defaults, `HarnessCapabilities`, and `target.kind` boundaries into an auditable frozen recipe before execution starts.

---

## 1. Why Co-RSI Uses Minimal Recipes

Forcing users to spell out all six stage operators, container image digests, budget settings, and scope rules invites silent misconfiguration. Instead, each component supplies audited defaults, and `corsi plan` expands everything statically with field-level `provenance` before containers or model endpoints are touched.

```yaml
name: searchqa-gepa

target:
  kind: agent
  backend: liteagent

orchestrator:
  preset: gepa

evaluation:
  benchmark:
    use: searchqa
    profile: smoke
```

---

## 2. Precedence and the Agent vs Workspace Split

Resolution strictly follows **Explicit user fields > Algorithm preset / Data profile > Component defaults**. The unified configuration separates target execution via `target.kind` while enforcing identical `ScopeGuard` boundaries before any snapshot is committed:

| Dimension | `target.kind: agent` | `target.kind: workspace` |
| --- | --- | --- |
| **Evolved assets** | System prompts, skills, component manifests, and managed Harness assets | Engineering files (Python/C++), game strategies, or structured artifacts |
| **Core adapters** | `AgentTarget` + `AgentWorker` delegating to registered Harnesses | `WorkspaceTarget` + `LocalCommandBenchmark` (or domain evaluators) |
| **Typical examples** | `searchqa`, `aime`, `hello_world` | `workspace_quickstart`, `cannbench`, `paper_refinement` |
| **Editable boundary** | Paths/modules allowed under `scope.editable` (e.g., `prompts/system.md`) | Repository files declared editable (e.g., `seed/solution.py`) |

`corsi plan --config <yaml> --format json` compiles `ResolvedRecipe` locally with zero side effects and reports the resolved algorithm maturity, orchestrator/operator bindings, target kind, 3-tier Scope, dataset splits, image tags, model env keys, and per-field provenance.

---

## 3. Capability Consolidation and Fail-Closed Boundaries

1. **Unified Harness capability declarations**: `HarnessCapabilities` in [corsi/harness/](../../../corsi/harness/) centralizes `supports_target`, `supports_worker`, `supports_session`, and `supports_source_build` so callers avoid per-backend special cases (`corsi harness list`).
2. **Pre-flight and writeback rejection**: Selecting incompatible pairings (such as `skillopt` without declared Skill assets) fails during `corsi plan`; candidate edits touching `readonly` or `no_access` paths are rejected by `ScopeGuard` prior to snapshot commit.
3. **Version anchoring**: Resolved recipes and checkpoints stamp `schema_version` and `corsi_version` so `--resume` verifies compatibility deterministically.

Source entrypoints: [Experiment assembly](../../../corsi/application/experiment.py) · [Recipe composition](../../../corsi/application/recipe/composition.py) · [Harness registry](../../../corsi/harness/registry.py)

---

**Further reading** · [Co-RSI architecture](architecture.md) · [Run identity, scheduling, leases, and recovery](execution-and-recovery.md) · [Experiment configuration reference](../reference/experiment-config.md)
