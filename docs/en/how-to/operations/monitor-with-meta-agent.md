# Monitor Experiments with Meta Agent

This guide explains how to run an external Meta Agent watcher alongside an active experiment to periodically inspect committed progress and queue narrowly scoped hotfix proposals on stalls, timeouts, or plateaus.

## When to Use and Prerequisites

- **Use when**: Long-running evolutions need automated round-boundary monitoring with allow-listed parameter adjustments while keeping the active round and frozen results intact.
- **Not applicable**: For manual between-round edits, see [Modify run config between rounds](hotfix-config.md).
- **Prerequisites**: An initialized and running experiment, a dedicated monitor workspace directory, a `meta.yaml` policy file, and separate diagnosis model credentials.

## Local Prompt Repair

New runs using the serial `default` orchestrator may opt into `orchestrator.operators.optimize: {use: meta_prompt_repair, config: {repair: null}}` and authorize it inside `meta.yaml`:

```yaml
allow:
  orchestrator.operators.optimize.config.repair:
    type: prompt
    group: prompt
    max_chars: 300
```

The monitor additionally reads the incumbent `prompts/system.md` and recent public Train inputs, responses, and scores. Proposals apply a single uniquely matching paragraph replacement (`sha256`, `old_text`, `new_text`, max 300 chars, single-line). Hash or text mismatches are rejected. Proposed edits still pass through Scope, Filter, and Gate; Validation/Test data never enters diagnosis.

`meta_prompt_repair` only consumes external proposals and never invokes a model autonomously. It cannot be hot-swapped onto runs that started with another Optimize implementation.

## Steps

### 1. Create `meta.yaml`

```yaml
metric: score
# For group games, qualify by role, e.g. collector.score.
direction: maximize
min_improvement: 0.01
interval: 300
stall_seconds: 1800
plateau_rounds: 5
observe_rounds: 3
queued_seconds: 1800
allow:
  loop.stage_timeout:
    group: stage-timeout
    min: 10
    max: 300
    max_relative: 0.2
    step: 1
diagnosis:
  timeout: 120
  token_limit: 4096
  worker:
    provider: openai
    model_name: YOUR_MODEL
    client:
      module: corsi.substrate.metering.model_client
      name: AgentCoreClient
      config:
        model: YOUR_MODEL
        client_provider: OpenAI
        api_base: https://YOUR_PROVIDER/v1
        api_key_env: META_AGENT_API_KEY
        timeout: 60
        max_tokens: 1024
```

Credentials are supplied via environment variables only, never written into YAML. Diagnosis usage is metered separately and saved under `diagnoses/` in the monitor workspace.

Every field must declare explicit authorization, group, and hard bounds. Allowed targets include `loop.stage_timeout`, `loop.stage_overrides.<stage>.timeout`, `loop.max_retries`, `loop.scheduling.parallelism`, `loop.scheduling.quotas.search.frontier`, `loop.scheduling.quotas.compute.slots`, `loop.scheduling.quotas.model.worker_limit`, `loop.scheduling.quotas.model.target_limit`, `loop.scheduling.clock_budget.working_timeout_sec`, `loop.scheduling.clock_budget.wall_timeout_sec`, and supported `rollout` `batch_size` / `num_samples`. Changing algorithms, source code, targets, benchmarks, graders, Scope, total budgets, or credentials is forbidden. At most two leaf fields in the same group may change per proposal (default relative cap 20%; integers require explicit `step`).

### 2. Run One-Shot Tick, Status, or Continuous Monitor

Replace paths with your local directories:

```sh
corsi meta-agent tick --output /runs/my-experiment --workspace /monitor/my-experiment --config meta.yaml
corsi meta-agent status --output /runs/my-experiment --workspace /monitor/my-experiment --config meta.yaml
corsi meta-agent monitor --output /runs/my-experiment --workspace /monitor/my-experiment --config meta.yaml
```

`tick` runs a single inspection; `monitor` loops continuously (`Ctrl+C` stops only the watcher, never the experiment). Terminated runs receive at most one final diagnosis without submitting patches.

## Verification

Check `corsi meta-agent status` and the append-only `event-*.json` records inside the monitor workspace:

- A submission stays `queued` until the archive confirms consumption on the next round, then transitions to `applied`.
- No overlapping edits are submitted during `observe_rounds`; at window end the monitor records `improved`, `regressed`, or `inconclusive`.
- New anomalies trigger `repair_blocked`, preserving evidence and halting further proposals. Manual hotfixes pause automatic proposals until their observation window clears.
- One experiment binds to one monitor workspace; never delete experience logs to retry unconfirmed requests.

## Related Reference

- [Modify run config between rounds](hotfix-config.md)
- [CLI reference](../../reference/cli.md)
