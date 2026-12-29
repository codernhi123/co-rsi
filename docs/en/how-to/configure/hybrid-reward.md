# Configure Grader-Prior Self-Reward and three-mode hybrid scoring

This guide explains how to compile and freeze self-supervised verification manifests using the Grader-Prior cards and in-memory probes (`corsi/adapters/benchmark/judge`) and run controlled `official`, `self`, and `hybrid` RSI comparisons on tasks whose native evaluator only emits sparse `0/1` rewards or lacks a ready-made grading script.

## When to use and prerequisites

- **Applicable**: Multi-step spreadsheet modeling, SQLite/JSON state mutations, multi-turn policy compliance, and long-horizon conversational memory tasks (`target.kind: workspace`) where binary `0/1` rewards create flat optimization plateaus.
- **Not applicable**: Tasks whose native benchmark already returns dense continuous scores and actionable failure diagnostics.
- **Prerequisites**:
  1. The `Target` publishes public execution evidence under `result_artifacts` (if a bundled `Target` explicitly declares `run_official_eval: bool` in `target.adapter.config`, `self` mode sets it to `false`; standard Targets skip official grading directly at the Benchmark layer via `ConfiguredBenchmark`).
  2. When the manifest includes `llm` semantic checks, configure judge model environment variables (`temperature: null` omits the `"temperature"` field from HTTP requests, and optional positive integer `max_tokens` defaults to `4096`).

## Steps

### 1. Compile and freeze a manifest from grader priors and in-memory probes

`corsi/adapters/benchmark/judge` distills common grading invariants from 28+ open-source agent benchmarks into ten benchmark-agnostic lightweight process-state paradigm cards (`paradigm_cards.py`, containing no target-benchmark private grader logic; each card encodes deterministic routing triggers, an official-to-public state bridge, anti-false-kill rules, anti-hacking invariants, and recommended probes across `spreadsheet_accounting`, `office_docs_slides_pdf`, `stateful_db_multi_app`, `sequential_milestone_settings`, `multi_constraint_planning`, `cli_skill_pipeline`, `codebase_patch_evolution`, `research_report_synthesis`, `interactive_policy_dual_control`, and `conversational_memory_retrieval`) together with zero-dependency in-memory deterministic probes (`probes.py`, registered in `judge/checks.py` via `probe_registry.py`):

| Check method (`method`) | Evidence format and cap | Purpose |
| --- | --- | --- |
| `xlsx_workbook_probe` | `raw_bytes` (`<= 20MB`) | Inspect workbook formula counts, formula error cells (`#REF!`, `#DIV/0!`), and non-empty cell counts |
| `csv_schema_conservation` | `raw_bytes` or `text` | Verify column-order-invariant headers, primary-key uniqueness, source allowlists, and numeric column sum conservation |
| `sqlite_state_diff` | Before/after `raw_bytes` | Compare in-memory SQLite table insertions, deletions, and deterministic columns |
| `workspace_collateral_guard` | Before/after digest `json` | Guarantee zero unintended SHA-256 edits outside allowlisted workspace paths |
| `json_state_confirmation_guard` | Before/after state `json` + events `json` | Enforce record-level zero collateral edits scoped strictly to trusted `role="user"` authorization (excluding assistant tool arguments; empty or missing declared collections return `unknown`) and per-call user confirmation before high-consequence writes (one confirmation authorizes one write call; tool receipts do not consume confirmations; state mutations without recorded tool-call evidence fail) |

Build and freeze a `judge.confirmed-manifest.v1` manifest solely from public task requirements (such as task prompts or public `policy.md` rules, never private user scenarios or answer keys):

1. By default, call `match_paradigm_cards` and `render_paradigm_guidance_for_compiler` to inject anti-false-kill guardrails and mandatory invariants into check generation; pass `use_paradigm_priors=False` to `planning.propose_self_supervised` and `reward_batch.prepare_batch` to disable Grader Priors for unfamiliar domains or zero-prior Self-Reward ablations while preserving public-feedback sanitization and vacuous-check filtering.
2. Enable `feedback: true` only when every `evidence` source referenced by a check has `public: true`, keeping Train `public_feedback` free of private references.
3. Validate candidate checks with `reward_batch.prepare_batch` and `validation_cases.py` (positive, negative, equivalent-permutation, and initial empty-state cases) before calling `freeze_batch`.

### 2. Switch across three modes with the top-level `reward:` preset

Declare a top-level `reward:` block in a `target.kind: workspace` recipe. Before component validation, `corsi.orchestration.reward.expand_reward` expands the inner native Benchmark and binds `hybrid_coplay_diagnose` and `hybrid_coplay_gate`:

