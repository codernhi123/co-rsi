# Branch from checkpoints and override configs

This guide explains how to create an independent run from a committed history point without altering the source directory, optionally overriding allowed Recipe fields.

## Applicable scenarios and non-goals

- Applicable: branching from a candidate node or committed round-end checkpoint to test alternative parameters such as `candidate_count`.
- Not applicable: resuming an interrupted run in place still uses `corsi run --resume --output ./run-a` (see [Manage existing runs](manage-runs.md)).

## Prerequisites

- The source run directory has a committed archive (`archive.jsonl`), and round checkpoints must carry a `checkpoint_committed` event.
- The target `--output` directory must not already exist and must not be nested inside `--source`.

## Steps

### 1. List candidates and round checkpoints

```sh
corsi checkpoint list --source ./run-a
```

Two starting points are listed:

- **Round checkpoints (`checkpoint_id`, e.g., `round:3`)**: carry committed algorithm state and snapshot dependencies; the new run continues from the **next round (round 4)**.
- **Candidate nodes (`node_id` + `snapshot_id`)**: start a new run from a single candidate snapshot at **round 1**.

Always pass the `source_run_id` returned by `list` so concurrent updates cannot shift your target.

### 2. Preview the branch plan

```sh
corsi checkpoint preview \
  --source ./run-a \
  --source-run-id RUN_ID \
  --checkpoint-id round:3
```

To branch from a candidate node, replace `--checkpoint-id round:3` with `--node-id NODE_ID --snapshot-id SNAPSHOT_ID`. Preview creates no directories and reports start round, inherited evaluations, snapshots to re-evaluate, rebuilt sessions, and logical bytes.

### 3. Create the branch and resume

```sh
corsi checkpoint create \
  --source ./run-a \
  --source-run-id RUN_ID \
  --checkpoint-id round:3 \
  --output ./run-b

corsi run --resume --output ./run-b
```

Pass the same `--override overrides.yaml` to both `preview` and `create` to adjust allowed Recipe fields. `max_attempts` still counts against absolute round order.

## Compatibility and re-evaluation rules

- **Cross-method reads**: only `default` and `multi_candidate` can read each other's round manifests; all other methods require matching algorithm ID and state version.
- **Manifest versions**: new commits write `schema_version` 2 (`checkpoints/round-N.state.json`), while schema 1 manifests remain readable.
- **Changed conditions**: ACE requires the same mode; OPRO requires the same Scope; SkillOpt requires the same orchestrator config; ACE, AHE, OPRO, RRSI, SkillOpt, DGM, HyperAgents, Meta-Harness, Evo-Harness, Arbor, and `tree_exploration` reject round-end branching when evaluation conditions change.
- **Sessions and weights**: branching recreates Worker session directories with a new `scope_id`; model weights stay in `BlobStore` and are reused via `model/checkpoint_ref.json`.

## Verify success

```sh
corsi report --output ./run-b --format json
```

Success indicators:

- Exit code `0` for both `create` and `report`, with `./run-a` unchanged.
- The report records the branch origin, start round, and selected checkpoint/node ID.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `IncompatibleCheckpoint` error | Algorithm ID, state version, or evaluation conditions differ | Branch from a single candidate node (`--node-id`) starting at round 1 |
| Output directory rejected | `--output` already exists or lies inside `--source` | Choose a new, separate output path |
| `source_run_id` mismatch | Source directory changed since `list` | Rerun `checkpoint list` and pass the reported `source_run_id` |

## Related references

- [Experiment, checkpoint, and hotfix Python API](../../reference/api/experiment-checkpoint-hotfix.md)
- [CLI reference](../../reference/cli.md)
