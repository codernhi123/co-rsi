# Run reports

Run reports are reconstructed deterministically from committed archive records and evaluations without invoking models or graders. Implementation lives in [src/corsi/reports/reading.py](../../../src/corsi/reports/reading.py) and [src/corsi/views/comparison.py](../../../src/corsi/views/comparison.py); comparability methodology is covered in [Evaluation, version comparison, and interpreting results](../explanation/evaluation-and-comparison.md).

## Generated files

| Path | Purpose |
| --- | --- |
| `README.md` | Human-readable overview covering scores, completed task counts, attempt decisions, selected version, final Test status, and usage |
| `changes.md` | File-level diff summaries relative to parent snapshots, plus source attempts and reference evaluations |
| `reports/report.json` | Machine-readable structured report used by `corsi report --format json` and `--compare` |

Use `corsi report --output RUN --refresh` to regenerate reading pages, or `corsi report --output DIR --index` to write summaries and an index for managed experiments.

## Key `reports/report.json` fields

| Field | Meaning |
| --- | --- |
| `selected_version` | Snapshot ID of the final selected version |
| `final_complete` | Whether the final Test audit is complete for a managed experiment (direct Recipes use `final_audit.complete`) |
| `attempts` | Ordered list of attempts with parent/candidate snapshots, stage states, terminal reasons, decisions, and provenance |
| `evolution_tree` | Public evolution tree projection reconstructed from the archive (lineage, depth, child/failure counts, formal scores, directions, selection reasons); excludes Test and private grading items |
| `search_decision` / `selected_search` | Algorithm decision status and reference evaluation links for candidate-search orchestrators |
| `usage_context` | Aggregated tokens, physical calls, and cost estimates by stage, role (`model_roles`), and actual model (unknown prices or usages remain explicitly unknown) |

## Comparing two runs

`corsi report --output CANDIDATE --compare BASELINE` checks comparability before declaring a difference:

- Both runs must have complete final Test audits.
- Initial snapshots, Test task members, and content identities match.
- Grading protocol (`grader_id`, `metrics`, failure scores) and runtime identity (`runtime_id`) match.
- Actual target models match (`check_actual_models`).

If any check fails, the command refuses to compare scores and reports the mismatch.

## Logs and execution artifacts

- Runtime logs live under `logs/` in managed experiments (or `logs/runtime.log` for direct Recipes).
- Private execution artifact manifests recorded by sandboxed runs can be read with `corsi.reports.reading.execution_artifact_manifests(archive, record_id)` and ranged bytes retrieved via `Archive.read_artifact_range(...)`.
