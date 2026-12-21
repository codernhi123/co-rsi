# Transfer Frozen Candidates for Cross-Task Evaluation

This guide explains how to extract evolved resources from a source run using `--from-run` and `--resources` to evaluate them frozen on a new task or environment, and how to run on-demand evaluations on historical snapshots recorded inside an existing run.

## When to Use and Prerequisites

- **Use when**: Measuring generalization of evolved prompts, skills, or selected resource categories on a new dataset, model, or runtime without further edits, or running targeted `val`/`test` checks on a recorded snapshot.
- **Not applicable**: To continue *evolving* from history with modified settings, use [Branch from checkpoints](branch-from-checkpoint.md).
- **Prerequisites**: A source run directory `<source-dir>` containing a committed selected snapshot, plus a target config set to evaluation-only mode (`loop.max_attempts: 0` and `orchestrator.use: evaluation`).

## Steps

### 1. Prepare an Evaluation-Only Target Config

In `eval-transfer.yaml`, configure the target `evaluation.benchmark` (or runtime) and disable evolution attempts:

```yaml
loop:
  max_attempts: 0
orchestrator:
  use: evaluation
```

`--from-run` requires `--config` and cannot be combined with `--resume` or `--snapshot`.

### 2. Prepare Frozen Transfer Inputs (Optional Dry Setup)

Extract selected resources and freeze the target directory without calling models or graders:

```sh
corsi prepare \
  --config eval-transfer.yaml \
  --output ./runs/transfer-eval \
  --from-run ./runs/source-evolution \
  --resources prompts,skills
```

`--resources` accepts comma-separated lists or repeated flags (e.g., `--resources prompts --resources skills`). Passing `--resources` without `--from-run` fails immediately.

### 3. Execute Frozen Transfer Evaluation

Run evaluation into a clean output directory:

```sh
corsi evaluate \
  --config eval-transfer.yaml \
  --output ./runs/transfer-eval \
  --from-run ./runs/source-evolution \
  --resources prompts,skills
```

### 4. Evaluate a Specific Historical Snapshot

To evaluate a snapshot already recorded inside `<run-dir>`, omit `--config` and `--resume` and pass `--snapshot`, `--split`, and a unique `--evaluation-id`:

```sh
corsi evaluate \
  --output ./runs/source-evolution \
  --snapshot <SNAPSHOT_ID> \
  --split val \
  --evaluation-id check-val-1
```

`baseline`, `test-audit`, `sealed-audit`, and IDs starting with `attempt-` are reserved. Reusing an `--evaluation-id` resumes or reuses that exact record; use a new ID for an independent repeat. `--split test` is restricted to finished evolutions and eligible final snapshots. Manual evaluations share the original run budget and deadline.

## Verification

1. Run `corsi report --output ./runs/transfer-eval --format json` and confirm transfer provenance, task set, and completeness.
2. When a baseline run `./runs/transfer-baseline` exists under **matched target conditions**, compare them directly:

```sh
corsi report --output ./runs/transfer-eval --compare ./runs/transfer-baseline
```

Comparison enforces completeness, matching tasks/initial snapshot, matching protocol/runtime, and identical actual model; any mismatch refuses to report improvement.

### Historical transfer recipes and data

Historical recipes cover SearchQA → MRQA NQ, SearchQA → MRQA TriviaQA, and HotpotQA → MuSiQue. Fixed bundles provide 75, 75, and 30 Test tasks respectively, while sampled recipes draw from the published FlashRSI pools using each recipe's split settings. Resume legacy runs with the original Co-RSI release and frozen inputs that created them. [Historical recipes and routes](https://gitcode.com/Agent_RSI/CO-RSI/tree/9084a0fa153125acc68f0e8dcc5f3f30c872bed1/experiments/transfer) · [Published pool versions, checksums, and split records](https://gitcode.com/Agent_RSI/CO-RSI/blob/9084a0fa153125acc68f0e8dcc5f3f30c872bed1/src/corsi/adapters/benchmarks/context_qa/assets/sources.json) · [Comparison conditions and budgets](../../../../examples/searchqa_harness/README.md#对比条件与预算说明)

## Related Reference

- [CLI reference](../../reference/cli.md)
- [View, resume, and compare runs](manage-runs.md)
- [Branch from checkpoints](branch-from-checkpoint.md)
- [Evaluation, version comparison, regrade boundaries, and dual-track metering](../../explanation/evaluation-and-comparison.md)
