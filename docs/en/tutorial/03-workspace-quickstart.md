# Workspace Evolution Quickstart (Pure Python)

> Goal: fetch the pure-Python standalone example `workspace_quickstart`, inspect its Scope plan, and complete an end-to-end local workspace evolution run.
> Estimated time: 10 minutes (zero container dependencies).
> Deliverable: a fetched `./ws-demo` workspace and evolution report under `./runs/ws-demo`.

Beyond Agent harnesses, Co-RSI natively evolves standalone engineering repositories using `WorkspaceTarget` and `LocalCommandBenchmark`. **`workspace_quickstart`** (`GA + Fetch + Core`) is a minimal pure-Python workspace example with zero extra domain dependencies.

## Prerequisites

- Complete [Install Co-RSI](../how-to/setup/install.md) and confirm `corsi --help` runs cleanly.
- Prepare OpenAI-compatible Chat Completions credentials for Target/Worker execution.

## 1. Inspect and fetch the standalone example

```sh
corsi example show workspace_quickstart
corsi example fetch workspace_quickstart --dest ./ws-demo
```

`corsi example fetch` resolves the version-matched Git ref (`develop` for `.dev` versions, `v<version>` tag for releases) and fetches `workspace_quickstart` via Git sparse checkout (refusing to overwrite a non-empty destination unless `--force` is passed). Use `--ref` for an explicit branch/tag/commit or `--source` for a mirror alias (such as `github`), Git URL, or local directory.

The fetched workspace contains:

```text
ws-demo/
├── README.md
├── recipe.yaml         # Binds workspace target/benchmark with seed/solution.py editable
├── task/objective.md   # Optimization objective description
├── seed/solution.py    # Initial Python implementation to evolve
└── src/benchmark.py    # Deterministic train/val/test evaluation script
```

## 2. Inspect the plan and write boundary

```sh
corsi plan --config ws-demo/recipe.yaml
```

Expected output: exit code `0`, confirming the optimization target is `workspace`, only `seed/solution.py` is editable (`task/objective.md` is read-only and `src/benchmark.py` is protected), and evaluation runs deterministically via `local_command`.

## 3. Run evolution and inspect results

Configure `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `MODEL_NAME`, and `WORKER_MODEL_NAME` in `ws-demo/.env`, then run:

```sh
corsi run --config ws-demo/recipe.yaml --output ./runs/ws-demo
corsi report --output ./runs/ws-demo
```

After completion, inspect `./runs/ws-demo/README.md` and `changes.md` to confirm held-out `Test` score improvements over `seed/solution.py`.

## Next steps

- [Minimal Recipe and target models](../explanation/recipe-and-targets.md)
- [Evaluate baselines and frozen candidates](../how-to/operations/evaluate-candidates.md)
- [Support Matrix and FAQ](../reference/support-matrix.md)
