# Evaluate and evolve your first agent

> Goal: run a baseline evaluation on the built-in SearchQA config, run one evolution pass, and compare both Test reports under matched conditions.
> Estimated time: 20 minutes (including initial checks and container setup).
> Deliverable: baseline and evolution run directories plus a comparable report.

Start with the standalone [browser interface](../how-to/setup/run-in-browser.md). This page also provides the complete CLI path for scripting and report inspection.

## Start in the browser

After source installation, run from the checkout:

```sh
uv run corsi-lab --no-agent
```

Open <http://127.0.0.1:8080>, save model settings, and select SearchQA, Harness, and LiteAgent. Prepare the runtime image via the [web guide](../how-to/setup/run-in-browser.md#prepare-the-runtime). Run a zero-attempt baseline and a one-attempt evolution with separate names and identical split sizes, then compare both records. Manual forms do not require the assistant; configure local Codex CLI and omit `--no-agent` to enable assistant features.

## CLI commands and reports

Run the following commands from the checkout (use WSL2 on Windows). Replace `uv run corsi` with `corsi` for wheel installs. Commands supporting `--format json` write JSON to `stdout` and progress diagnostics to `stderr`.

### 1. Preview the execution plan

```sh
uv sync --locked
uv run corsi agent plan --config builtin:searchqa/searchqa.yaml --format json
```

Expected output: exit code `0` with the expanded JSON plan (roles, images, and budgets) on stdout, without downloading data or calling models.

### 2. Configure model credentials and run baseline

Create `.env` with `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `MODEL_NAME`, and `WORKER_MODEL_NAME` (reachable from inside containers), then run:

```sh
uv run corsi doctor --config builtin:searchqa/searchqa.yaml
uv run corsi evaluate --config builtin:searchqa/searchqa.yaml --output runs/searchqa-baseline
```

Expected output: exit code `0` and generated `runs/searchqa-baseline/README.md` plus `reports/report.json`.

### 3. Run evolution with final Test audit

```sh
uv run corsi run --config builtin:searchqa/searchqa.yaml --output runs/searchqa-evolution --audit-final
```

Expected output: exit code `0`, `final_complete: true` in `reports/report.json`, and an updated `attempts` table plus `changes.md`.

### 4. Compare baseline and evolution

```sh
uv run corsi report --output runs/searchqa-evolution --compare runs/searchqa-baseline
```

Expected output: exit code `0` showing matched-condition checks, final Hard scores, completed task counts, and usage. A rejected candidate leaves `selected_version` pointing at the initial Harness. Total evolution usage includes search; compare the standalone final Test usage for per-task inference cost.

## Use your own question-answering data

Replace `evaluation.benchmark` in your YAML to evaluate or evolve against local `musique`, `hotpotqa`, `nq`, `triviaqa`, or `searchqa` JSONL files. See [Use custom QA datasets (JSONL)](../how-to/setup/prepare-dataset.md) for schemas, examples, and manifest checks.

## Next steps

- [Your first Co-RSI extension: a custom Filter operator](02-first-extension.md)
- [Branch from checkpoints and override configs](../how-to/operations/branch-from-checkpoint.md)
- [Manage existing runs](../how-to/operations/manage-runs.md)
- [Evaluation and comparison](../explanation/evaluation-and-comparison.md)
