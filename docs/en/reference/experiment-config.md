# Experiment configuration

[SearchQA example configuration](../../../examples/searchqa/recipe.yaml)

User configurations load uniformly through `corsi prepare/run/evaluate/doctor --config <path>`, omit `schema_version`, and declare `target.kind` (`agent` or `workspace`); legacy `extends`, `schema_version: 1/2/3`, and top-level `agent:` are no longer supported.

Canonical top-level keys (`TOP_LEVEL_KEYS` in `corsi/application/experiment.py`): `name`, `target`, `worker`, `scope`, `orchestrator`, `loop`, `evaluation`, `broker`, `sandbox`, `trace_reference`, and `audit_initial_version`.

## `target.kind: agent` vs `target.kind: workspace`

- **`target.kind: agent`**: evolves an Agent Harness. `target` accepts `kind`, `backend`, `environment`, `resources`, `components`, `system_prompt`, and `runtime`; top-level `worker` configures diagnosis/editing; `scope` defines `editable`, `readonly`, `no_access`, and `modules` (optional for pure evaluation baselines).
- **`target.kind: workspace`**: evolves a generic workspace or model recipe (direct Recipe). Declares `target.source`, `include`/`exclude`, and `target.adapter` (`module`/`name`/`config`), plus optional top-level `trainer` (e.g., `JevDecisionTrainerAdapter`). See [jev_4b_model_rsi.yaml](../../../examples/jev_model_rsi/jev_4b_model_rsi.yaml).

`evaluation.benchmark` configures Benchmark selection, variant, splits, and sampling:

```yaml
evaluation:
  benchmark:
    use: searchqa
    variant: skillopt-hard-f1
    config:
      source: skillopt2000
      counts: {train: 2, val: 1, test: 1}
      seed: 42
```

For local QA inputs, use `evaluation.benchmark.config.source: local` and `splits`. A custom Benchmark uses `module` and `name` in place of `use` and `variant`.

## SWE-bench

Use `evaluation.benchmark.use: swebench` for official patch scoring. For SWE-bench Lite, put the instance IDs for each split in `evaluation.benchmark.config.instances` and make the counts match the selected lists. For `source: swebench_verified_v1`, supply the same instance lists or omit them to derive disjoint local Train/Val/Test splits from the pinned dataset, `counts`, and `seed`. Verified publishes a single official Test split; scores from local partitions must be reported separately from official leaderboard scores. To supply a manifest, use `source: local_manifest` and set `manifest`, `sha256`, `counts`, and `seed` under `evaluation.benchmark.config`. [Recipes and runtime setup](../../../examples/swebench/README.md) · [Verified setup](../../../examples/swebench/VERIFIED.md)

## Final Test (`audit_initial_version`)

Top-level `audit_initial_version` defaults to `true`. When set to `false` in an evolution config and the initial snapshot remains selected, `run --audit-final` marks Test as skipped in the report while retaining Train and Validation results. If an improved candidate is selected, Test still runs.

## `loop.scheduling` three-tier scheduling

Scheduling uses `loop.scheduling` (replacing legacy `loop.concurrency`) in three progressive tiers:

- **Tier 1 (zero-config)**: empty `{}`; safely derives concurrency slots and AIMD model pools from host/cgroup CPU and memory.
- **Tier 2 (single knob)**: set `parallelism` (positive int), `profile` (`conservative` / `balanced` / `aggressive`), and optional `devices`.
- **Tier 3 (expert overrides)**: set `quotas.{search,model,compute,exclusive}`, `clock_budget.{wall_timeout_sec,working_timeout_sec,acquire_timeout_sec,teardown_timeout_sec}`, and `max_staleness`.

```yaml
loop:
  max_attempts: 4
  run_seed: 42
  scheduling:
    parallelism: 4
    profile: balanced
    clock_budget:
      wall_timeout_sec: 1800
      working_timeout_sec: 600
      acquire_timeout_sec: 120
      teardown_timeout_sec: 30
```

`quotas.search` accepts `frontier`; `quotas.model` accepts `worker_limit`, `target_limit`, `aimd_enabled`, `base_backoff_sec`, `max_backoff_sec`; `quotas.compute` accepts `slots`, `cpu_cores`, `memory_mb`; `quotas.exclusive` accepts `devices`.

## `sandbox` declarative block

Top-level `sandbox:` is validated by `corsi/application/sandbox_environment.py`:

| Key | Purpose and values |
| --- | --- |
| `backend` | Backend name or plugin reference, default `os_light` (`os_light`, `docker`, `remote_broker`) |
| `runtime` | Isolation runtime hint: `os_light`, `runc`, `runsc`, `microvm` |
| `isolation_level` | Explicit required level: `os_light`, `runc`, `runsc`, `microvm` (fail-closed) |
| `network` | Network mode: `no-network` or `egress-gateway` (default) |
| `image_policy` | Image policy: `standard` (default) or `audited` |
| `allow_loopback_model` | Allow Egress Vault access to loopback model endpoints (default `false`) |
| `dev_mount_source` | Bind-mount source root read-only at `/project` (default `false`) |
| `options` | Extra options mapping passed to the backend factory |
| `vault_bind_host` / `vault_advertised_endpoint` | Override `EgressVaultServer` bind host and container-reachable URL |
| `admission` / `admission_options` | Admission controller SPI name (default `local`) and constructor options |

See [Sandbox and isolation guide](../how-to/configure/sandbox.md).

## Local Broker and frozen transfer

Set `broker.max_calls` to limit the number of model requests per task through the local gateway. The run checks Target and Worker requests against this limit before dispatch.

Use `broker.artifact_stores` to mount trusted artifact directories read-only in the local Broker. Keys use `CORSI_*_ARTIFACTS` environment variable names. Values accept `{dataset_cache: SUBDIRECTORY}` or `{target_source: artifacts}` (resolved under `target.runtime.source_environment`). Resolved absolute paths are saved for resume.

Frozen resource transfer is invoked via CLI `corsi prepare/evaluate --from-run <source-dir> --resources <cats>` with `loop.max_attempts: 0` and `orchestrator.use: evaluation`.

Set `target.runtime.score_on_execution_timeout: true` for a JiuwenSwarm Target using a Broker Task and trusted model gateway. When timeout, exit, and cleanup are verified and evaluation retries are exhausted, the Benchmark failure score applies to that task and remaining tasks continue.

## Self-supervised and hybrid reward preset (`reward`)

Direct workspace recipes (`target.kind: workspace`) may declare an optional top-level `reward:` block (`mode: official | self | hybrid`, plus optional `manifest`, `model`, `mechanism_check_ids`, `lessons_log_path`, `max_official_regressions`, `include_coverage_gap`, `quality_weight`, `max_quality_regression`, and `native_metric`). Before component validation, `corsi.orchestration.reward.expand_reward` rewrites the inner native Benchmark into official-only, self-supervised (`configured`), or `hybrid` evaluation and binds `hybrid_coplay_diagnose` and `hybrid_coplay_gate`. See [Configure Grader-Prior Self-Reward and three-mode hybrid scoring](../how-to/configure/hybrid-reward.md).
