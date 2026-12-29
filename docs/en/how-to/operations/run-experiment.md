# Run and Monitor Standard Evolution Experiments

This guide shows how to initialize a clean workspace or fetch an official example, inspect the resolved plan, warm up bootstrapped images, run evolution, and read committed reports through the unified CLI.

## When to Use and Non-goals

- Use when running a standard baseline-and-evolution workflow initialized via `corsi init` or fetched via `corsi example fetch`.
- Not for standalone or frozen-candidate evaluation without search (use [Evaluate baselines and frozen candidates](evaluate-candidates.md)) or detailed checkpoint resume/comparison audits (use [View, resume, and compare runs](manage-runs.md)).

## Prerequisites

- Complete [Install Co-RSI](../setup/install.md) and prepare Target/Worker model credentials; Docker is required for containerized Agent runs.

## Steps

### 1. Initialize a workspace or fetch an example

```sh
# Offline SearchQA smoke + LiteAgent + GEPA scaffold (works without network example downloads)
corsi init --dir demo

# Or fetch a standalone example with SHA-256 verification
corsi example fetch workspace_quickstart --dest ./ws-demo
```

Create `.env` in the run directory (for example from `demo/.env.example`):

```dotenv
OPENAI_BASE_URL=https://www.example.com/v1
OPENAI_API_KEY=<model-api-key>
MODEL_NAME=<target-model>
WORKER_MODEL_NAME=<worker-model>
```

### 2. Inspect the resolved plan (optional LiteAgent container image)

```sh
corsi plan --config demo/recipe.yaml
# Optional, only needed when enabling containerized LiteAgent isolation:
docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .
```

Default runs use zero-image unified ACP without building any container image. Pass `--build-arg UV_DEFAULT_INDEX=...` and `--build-arg HTTPS_PROXY=...` when behind mirrors or proxies (`podman` / `nerdctl` work identically).

### 3. Launch evolution and inspect reports

```sh
corsi run --config demo/recipe.yaml --output ./runs/searchqa-gepa --audit-final
corsi report --output ./runs/searchqa-gepa
```

## Verification

Inspect `./runs/searchqa-gepa/README.md`, `changes.md`, and `reports/report.json`:

- Both commands exit `0` and `final_complete` is `true` in `reports/report.json`.
- The report presents baseline/selected `Test` scores, per-attempt admission decisions, and separate Target vs Worker token totals.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `corsi plan` rejects component/Scope pairing | Selected method requirements (such as `skillopt`) are missing | Follow the diagnostic emitted by `corsi plan --format json` to add assets or switch presets |
| Image build stalls or times out | Slow access to upstream container registry or PyPI | Pass `--build-arg UV_DEFAULT_INDEX=...` and `--build-arg HTTPS_PROXY=...` to `docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .` (or `podman` / `nerdctl`) |

## Related Reference

- [CLI reference](../../reference/cli.md) · [Experiment configuration](../../reference/experiment-config.md)
- [View, resume, and compare runs](manage-runs.md) · [Minimal Recipe and target models](../../explanation/recipe-and-targets.md)
