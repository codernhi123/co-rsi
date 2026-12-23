# Modify Run Config Between Rounds (Hotfix)

Use `corsi hotfix` to queue component configuration revisions while an experiment is running. The active round keeps its frozen config, and the next round applies the new revision. Existing candidates, scores, lineage, artifacts, cumulative usage, and round numbers are preserved.

## When to Use and Prerequisites

- **Use when**: You need to adjust Optimize instructions, timeouts, retry counts, `loop.scheduling`, budget limits, or a role's Worker credential env var without restarting from scratch.
- **Not applicable**: Datasets, Scope, Target, evolved Harness code, grading conditions, pricing tables, and terminal runs cannot be hotfixed. Use [branch from checkpoint](branch-from-checkpoint.md) instead. For automated stall monitoring, see [Monitor experiments with Meta Agent](monitor-with-meta-agent.md).

## Steps

### 1. Write a Recipe-Shaped Patch

Patches use **resolved Recipe fields**, not entry-level `target.runtime` or `scope` fields:

```yaml
orchestrator:
  operators:
    optimize:
      config:
        policy:
          objective: Prioritize fixing verified errors from Train feedback
loop:
  max_attempts: 20
  stage_timeout: 900
  total_timeout: 86400
  budget:
    token_limit: 2000000
```

`config` merges recursively into effective parameters; specifying `use` or `module`/`name` replaces the full operator binding. You cannot add/remove roles or change the orchestrator algorithm.

Allowed `loop` fields: `max_attempts`, `stage_timeout`, `stage_overrides`, `max_retries`, `total_timeout`, `scheduling`, `budget.token_limit`, and `budget.cost_limit`.

To swap one role's Worker credential env var without affecting other roles (plaintext API keys are rejected; the env var must exist in the running process):

```yaml
workers:
  optimize:
    client:
      config:
        api_key_env: OPTIMIZE_API_KEY_V2
```

### 2. Submit and Inspect Revisions

```sh
corsi hotfix --output runs/my-experiment --patch patch.yaml --reason "Adjust objective and budget"
corsi hotfix --output runs/my-experiment
```

`--output` accepts either an Experiment root or a direct Recipe run directory. Pass `--expected-revision N` to reject concurrent updates if the revision has changed.

## State, Recovery, and Verification

- Only the modified component rotates its `component_state_dir` and `component_revision`; unmodified roles retain existing sessions and state.
- If a round is interrupted mid-flight, resume in place; that round finishes with its original binding and queued patches apply on the next round.
- Python readers can inspect state using `corsi.application.hotfix.inspect(RUN)`, `preview(RUN, PATCH, expected_revision=N)`, and `configuration(RUN, revisions=...)`.
- Run `corsi hotfix --output runs/my-experiment` to verify queued revisions and the revision number pinned to each round.

## Related Reference

- [Monitor experiments with Meta Agent](monitor-with-meta-agent.md)
- [Branch from checkpoints](branch-from-checkpoint.md)
- [Experiment, checkpoint, and hotfix API](../../reference/api/experiment-checkpoint-hotfix.md)
