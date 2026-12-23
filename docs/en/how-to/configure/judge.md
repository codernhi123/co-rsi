# Configure Declarative Judges and Hybrid Evaluation

This guide explains how to configure `ConfiguredBenchmark`, `HybridBenchmark`, and declarative Gate policies for open-ended tasks or benchmarks that combine native grading with additional rule/LLM/VLM checks, plus how offline artifact regrading works.

## When to Use and Prerequisites

- **Use when**: Evaluating reports, slides, documents, or multi-artifact outputs without exact reference answers, or layering required quality checks on top of a native benchmark such as HumanEval+.
- **Not applicable**: Keep native benchmarks directly (e.g., SWE-bench) when their built-in evaluator already covers all requirements.
- **Prerequisites**: A runnable Target/Worker setup, original task requirements text, judge model credential env vars (if using LLM/VLM checks), and a pre-built local `renderer_image` (such as `corsi-artifact-pilots:local`) when rendering PPT/PDF/Office artifacts.

## Steps

### 1. Prepare the Task Check Manifest (`tasks.json`)

Each entry defines `plan`, `split`, `evidence`, and `references` (see `examples/configured_judge/tasks.json` for a runnable example):

- `plan`: `task_id`, raw `requirements`, and `checks` (source text, method, evidence ID, `required`, `weight`, `params`, and `feedback`).
- `evidence`: `id`, `source` (`answer` / `artifact` / `reference`), `name`, `format`, `selector`, and `public`. Artifact `name` must match a published `result_artifacts` key.
- `references`: map to `{text, public}`; private references remain frozen in private preparation outputs and never enter task inputs.
- `split`: `train`, `val`, or `test`. Only `train` exposes permission-filtered per-check feedback.

Supported check methods include `equals`, `number_close`, `contains`, `llm`, `vlm`, and read-only multi-step `agent` checks. Supported formats cover text, JSON paths, CSV ranges, DOCX, PDF text/layout, XLSX cells and recalculated values (`xlsx_recalculated_number`), and PPTX slides/tables/charts (`pptx_page`, `pptx_table`, `pptx_chart`).

Generate and freeze a reviewed manifest with the draft/confirm workflow:

```sh
PYTHONPATH=src:. .venv/bin/python -m corsi.adapters.benchmark.common.judge.planning draft --input tasks.json --output draft.json
PYTHONPATH=src:. .venv/bin/python -m corsi.adapters.benchmark.common.judge.planning confirm --input draft.json --output confirmed.json --reviewer '<reviewer>' --digest '<draft.digest>'
```

### 2. Bind `ConfiguredBenchmark` and Gate in Your Recipe

Merge the snippet below into `evaluation` and `orchestrator` of a working experiment config (see `examples/configured_judge/README.md` for full options):

```yaml
evaluation:
  benchmark:
    module: corsi.adapters.benchmark.configured.benchmark
    name: ConfiguredBenchmark
    config:
      manifest: confirmed.json
      model:
        name: <judge-model>
        base_url_env: CORSI_JUDGE_BASE_URL
        api_key_env: CORSI_JUDGE_API_KEY
  primary_metric: quality_lower_bound
orchestrator:
  operators:
    gate:
      use: task_function_gate
      config:
        function:
          module: corsi.adapters.benchmark.common.judge.policy
          name: admit
```

Set `model: null` for deterministic rule-only tasks (zero model calls, explicit zero-usage receipt). High model scores never override a failed `required: true` check.

### 3. Combine Native and Additional Checks (`HybridBenchmark`)

To keep native pass/fail grading as the primary metric while enforcing extra checks:

```yaml
evaluation:
  benchmark:
    module: corsi.adapters.benchmark.hybrid.benchmark
    name: HybridBenchmark
    config:
      native:
        module: corsi.adapters.benchmark.humanevalplus.benchmark
        name: HumanEvalPlus
        config:
          dataset: frozen-data.jsonl
          task_ids: [HumanEval/0]
          image: corsi-evalplus:0.3.1
      checks:
        manifest: checks.json
      native_requirements:
        correct: 1
  primary_metric: native.correct
```

Optionally configure `evaluation.pairwise` with `corsi.adapters.benchmark.configured.pairwise.ConfiguredPairwiseEvaluator` (`paths` or `sources`) for swapped-order blind comparisons.

### 4. Regrade Collected Artifacts Offline

For two-stage container tasks, `regrade_from_manifest` re-runs Stage B on a verified `ArtifactManifest` without re-executing the candidate (`agent_execution=None`, linked to `source_execution_id`). It validates source completion, matching `task_id`, required inputs, and SHA-256 digests on disk, raising `RegradeError` if any check fails.

## Verification

Run `corsi report --output <run-dir> --format json` and verify all four metrics together (never promote on `quality_lower_bound` alone):

| Metric | Meaning |
| --- | --- |
| `quality_lower_bound` | Confirmed quality lower bound over fixed total weight; unknown/error items add 0 |
| `coverage` | Fraction of checks with decisive outcomes (`pptx_page` covers referenced slides only) |
| `judgment_ready` | True only when all checks produced decisive verdicts |
| `required_pass` | True only when every required check passed; cannot be bypassed by pairwise wins |

## Related Reference

- [Configured judge example](../../../../examples/configured_judge/README.md)
- [Evaluation, version comparison, regrade boundaries, and dual-track metering](../../explanation/evaluation-and-comparison.md)
- [Model pricing specification](../../reference/model-pricing.md)
