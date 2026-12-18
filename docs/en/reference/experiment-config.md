# Experiment configuration

[SearchQA example configuration](../../../examples/searchqa_harness/searchqa.yaml)

User configurations load uniformly through `corsi prepare/run/evaluate/doctor --config <path>`, omit `schema_version`, and declare `target.kind` (`agent` or `workspace`); legacy `extends`, `schema_version: 1/2/3`, and top-level `agent:` are no longer supported.

With `target.kind: agent`, canonical top-level sections are `name`, `target`, `worker`, `scope`, `orchestrator`, `loop`, and `evaluation` (with optional `transfer`, `broker`, and `trace_reference`):

- `target.runtime` — Role that executes the candidate.
- `target.system_prompt` — Target system instruction text.
- Top-level `worker` — Backend used for diagnosis or editing.
- `scope` — Unified editing scope (`editable`, `readonly`, `no_access`, `modules`); omit for pure evaluation baselines.
- `evaluation.benchmark` — Benchmark selection, variant, splits, and sampling configuration.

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

Use `evaluation.benchmark.use: swebench` for official patch scoring. For SWE-bench Lite, put the instance IDs for each split in `evaluation.benchmark.config.instances` and make the counts match the selected lists. For `source: swebench_verified_v1`, supply the same instance lists or omit them to derive disjoint local Train/Val/Test splits from the pinned dataset, `counts`, and `seed`. Verified publishes a single official Test split. Scores from these local partitions must be reported separately from official leaderboard scores. To supply a manifest, use `source: local_manifest` and set `manifest`, `sha256`, `counts`, and `seed` under `evaluation.benchmark.config`. Relative manifest paths resolve from the experiment configuration directory. [Recipes and runtime setup](../../../examples/swebench/README.md) · [Verified setup](../../../examples/swebench/VERIFIED.md)

## Local Broker and Transfer

Set `broker.max_calls` to limit the number of model requests per task through the local gateway. The run checks Target and Worker requests against this limit before dispatch.

Set `target.runtime.score_on_execution_timeout: true` for a JiuwenSwarm Target that uses a Broker Task and the trusted model gateway. The Target verifies that the task timed out, exited and was cleaned up. If its evaluation retries are exhausted, the Benchmark's failure score applies to that task and the evaluation continues with the remaining tasks. The report retains the timeout, the original denominator, and known and unknown usage. The policy is recorded in the evaluation conditions.

Use `broker.artifact_stores` to mount trusted artifact directories read-only in the local Broker. Keys use the `CORSI_*_ARTIFACTS` environment variable names. A value of `{dataset_cache: SUBDIRECTORY}` selects a directory under the dataset cache. Use `{target_source: artifacts}` to select the artifact directory under `target.runtime.source_environment`. The run records the resolved absolute paths for resume.

Declare frozen resource transfer under top-level `transfer: {from, resources, method?}` with `loop.max_attempts: 0` and `orchestrator.use: evaluation`.
