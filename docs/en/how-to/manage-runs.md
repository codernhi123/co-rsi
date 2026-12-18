# Manage existing runs

Read a baseline or evolution archive with `corsi report --output RUN_DIR`. Inspect the selected version and final Test completion in its README.

Use `corsi report --refresh --output BRANCH_DIR` to regenerate the reading page for a direct Recipe run or a checkpoint branch. The page links to the final Test results for each task and the candidate changes relative to its parent. Refresh reads the committed archive without running evaluations.

When a frozen Test or final Test audit has settled task execution failures and all remaining tasks have been graded, the report displays the score using the full planned denominator and the Benchmark's failure scoring rule. It shows the graded and failed counts alongside the score. Use `corsi report --refresh --output EXPERIMENT_DIR` to update reports for existing experiments.

Resume evolution with `corsi run --output RUN_DIR --resume --audit-final`. Use the original directory so committed steps can be reused. Give a changed recipe or model a new directory.

Compare two completed runs with `corsi report --output EVOLUTION_DIR --compare BASELINE_DIR`. Check the initial snapshot, Test tasks, scoring protocol and answering model before interpreting score and usage differences.

When `--output` points to a checkpoint branch, the comparison shows its source run and checkpoint. For SWE-bench, it reads the Task images from the scored execution traces and reports both image identities when they differ.

## Evaluate frozen Harness transfer

Take the selected resources from a completed evolution run and evaluate them on the same target Test tasks as the initial Harness. Create separate baseline and transfer Experiment files with the same initial Harness, answering model, execution budget, ordered Test membership, and scoring protocol. The target Benchmark may supply Test alone.

Set `mode: baseline` for the baseline and `mode: transfer` for transfer. Set `loop.max_attempts: 0` and `training: null` in both. In the transfer file, point `transfer_from` to the completed source run archive and list all changed components under `transfer_resources`. Relative paths are resolved from the config file.

```sh
corsi evaluate --config target-baseline.yaml --output runs/baseline
corsi evaluate --config target-transfer.yaml --output runs/transfer
corsi report --output runs/transfer --compare runs/baseline
```

Check that both reports show `final_complete: true`. The transfer output records the source run, selected snapshot, and transferred files in `input/transfer-provenance.json`. [Historical recipes and data sources](../../zh/how-to/manage-runs.md#历史迁移配方和数据)
