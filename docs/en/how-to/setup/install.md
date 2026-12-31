# Install Co-RSI

After installation, you can run `corsi`, verify local LiteAgent resources, and expand the built-in SearchQA configuration.

## Choose an installation method

| Goal | Method |
| --- | --- |
| Run sandbox examples for the first time, edit code, or reproduce research | [Install from source](#install-from-source) |
| Use the CLI from a released wheel in an isolated Python environment | [Install with pip](#install-with-pip) |

## System requirements

Linux, macOS, and Windows WSL2 (Ubuntu; pure native Windows is unsupported) require Python 3.11–3.13. On Windows, run all commands inside a WSL2 terminal and keep checkouts on the native WSL2 Linux filesystem (such as `~/`, avoiding `/mnt/<drive>`). The default SearchQA example runs locally with a model endpoint.

To run the four local games without a system Node.js 24 installation, install the optional `corsi[games]` extra (`nodejs-wheel-binaries`, about 60 MB on Linux and macOS); it stays inside the Python environment and leaves the system PATH unchanged. To upgrade an existing installation, run `python -m pip install --upgrade corsi` in that environment or update your checkout and run `uv sync --locked`.

For container mode on Windows, start Docker Desktop with the WSL2 backend enabled. Verify Linux container mode inside the WSL2 terminal:

```sh
docker info --format '{{.OSType}}'
```

Output `linux` confirms Linux container mode. If it prints `windows`, right-click the Docker icon in the system tray, choose **Switch to Linux containers**, and re-run the check.

## Install from source

Prepare Git and uv, then clone the upstream `develop` branch. If you already have a checkout containing `pyproject.toml` and `uv.lock`, start at `uv sync --locked`.

```sh
git clone --branch develop https://gitcode.com/openJiuwen/co-rsi.git co-rsi
cd co-rsi
uv sync --locked
uv run corsi --help
```

Run subsequent source commands from the repository root. See the [supported components list](../../reference/supported-components.md) for Harness, tool, and environment requirements of other examples.

## Install with pip

For external users who do not need the source tree, install directly into a dedicated Python environment via `pip install corsi`:

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install corsi
corsi --version
corsi doctor
```

Notes:

- `corsi doctor` follows a **check-only, never build** contract: it inspects Python, Docker/Buildx, CPU architecture (Linux `x86_64` or Apple Silicon `arm64`), local image cache, and `.env` credential hints.
- Default runs execute over zero-image unified ACP without building container images. An optional slim `liteagent` OCI image (`docker build -f containers/liteagent.Dockerfile -t corsi-liteagent:latest .`, or `podman`/`nerdctl`) is provided for containerized isolation; legacy per-harness fat images (`framework`, `corsi-codex`, `corsi-claude`, `corsi-dsh`, `corsi-pi`, `corsi-jiuwenswarm`, `corsi-corsi`) are retired. In restricted networks or behind domestic mirrors, pass `--build-arg UV_DEFAULT_INDEX=...`, `--build-arg UV_INDEX_URL=...`, and `--build-arg HTTPS_PROXY=...`.
- Initialize an editable workspace with `corsi init --dir demo`, or fetch an official example on demand with `corsi example fetch <name> --dest DIR` via Git sparse checkout (pass `--source` for mirrors or offline copies).

## Configure models and check the environment

Initialize a workspace with `corsi init --dir demo` and create `.env` from `demo/.env.example` (or fetch the SearchQA example with `corsi example fetch searchqa --dest ./demo`). Set `OPENAI_BASE_URL`, `OPENAI_API_KEY`, and `MODEL_NAME` for Target answering, plus `WORKER_MODEL_NAME` for evolution. Containerized runtimes must be able to reach that endpoint. Start Docker and check SearchQA readiness:

```sh
uv run corsi doctor --config demo/recipe.yaml
```

## Verify the installation

Pip users run the commands below in the activated environment; source users prefix them with `uv run `.

| Command | Expected output | What it verifies |
| --- | --- | --- |
| `corsi --help` | Lists `doctor`, `init`, `plan`, `prepare`, `run`, `evaluate`, `report`, `example`, `harness`, and other subcommands | The CLI starts cleanly |
| `corsi harness list` | Built-in Harness capabilities and maturity tiers (`LiteAgent`, `JiuwenSwarm` as `GA`) | Registry and backend declarations load |
| `corsi agent check --backend liteagent --format json` | `ready: true` and `model_calls: 0` | Local LiteAgent resources load without calling a model |
| `corsi plan --config demo/recipe.yaml --format json` | Expanded recipe plan, field-level provenance, and `Scope` boundaries | Installation resolves recipes and validates operator compatibility |

To start in the browser, follow the [browser guide](run-in-browser.md). For the CLI walkthrough, continue to [your first evolution](../../tutorial/01-first-evolution.md). First runs download datasets if no local cache is present.

## Where to start next

| Goal | Starting point |
| --- | --- |
| Run your first experiment in the browser | Run `uv run corsi-lab` from the repo root, open <http://127.0.0.1:8080>, and follow the [browser guide](run-in-browser.md). |
| Run your first experiment from the CLI | Follow [01-first-evolution](../../tutorial/01-first-evolution.md) to configure SearchQA, launch runs, and read reports. |
| Connect RSI Lab inside WorkSwarm | Follow the [WorkSwarm plugin guide](../../../../plugins/rsi-lab/README.md) to configure destination paths and instances. |

For cost estimation in reports, see the [model pricing specification](../../reference/model-pricing.md).

## Install official Codex runtime

Install the official Codex Python SDK and matching prebuilt runtime with `pip install "corsi[codex]"` or `uv sync --extra codex`. Verify with `corsi agent check --backend codex --format json`. No Rust toolchain is needed. See [Hello World runtime checks](../../../../examples/hello_world/README.md) for Broker, image, and model settings.

## Install DeepSeek Harness RC

Install the official PyPI `0.2.2rc2` SDK and prebuilt runtime with `pip install "corsi[dsh]"` or `uv sync --extra dsh`. Workers and fixed-kernel Targets share the Broker's DSH Task image. Source Target dependencies are only prepared explicitly; see [DSH kernel source experiments](#dsh-kernel-source-experiments).

## Install Pi Coding Agent

When running Pi examples from the host CLI, the runtime image fetches the pinned npm package from the official manifest; neither Pi nor Node is required on the host. To build modified Pi kernel candidates, prepare an external source environment via `corsi agent setup --backend pi-source`; see [Pi kernel source experiments](#pi-kernel-source-experiments).

## Install Claude Code

The Claude Code Task image installs the official Agent SDK `0.2.189` and bundled CLI `2.1.332` via `corsi[claude]`. Verify inside the Task image with `corsi agent check --backend claude`. Workers and fixed-kernel Targets share that image. See [Hello World runtime checks](../../../../examples/hello_world/README.md).

## Kernel source experiments

Use the steps below to build and evaluate modified Harness kernels. Run build commands from the Co-RSI repository root and connect to an external Broker configured with the matching artifact directory.

### Codex kernel source experiments

Select `codex-source` explicitly. Setup checks host `cargo`, `rustc` (`1.99.1`), `clang`, `cmake`, and `os_light` sandbox availability (`bwrap` on Linux or `/usr/bin/sandbox-exec` on macOS), checks out the locked upstream source outside the repo, verifies V8 dependencies, and builds the baseline. Offline candidate builds run inside the `os_light` sandbox with network disabled.

```bash
corsi agent setup --backend codex-source --directory /absolute/external/codex-source
```

Start from [examples/hello_world/recipe.yaml](../../../../examples/hello_world/recipe.yaml) (see [Hello World runtime checks](../../../../examples/hello_world/README.md)), set `target.backend` to `codex-source`, and point `target.runtime.source_environment` to the prepared directory. Build the Task image on the same Linux architecture and add it to the Broker allowlist. Set `CORSI_CODEX_SOURCE_ARTIFACTS` to that directory's `artifacts` subfolder at the same absolute path on both the Broker process and Docker daemon.

The current source scope is `codex-rs/core/src/session/world_state.rs`. Identical source and build identity reuse a published artifact. Candidate builds run offline in isolated directories while baseline, task configs, and real credentials stay trusted. Missing artifacts or digest mismatches fail evaluation.

`baseline-build.json` and `artifacts/*.metrics.json` record timing, build parallelism, and free host disk deltas. Each source environment compiles serially and halts if available workspace disk drops below 30 GiB. For online setup behind a proxy, set `CORSI_CODEX_BUILD_PROXY` to an unauthenticated HTTP(S) proxy reachable by the builder container.

### DSH kernel source experiments

Ensure host `node` (v24), `pnpm` (v11), and `os_light` sandbox (`bwrap` on Linux or `/usr/bin/sandbox-exec` on macOS) are installed, then prepare a private directory outside the checkout:

```sh
corsi agent setup --backend dsh-source --directory /absolute/private/dsh-source --format json
```

Copy [examples/hello_world/recipe.yaml](../../../../examples/hello_world/recipe.yaml) (see [Hello World runtime checks](../../../../examples/hello_world/README.md)), set `target.backend` to `dsh-source`, and set `target.runtime.source_environment: /absolute/private/dsh-source`. Build time counts against the task timeout. Point `CORSI_DSH_SOURCE_ARTIFACTS` to the environment's `artifacts` folder at the same physical path on the Broker and Docker daemon. The candidate Scope covers `packages/core/agent/src/dispatch.ts`.

### Pi kernel source experiments

Ensure host `node` (v24), `npm` (v11), and `os_light` sandbox (`bwrap` on Linux or `/usr/bin/sandbox-exec` on macOS) are installed, then prepare a private directory outside the checkout:

```sh
corsi agent setup --backend pi-source --directory /absolute/private/pi-source --format json
```

Copy [examples/hello_world/recipe.yaml](../../../../examples/hello_world/recipe.yaml) (see [Hello World runtime checks](../../../../examples/hello_world/README.md)), set `target.backend` to `pi-source`, and set `target.runtime.source_environment` to the prepared path. The Scope covers `packages/agent/src/agent-loop.ts`. Point `CORSI_PI_SOURCE_ARTIFACTS` to the environment's `artifacts` folder at the same physical path on the Broker and Docker daemon. Build time counts against the task timeout, and small external Node modules continue loading from the matching locked dependencies inside the image.

Public Claude Code releases include SDK and CLI; closed-source `claude-source` fails during setup.

### JiuwenSwarm source and Worker

For offline or cached JiuwenSwarm source preparation, run `corsi agent setup --backend jiuwenswarm-source --source-cache <DIR>` directly on the host (each cached repository must contain its pinned commit), and point `CORSI_JIUWENSWARM_SOURCE_ARTIFACTS` to the built artifacts directory when needed.

Fixed-kernel Targets reuse existing JiuwenSwarm environments and native resources. JiuwenSwarm Workers execute over unified ACP (`execution: acp`, or `execution: process` with a managed `environment`). Legacy `execution: broker` and the retired `corsi-jiuwenswarm:latest` fat image are no longer used. Override budget settings under top-level `worker`:

```yaml
worker:
  backend: jiuwenswarm
  execution: acp
  max_turns: 7
  max_calls: 10
  timeout: 220
```

Standalone process Workers use `execution: process` with a managed `environment`. Legacy Recipe references normalize to `corsi.adapters.worker.client:AgentClient` on load.

Prepare the locked source Target explicitly on Linux x86-64 with Python 3.12:

```sh
corsi agent setup --backend jiuwenswarm-source --directory /absolute/private/jiuwenswarm-source
corsi agent check --backend jiuwenswarm-source --environment /absolute/private/jiuwenswarm-source
```

Start from [examples/hello_world/recipe.yaml](../../../../examples/hello_world/recipe.yaml) (see [Hello World runtime checks](../../../../examples/hello_world/README.md)), set `target.backend` to `jiuwenswarm-source`, remove `target.environment`, set `target.system_prompt` to an empty string, and fill `target.runtime.source_environment`. Point `CORSI_JIUWENSWARM_SOURCE_ARTIFACTS` to its `artifacts` folder read-only at the same absolute path on both the Broker and Docker daemon.

The default source Target uses the full project layout. Use `target.runtime.source_layout` to choose restricted layouts such as `process-cli` or `harness-subtrees`, then narrow editable paths with `scope.modules`. Subtree recipes freeze files outside the layout plus required Process CLI files while permitting adding, modifying, and deleting Python files inside the declared scope. Artifact preparation counts against the task timeout, identical content and environment reuse artifacts, and missing or corrupt registered artifacts fail evaluation. [SearchQA recipe](../../../../examples/searchqa/README.md) · [SWE-bench source recipes](../../../../examples/swebench/README.md)

POSIX artifact locking and recovery, real Workers, and source A/B/A have been verified on Docker Linux amd64 / Python 3.12 using a local HTTP model stub. Tests live in `tests/unit_tests/harness/jiuwenswarm/test_source_target.py` and `tests/system_tests/harness/jiuwenswarm/test_jiuwenswarm_unified_harness.py`. When a fixed JiuwenSwarm environment is already prepared, append `--source-cache /opt/corsi-backends/jiuwenswarm --offline` to `agent setup` to reuse verified sources without reinstalling dependencies.

## Offline and air-gapped environments

When external downloads are blocked, combine local dataset caches, backend source caches, and `--offline`:

```sh
corsi doctor --config my-experiment.yaml --offline --dataset-cache /path/to/dataset-cache
corsi prepare --config my-experiment.yaml --output ./runs/offline-run --offline --dataset-cache /path/to/dataset-cache
corsi run --resume --output ./runs/offline-run --offline --dataset-cache /path/to/dataset-cache
corsi agent setup --backend jiuwenswarm-source --directory /path/to/env --source-cache /path/to/source-cache --offline
```

`--offline` restricts dataset loading (and `agent setup` sources/dependencies) to local caches only; it does not disable configured model calls or `doctor --probe-model`. For Dockerized runs, pre-load required images with `docker load -i <image.tar>` so no registry pull occurs.
