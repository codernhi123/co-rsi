# Configure Search Strategies (RRSI and Parallel Tree Exploration)

This guide explains how to choose and configure `default`, `rrsi` (quality-cost tradeoff), and `tree_exploration` (multi-parent six-step parallel tree search) orchestrators in Co-RSI.

## When to Use and Prerequisites

| Strategy | Best For | Topology |
| --- | --- | --- |
| `default` | First baselines and single-chain iteration | One parent, one candidate per round |
| `rrsi` | Repeatable quality metrics with a positive uniform execution cost (e.g., Target tokens) | Fixed parent per round, serial multi-candidate evaluation balancing cost inside a noise band |
| `tree_exploration` | Multi-parent parallel exploration with complementary directions | Batch parent selection → joint diagnosis → parallel implementation → unified formal commit |

- **Prerequisites**: Complete [source installation](../setup/install.md#install-from-source) and prepare a runnable Target, Benchmark, Worker, model credentials, and a `Scope`-compliant initial snapshot.
- **Not applicable**: Start with [First evolution](../../tutorial/01-first-evolution.md) for basic onboarding. For all 17 built-in algorithm orchestrators, see [Orchestrator catalog](../../reference/orchestrator-catalog.md).

## Steps

### 1. Configure RRSI Quality-Cost Search

Plan and launch the bundled SearchQA RRSI recipe (with `OPENAI_BASE_URL`, `OPENAI_API_KEY`, and `MODEL_NAME` set in `.env`):

```sh
uv run corsi agent plan --config examples/searchqa_harness/variants/liteagent-rrsi.yaml
uv run corsi run --config examples/searchqa_harness/variants/liteagent-rrsi.yaml --output ./runs/searchqa-rrsi --audit-final
```

Each round fixes one parent, diagnoses on Train, proposes multiple candidates, evaluates Validation quality and cost, and picks the best normalized qualified candidate (earliest index breaks ties). Inside the measurement noise band, lower cost can promote a slightly lower-scoring candidate as the next parent, so `selected_version` may score slightly below `best_version`.

The quality floor equals `S_star - delta` (auto-calibrated by repeating baseline evaluations unless explicitly configured). Acceptance rules:

```text
ΔS = S_candidate - S_incumbent
ΔC = (C_candidate - C_incumbent) / C_incumbent
Quality floor: S_candidate >= S_star - delta

ΔS > delta: ΔC <= beta0 + beta1 * ΔS
Otherwise:  w_s * ΔS - w_c * ΔC + w_n * novelty > 0
```

Copy the recipe before tuning `orchestrator.config`, then validate with `corsi agent plan`:

| Field | Default / Constraint | Effect |
| --- | --- | --- |
| `candidates_per_round`, `loop.max_attempts` | Default 2; example cap 4 (positive multiple) | Candidates per round and total planned attempts |
| `min_edits`, `max_edits` | Default 1, 4 (`min <= max`) | Edit-budget decay bounds per candidate |
| `noise_band`, `noise_note` | Default `null`, empty; explicit values require a note | Override automatic baseline fluctuation calibration |
| `calibration_repeats`, `calibration_z` | Default 3, 2 (at least 2 repeats) | Calibration evaluation count and std multiplier |
| `score_min`, `score_max` | Default 0, 1 (finite, `max > min`) | Normalization bounds along primary metric direction |
| `cost_metric` | Default `tokens` (unit required, `minimize`) | Target cost metric used for comparisons |
| `beta0`, `beta1` | Default 0.10, 40 | Allowed cost-growth intercept and slope above noise band |
| `w_s`, `w_c`, `w_n` | Default 100, 15, 0 | Quality, cost-reduction, and novelty weights inside noise band |
| `components`, `structural_components` | Default `prompt: [prompts/**]`; empty structural | Editable units intersected with Scope and novelty eligibility |
| `stall_window`, `prune_window` | Default 3, 4 rounds | Stall detection and prune-recommendation windows |
| `exploration_slots` | Default 1 (`0..candidates_per_round`) | Reserved exploration slots when stalled |
| `feedback_scope` | Required `val_aggregates` | Exposes only Validation aggregates, component gains, and edit logs |

### 2. Configure `tree_exploration` Parallel Search

`tree_exploration` runs **Select → Rollout → Diagnose → Optimize → Filter → Gate**:

1. **Select**: `batch_function_selector` picks parents in bulk (or use `agent_tree_selector`), forbidding avoidable duplicates when enough parents exist.
2. **Rollout**: Collects public Train feedback for each parent; missing feedback does not downgrade to a partial batch.
3. **Diagnose**: `artifact_joint_agent_diagnoser` reads `joint-context/manifest.json` and Scope-filtered `joint-context/parents/<slot>/` trees in one call and writes strict `joint-diagnosis-v1` JSON to `.diagnosis/REPORT.md`. One full revision is allowed on validation failure before stopping the round.
4. **Optimize**: Four independent Agents implement directions concurrently by default, gated by trusted verification receipts.
5. **Filter**: Validates files, structure, and task constraints.
6. **Gate**: After all branches finish and pass screening, runs unified formal evaluation and commits the round atomically via `evolution-round:<round>:commit`.

```json
{
  "format": "joint-diagnosis-v1",
  "comparison": "Compare mechanisms, bottlenecks, score trends, and history across all parents",
  "directions": [
    {
      "branch_slot": 0,
      "parent_snapshot_id": "actual parent snapshot ID",
      "direction": "Concrete mechanism and optimization direction",
      "rationale": "Why this parent fits and how it complements sibling branches",
      "verification_plan": "Compile, full public correctness, and targeted checks"
    }
  ]
}
```

Example YAML configuration:

```yaml
orchestrator:
  use: tree_exploration
  config:
    parents_per_round: 4
    optimization_workers: 4
    evaluation_workers: 1
  operators:
    select:
      use: batch_function_selector
      config:
        count: 4
        function:
          module: library.common.operators.select.quality_exploration
          name: select_parents
        parameters:
          quality_weight: 0.4
          gain_weight: 0.2
          exploration_weight: 0.25
          stagnation_weight: 0.15
          recent_window: 5
          min_relative_gain: 0.0
    # Bind rollout, diagnose, optimize, filter, and gate to your task operators.
loop:
  max_attempts: 2
  scheduling:
    quotas:
      search:
        frontier: 4
      compute:
        slots: 4
```

Custom batch selectors implement `function(versions, history, *, count, ctx, **parameters) -> ParentSelection`, reading only public managed evidence with no external side effects. The built-in `select_parents` scores `(wq*Q + wg*G + we*E - ws*S) / (wq+wg+we+ws)` using min-max normalized quality `Q`, recent positive relative gain `G`, exploration bonus `1/sqrt(1+n+k)`, and stagnation penalty `s/(1+s)`.

### 3. CANNBench Least-Busy Device Assignment

New parallel CANN runs pass `--optimization-flow tree_exploration` (defaults: `--exploration-workers 4 --evaluation-workers 4`) and optionally constrain the allowed pool in grading YAML:

```yaml
device_selection:
  policy: least_busy
  devices: [0, 1, 2, 3, 4, 5, 6, 7]
  query_timeout: 10
```

Device assignments are frozen in the archive so resumes never reassign cards; probe failures or empty healthy pools fail hard.

### 4. Resume an Interrupted Run

```sh
uv run corsi run --resume --output ./runs/searchqa-rrsi --audit-final
```

Both orchestrators use stable logical call keys to reuse committed stages and evaluations. See [Run identity, scheduling, leases, and recovery](../../explanation/execution-and-recovery.md).

## Verification

- **RRSI**: Run `uv run corsi report --output ./runs/searchqa-rrsi --format json` and check `selected_version` plus `search.{incumbent_id, incumbent_measurement, best_version, best_score, algorithm, completed_rounds, trajectory, calibration}`.
- **Tree exploration**: `PreparedRun.evolution_tree()`, `OrchestrationRuntime.evolution_tree()`, history query `{"kind":"tree"}`, and `read_report(...)["evolution_tree"]` return the same archive-rebuilt `CandidateTree` projection (`committed_only=False` shows in-flight nodes); `parent-priorities` and `parent-selection` record full rankings and slot assignments.

## Related Reference

- [Orchestrator catalog](../../reference/orchestrator-catalog.md)
- [Evaluation, version comparison, regrade boundaries, and dual-track metering](../../explanation/evaluation-and-comparison.md)
- [Configure scheduling and budget](scheduling-and-budget.md)
- [Develop Co-RSI](../develop-corsi.md)
- [RRSI paper v3](https://arxiv.org/abs/2609.24972v3) and [upstream implementation](https://github.com/google-research/rrsi)