```yaml
name: personamem-v2-hybrid
target:
  kind: workspace
  source: ./seed_workspace
  include: [RUNTIME_TOOLS.md, policy.md]
  adapter:
    module: corsi.adapters.target.personamem
    name: PersonaMemTarget
    config:
      model: gemini-3.8-flash
      base_url_env: OPENAI_API_BASE
      api_key_env: OPENAI_API_KEY
      temperature: null
scope:
  editable: [policy.md]
  readonly: [RUNTIME_TOOLS.md]
orchestrator:
  use: multi_candidate
  config:
    candidate_count: 2
  operators:
    select:
      use: greedy_best
    rollout:
      use: full_or_random_sampler
      config:
        sample_size: 8
    optimize:
      use: direct_llm_patch
      config:
        objective: Evolve policy.md from public tool specs and training diagnostics.
    filter:
      use: novelty_and_minibatch_guard
      config:
        sample_size: 4
        min_gain: 0.0
loop:
  max_attempts: 3
  run_seed: 42
evaluation:
  benchmark:
    module: corsi.adapters.benchmark.personamem.benchmark
    name: PersonaMemBenchmark
    config:
      dataset_path: ./personamem-scale-100.json
reward:
  mode: hybrid
  manifest: ./pm2_confirmed_manifest.json
  model:
    name: gpt-6.3-astra
    base_url_env: OPENAI_API_BASE
    api_key_env: OPENAI_API_KEY
    temperature: null
  mechanism_check_ids:
  - pm2_process_state_and_persona_grounding_v2_5
  lessons_log_path: ./false_kill_lessons.jsonl
  max_official_regressions: null
  include_coverage_gap: true
  quality_weight: 0.5
  max_quality_regression: 0.05
```

Changing only `reward.mode` across `official`, `self`, and `hybrid` runs a controlled comparison with identical prompts, seeds, and budgets:

| Mode | `Target.run_official_eval` | Train `hybrid_coplay_diagnose` attribution | Validation `hybrid_coplay_gate` admission |
| --- | --- | --- | --- |
| `official` | `true` | Public trajectory excerpt + binary official `0/1` score | Official primary metric mean only |
| `self` | `false` (zero official grader calls) | Public trajectory excerpt + failed public check reasons and tool recovery hints | Require `judgment_ready == 1`, then compare `required_pass` and `quality_lower_bound` means |
| `hybrid` | `true` | Mask failed correctness checks when official score is `1` and record false kills in the run archive via `ctx.record("false-kill-lessons", ...)` (`lessons_log_path` is read-only preload without external write side effects during `diagnose`), while preserving failed `mechanism_check_ids` hints on both `official == 1` (preventing lucky guesses from silencing process flaws) and `official == 0`; flag `coverage_gap` with trajectory excerpts when `official == 0` and all public checks (hard and mechanism) pass (`include_coverage_gap: true`, default) | `admit_dataset` admission (`corsi/kernel/evaluation/admission.py`): all-graded guard → optional per-task official regression cap and process quality regression guard (`max_quality_regression`) → official mean priority by default (or `(1-w)*official + w*quality` joint voting via `quality_weight` to stabilize single-pass small-Validation noise) → tie-break by `effective_hybrid_progress`, `mechanism_purity`, and `observed_tokens` (only when both sides have `usage_complete is True`) |

### 3. Dataset lexicographic admission vs. official-priority tie-breaking scalar metric

`HybridBenchmark.grade` emits two complementary composite signals for different orchestrator contracts:

- **Dataset lexicographic admission (`admit_dataset` / `hybrid_coplay_gate`)**: Used by `GateOperator`-driven orchestrators (`default`, `multi_candidate`). Enforces strict dataset-level lexicographic precedence when `quality_weight == 0`: official mean always dominates; self-supervised `effective_hybrid_progress` (`1.0 if native_pass else hard_progress`) and `mechanism_purity` break ties only when primary scores tie and both sides satisfy `checks.judgment_ready == 1`; token-efficiency tie-breaking runs only when both parent and candidate explicitly report `usage_complete is True` (disabled when `False`, `None`, or omitted).
- **Official-priority tie-breaking scalar metric (`official_plus_progress`)**: Defined as `1.0 if native_pass else 0.05 * hard_progress`. Designed for population orchestrators (such as GEPA `PopulationOrchestrator`) that rank final snapshots by a single scalar `primary_metric`: whenever Validation split size satisfies `N < 20`, total progress bonus across failed tasks satisfies `N * 0.05 < 1.0`, guaranteeing that one extra official pass strictly outweighs any sum of failed-task progress scores (it is a bounded-`N` scalar tie-breaker, not a universal lexicographic order).

## Verify success

1. Run `corsi doctor --recipe <recipe.yaml> --components --format json` and `corsi prepare --recipe <recipe.yaml> --output <prep-dir>`, confirming `exit_code == 0` and identical initial `root_id` across all three modes.
2. Inspect `corsi report --output <run-dir> --format json` after evolution:
   - `self` produces zero official grading receipts while reporting `checks.judgment_ready == 1.0`;
   - `hybrid` records `stage: "stepping_stone_progress"` promotions when official Validation means tie and `effective_hybrid_progress` improves;
   - Freeze each arm's `selected_version` and evaluate all winning snapshots uniformly with the native official Benchmark on the sealed `test` split.

## Related references

- [Configure declarative judges and hybrid evaluation](judge.md)
- [Experiment configuration reference (`reward` preset)](../../reference/experiment-config.md)
- [Built-in operators](../../reference/operator-catalog.md)
- [Supported components](../../reference/supported-components.md)
