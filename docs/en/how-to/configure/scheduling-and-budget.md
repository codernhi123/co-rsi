# Configure Scheduling, Dual-Clock Timeouts, and Cost Budgets

This guide explains how to configure the three-tier `loop.scheduling` interface, `clock_budget` dual-clock timeouts, `broker.max_calls`, and frozen model pricing tables, and how to verify usage and cost attribution in reports.

## When to Use and Prerequisites

- **Use when**: Tuning parallel candidate throughput, binding exclusive GPU/NPU leases, preventing false timeouts during HTTP 429 backoff or queueing, or enabling USD/CNY cost estimation.
- **Prerequisites**: Knowledge of host/cgroup CPU and memory limits (auto-detected under Linux cgroups v2/v1) and published per-million-token rates for your models if estimating cost.

## Steps

### 1. Choose a `loop.scheduling` Tier

Scheduling uses `loop.scheduling` (legacy `loop.concurrency` is removed) with three progressive tiers:

| Tier | Configuration | When to Use |
| --- | --- | --- |
| Tier 1 (zero-config) | Omit or set `{}` | Auto-derives safe slots (capped at 4) from host/cgroup limits with AIMD enabled |
| Tier 2 (intent) | `parallelism`, `profile` (`conservative` / `balanced` / `aggressive`), optional `devices` | Quick concurrency scaling and device scoping |
| Tier 3 (expert) | Explicit `quotas.{search,model,compute,exclusive}`, `clock_budget`, `max_staleness` | Fine-grained Worker/Target isolation, compute caps, and dual-clock budgets |

Profile multipliers are `conservative` (`0.5`), `balanced` (`1.0`), and `aggressive` (`1.5`). Full Tier 3 example:

```yaml
loop:
  max_attempts: 8
  run_seed: 42
  budget:
    price_file: config/model_prices.yaml
    token_limit: 2000000
    cost_limit: 50.0
  scheduling:
    parallelism: 4
    profile: balanced
    max_staleness: 2
    clock_budget:
      wall_timeout_sec: 1800
      working_timeout_sec: 600
      acquire_timeout_sec: 120
      teardown_timeout_sec: 30
    quotas:
      search:
        frontier: 4
      model:
        worker_limit: 4
        target_limit: 8
        aimd_enabled: true
        base_backoff_sec: 0.5
        max_backoff_sec: 30.0
      compute:
        slots: 4
        cpu_cores: 2
        memory_mb: 4096
      exclusive:
        devices: ["0", "1"]
```

- `working_timeout_sec` ticks only in `Running/Active` and pauses during queueing, 429 backoff, slot lending, and teardown; `wall_timeout_sec` bounds total end-to-end latency.
- Set `working_timeout_sec: null` to disable the active-work cap. `acquire_timeout_sec` and `teardown_timeout_sec` prevent hangs during acquisition and cleanup.
- For local model gateways, set top-level `broker.max_calls` to cap per-task calls.

### 2. Configure a Frozen Model Pricing Table

Pricing files are resolved in order: `loop.budget.price_file` → `CORSI_PRICES_FILE` → `${XDG_CONFIG_HOME:-~/.config}/corsi/model_prices.yaml`, then frozen to `preparation/prices.yaml` inside the run directory so resumes stay reproducible.

Copy `corsi/substrate/model/model_prices.example.yaml` and populate rates (unit is always `per_million_tokens`, decimal strings, `null` for unknown):

```yaml
unit: per_million_tokens
providers:
  openai:
    models:
      gpt-4o-mini:
        currency: USD
        pricing:
          mode: fixed
          rates:
            input: "0.15"
            cache_read: "0.075"
            cache_write: null
            output: "0.60"
```

See [Model pricing specification](../../reference/model-pricing.md) for `request_tier` rules and validation constraints.

### 3. Validate Before Running

```sh
corsi agent plan --config my-experiment.yaml
corsi doctor --config my-experiment.yaml --components
```

Unknown keys, non-positive values, `max_backoff_sec < base_backoff_sec`, and duplicate pricing entries fail fast during preparation.

## Verification

Run `corsi report --output <run-dir> --format json` and check:

- Target and Worker usage are metered separately without double counting.
- Missing receipts or `null` rates remain marked incomplete/unknown rather than coerced to `0`.
- HTTP 429 rate limits move tasks to `Suspended` backoff rather than tripping `working_limit`. On `InfeasibleRequestError`, verify `quotas.exclusive.devices` against available host hardware.

## Related Reference

- [Run identity, scheduling, leases, and recovery](../../explanation/execution-and-recovery.md)
- [Experiment configuration reference](../../reference/experiment-config.md)
- [Model pricing specification](../../reference/model-pricing.md)
- [Modify run config between rounds](../operations/hotfix-config.md)
