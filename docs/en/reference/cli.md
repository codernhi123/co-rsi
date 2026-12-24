# Command line

All user-facing commands run through `corsi` (or `uv run corsi` from a source checkout). Use `corsi COMMAND --help` for authoritative options and examples.

## Top-level commands

| Command | Purpose | Primary options |
| --- | --- | --- |
| `corsi init` | Generate a minimal editable workspace (`recipe.yaml`, `.env.example`, `README.md`) | `[directory]`, `--dir`, `--backend`, `--preset`, `--force`, `--format` |
| `corsi plan` | Resolve Agent or Workspace Recipe defaults and validate combinations without side effects | `--config`, `--format` |
| `corsi prepare` | Prepare inputs, validate data/config, and save the resolved Recipe without running evolution or evaluation | `--output`, `--config` / `--recipe`, `--resume`, `--dataset-cache`, `--offline`, `--from-run`, `--resources` |
| `corsi run` | Start or resume an evolution run | `--output`, `--config` / `--recipe` / `--resume`, `--dataset-cache`, `--offline`, `--audit-final` |
| `corsi evaluate` | Evaluate a baseline, frozen transfer candidate, or recorded snapshot | `--output`, `--config` / `--recipe` / `--resume`, `--from-run`, `--resources`, `--snapshot`, `--split {train,val,test}`, `--evaluation-id` |
| `corsi report` | Read, refresh, index, or compare committed results | `--output`, `--refresh` / `--index` / `--compare BASELINE` |
| `corsi doctor` | Inspect configuration and optionally probe supervision, components, Docker, or models | `--config` / `--recipe` / `--experiment`, `--active`, `--components`, `--deep`, `--probe-model`, `--strict`, `--offline`, `--image`, `--model-ref`, `--run-dir`, `--dataset-cache` |
| `corsi example` | Browse official examples, inspect metadata, and fetch verified archives | Actions: `list`, `show`, `fetch` |
| `corsi harness` | Inspect registered Harness capabilities and prepare optional managed environments | Actions: `list`, `setup` |
| `corsi image` | Locally build, list, or prune cached Co-RSI runtime Docker images | Actions: `list`, `build`, `prune` |
| `corsi agent` | Check local backends, expand experiment plans, or set up managed environments | Actions: `check`, `plan`, `setup` |
| `corsi hotfix` | Inspect or queue a configuration patch for the next evolution round | `--output`, `--patch`, `--reason`, `--expected-revision` |
| `corsi checkpoint` | List history or preview/create an independent branched run | Actions: `list`, `preview`, `create` |
| `corsi meta-agent` | Monitor an experiment externally and submit bounded hotfix proposals | Actions: `monitor`, `tick`, `status`; options `--output`, `--workspace`, `--config` |
| `corsi mcp` | Run the CO-RSI MCP stdio server for built-in or external ACP agents | Action: `serve`; options `--workspace-root`, `--smoke-max-attempts` |
| `corsi liteagent-acp` | Run the built-in lightweight `LiteAgent` as an ACP stdio server | `--model`, `--base-url`, `--api-key`, `--system-prompt`, `--max-turns`, `--ask-permission-for-writes` |
| `corsi chat` | Start an interactive ACP assistant session backed by `LiteAgent` or an external CLI | `--recipe`, `--cwd`, `--acp-command`, `--once`, `--no-mcp` |

## Subcommand details

### `corsi init` / `corsi plan` / `corsi example` / `corsi harness` / `corsi image`

- `corsi init [DIR] [--dir DIR] [--backend BACKEND] [--preset PRESET] [--force] [--format {text,json}]`: generate a minimal editable workspace (`recipe.yaml`, `.env.example`, `README.md`).
- `corsi plan --config PATH [--format {text,json}]`: resolve Agent or Workspace Recipe defaults and validate `scope_limit` compatibility without side effects or model calls.
- `corsi example {list,show,fetch}`: list official examples in the catalog, inspect metadata, or download verified (`SHA-256`) example archives.
- `corsi harness {list,setup}`: list registered Harness backends, maturity tiers (`GA` / `Experimental`), and managed setup entry points.
- `corsi image {list,build,prune}`: manage locally self-bootstrapped Co-RSI Docker runtime images.

### `corsi agent`

- `corsi agent check [--backend NAME] [--environment DIR] [--format {text,json}]`: check local backend resources and environment (`ready: true` means local checks passed; no model calls). Supported backends: `alfworld`, `appworld`, `liteagent`, `codex`, `dsh`, `claude`, `dsh-source`, `pi`, `pi-source`, `jiuwenswarm`, `jiuwenswarm-source`, `codex-source` (default: `liteagent`).
- `corsi agent plan --config PATH [--format {text,json}]`: expand configuration and print source digests without downloading data or calling models. `--config` accepts a local YAML path.
- `corsi agent setup --directory DIR [--backend NAME] [--source-cache DIR] [--offline] [--format {text,json}]`: prepare or verify a managed backend environment (`dsh-source`, `pi-source`, `jiuwenswarm`, `jiuwenswarm-source`, `codex-source`, `claude-source`).

### `corsi checkpoint`

- `corsi checkpoint list --source RUN [--format {text,json}]`: list recorded candidate nodes and committed round checkpoints.
- `corsi checkpoint preview --source RUN --source-run-id RUN_ID (--node-id ID | --checkpoint-id ID) [--snapshot-id ID] [--override FILE] [--output DIR] [--format {text,json}]`: preview start round, inherited evaluations, snapshots to re-evaluate, and logical size estimate without creating directories.
- `corsi checkpoint create --source RUN --source-run-id RUN_ID (--node-id ID | --checkpoint-id ID) --output DIR [--snapshot-id ID] [--override FILE] [--format {text,json}]`: verify source manifests/digests and create an independent branched run.

See [Checkpoints and branching](../how-to/operations/branch-from-checkpoint.md).

### `corsi hotfix`

`corsi hotfix --output RUN --patch PATCH.yaml [--reason TEXT] [--expected-revision N] [--format {text,json}]` queues a patch for the next round; omit `--patch` to inspect queued revisions and round bindings. See [Round-boundary hotfix guide](../how-to/operations/hotfix-config.md).

### `corsi meta-agent`

`corsi meta-agent {monitor,tick,status} --output RUN --workspace DIR --config META.yaml [--format {text,json}]`: `tick` performs one inspection, `monitor` loops continuously, and `status` reports current state. See [Meta Agent guide](../how-to/operations/monitor-with-meta-agent.md).

## Output format and exit codes

- Commands accepting `--format {text,json}` emit JSON to `stdout` and diagnostics to `stderr`.
- Exit status `0` means the requested CLI operation succeeded. For `corsi report`, a readable run can still be incomplete or failed; inspect the report's terminal status fields.
- See [Run experiments and evaluate baselines](../how-to/operations/run-experiment.md), [Evaluate candidates](../how-to/operations/evaluate-candidates.md), and [Manage existing runs](../how-to/operations/manage-runs.md) for full lifecycle workflows · [Support matrix](support-matrix.md).
