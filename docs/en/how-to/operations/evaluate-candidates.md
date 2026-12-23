# Evaluate Baselines and Frozen Candidates

Use `corsi evaluate` to score an initial candidate directly without search, or pass `--from-run` to re-evaluate the selected frozen artifact from a completed run on another configuration or split.

## When to Use and Non-goals

- Use for single-pass baseline scoring or re-evaluating a previously selected artifact against a target configuration.
- For selective `--resources` migration rules and historical transfer provenance, see [Transfer frozen candidates for cross-task evaluation](transfer-candidates.md).

## Prerequisites

- Prepare the target configuration and required runtime environment (Docker, model credentials, and dataset caches where applicable).

## Steps

### 1. Evaluate an initial baseline (for example, AIME)

```sh
corsi example fetch aime --dest ./aime-demo
corsi evaluate --config aime-demo/recipe.yaml --output ./runs/aime-baseline
corsi report --output ./runs/aime-baseline
```

### 2. Re-evaluate a frozen selected candidate (`--from-run`)

Inject the winning artifact from a finished run (such as `./runs/searchqa-gepa`) into a target config and score it without mutating the source archive:

```sh
corsi evaluate --config target-recipe.yaml --from-run ./runs/searchqa-gepa --output ./runs/searchqa-transfer
corsi report --output ./runs/searchqa-transfer
```

`evaluate --from-run` reads the immutable selected snapshot from the source run and records an independent target archive for fair comparison.

## Verification

```sh
corsi report --output ./runs/searchqa-transfer --compare ./runs/aime-baseline
```

Confirm exit status `0`, `final_complete: true` in reports, and matching protocol checks across compared runs.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `--from-run` rejects the source directory | Source run has no selected candidate snapshot committed | Run `corsi report --output SOURCE` to verify `selected_version` and completeness |

## Related Reference

- [Transfer frozen candidates for cross-task evaluation](transfer-candidates.md) · [View, resume, and compare runs](manage-runs.md)
- [Evaluation, version comparison, regrade boundaries, and dual-track metering](../../explanation/evaluation-and-comparison.md)
