# View, resume, and compare existing runs

To adjust operators, Workers, or resource limits during an active run, use [round-boundary hotfix configuration](hotfix-config.md).

## Read a baseline report

Open `runs/searchqa-baseline/README.md`. Confirm the report is labeled as a baseline and uses the initial LiteAgent Harness. Next, inspect Hard score and completed task count under Final Score: completed count shows how many tasks produced a gradable answer, while Hard is the strict match metric. Finally, check the actual answering model and Token total under Usage. This report serves as the baseline reference for evolution.

You can also read the report from the terminal: `uv run corsi report --output ./runs/searchqa-baseline`.

After a direct Recipe run or checkpoint branch finishes, run `uv run corsi report --refresh --output BRANCH_DIR` to generate or refresh the reading page. The landing page links to per-task final Test results and candidate diffs relative to the parent. Refresh reads committed archives only and preserves the same directory for resume.

In a frozen Test or final Test audit, when all remaining tasks are graded and settled single-task execution failures exist, the report scores them under the Benchmark's full-set failure rule and shows both graded and failed counts. Legacy experiments can also refresh their reading pages with `corsi report --refresh --output EXPERIMENT_DIR`.

## Compare final versions

When an Experiment records `final_complete: true`, the final Test is complete and cumulative usage includes that evaluation. Once both runs have complete Test results, run the comparison command to verify initial snapshot, Test tasks, scoring protocol, and actual answering model. When those match, compare Hard score, completed count, usage, and which version `selected_version` points to. [Evaluation and comparison](../../explanation/evaluation-and-comparison.md)

```sh
uv run corsi report --output ./runs/searchqa/evolution --compare ./runs/searchqa-baseline
```

A checkpoint branch can also be passed as `--output`; the comparison records the branch source and checkpoint. For SWE-bench, comparison also checks the actual Task images recorded in scored traces and reports both image identities when they differ.

An actual offline report reads along the lines of: "Attempt 1 modified `prompts/system.md`, lifting Validation from 0% to 100% and winning selection. Baseline and selected versions scored 0% and 100% on the same Test task, with 6 and 72 known Tokens respectively." That archive uses a local model stub and one Test task purely to illustrate how to read the report.

If the initial version remains selected, state explicitly that evolution adopted no candidate and final Test evaluated the initial Harness. Evolution total usage includes the search phase; to compare single-pass answering cost, read the separate final Test usage row.

## Evaluate frozen candidate transfer

For the current `--from-run` / `--resources` frozen transfer workflow and historical transfer recipe provenance, see [Transfer frozen candidates for cross-task evaluation](transfer-candidates.md).

## Resume or start a new run

When evolution is interrupted, keep the original output directory. Resume reuses committed stages and evaluations; remaining unfinished calls may still incur model cost. Re-open the same report to inspect newly saved attempts and final Test. [Execution and recovery](../../explanation/execution-and-recovery.md)

With an automatic Broker, resume reuses the archived Docker setup, role images, and model policy. Choose a separate output directory whenever you change model endpoints, credentials, or images.

When the last controller disconnects, CO-RSI stops the automatic local Broker only after confirming task cleanup. It retains the container and state volume for reuse and resume. Other active controllers or unconfirmed cleanup keep the service running. External Brokers remain under operator control.

```sh
uv run corsi run --output ./runs/searchqa/evolution --resume --audit-final
```

When adjusting method, dataset size, or budget, save the derived config to a new file and give the new run its own output directory so the baseline and earlier evolution remain intact.

```sh
uv run corsi run --config ./runs/searchqa-next.yaml --output ./runs/searchqa/next --audit-final
```

If preparation was interrupted, run `corsi prepare --help` for resume flags. To run additional evaluations against recorded snapshots, run `corsi evaluate --help`.

## Adjust run settings on demand

- **Cap turns per task**: Set `target.runtime.max_turns` in your SearchQA LiteAgent config (for example, `10`). One model response and the tool calls it triggers share a single turn, and sub-agent model turns count against the same cap. Transport retries reuse the logical turn while actual HTTP requests are metered separately by the gateway. Successful retries are graded on the final answer, and missing usage is flagged in reports.
- **Adjust model request limits**: Actual request counts include retries. The local automatic Broker checks Experiment `broker.max_calls` first, then host `CORSI_BROKER_MAX_CALLS`. When neither is set, Target defaults to 11 requests per task; raise it via `target.runtime.max_calls` (for example, `12`). Container Workers request allowance via `worker.max_calls` or effective role turns. When a local cap is set, over-limit Target or Worker requests fail before Broker startup with both requested and allowed counts. With an external Broker, the CLI validates against the gateway allowance advertised by the service.
- **Select an AHE editor**: Built-in AHE Experiments select `AHELiteAgentMutator`. Tune editing budgets with `worker.edit_max_turns` and `worker.edit_timeout` (default 30 turns and 1200 seconds per edit). Diagnosis uses Worker `max_turns` and `timeout`; task answering uses Target per-task budgets. For command-based editing, choose `AHEAgenticMutator` and configure `agent` and `timeout` under `orchestrator.operators.optimize.config`. [AHE template](../../../../library/algorithms/ahe/recipe.yaml)
- **Reuse an existing environment**: Set `CORSI_BROKER_URL` and `CORSI_BROKER_SECRET_FILE` to connect to a running Broker. The CLI queries advertised request limits before dispatch and requires upgrading older Brokers that omit them. List pre-loaded custom task images in `CORSI_TRUSTED_TASK_IMAGES` (comma-separated). When resuming a run created with the local automatic Broker, unset both external Broker variables so the CLI verifies the original Engine and Broker.
- **Use local caches**: `--offline` restricts dataset loading and images to local caches; configured model endpoints must still be reachable.
