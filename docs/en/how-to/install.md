# Install

Use Linux, macOS, or Windows WSL2 (keep checkouts on the native WSL2 Linux filesystem such as `~/`; pure native Windows is unsupported) with Git, uv and Python 3.11–3.13. Docker is required to execute experiments. In the source checkout run `uv sync --locked`, then `uv run corsi --help`. For a released wheel install it with `python -m pip install PATH_TO_WHEEL` and use the matching runtime image. Set OPENAI_BASE_URL, OPENAI_API_KEY and MODEL_NAME in .env. Evolution also uses WORKER_MODEL_NAME. Run `corsi doctor --experiment builtin:searchqa/searchqa.yaml` to check readiness.

## Install from source

```sh
git clone --branch develop https://github.com/openJiuwen-ai/co-rsi.git co-rsi
cd co-rsi
uv sync --locked
uv run corsi --help
```

## Start the web interface

From the repository root, start the standalone page without the optional assistant:

```sh
uv run corsi-lab --no-agent
```

Open <http://127.0.0.1:8080>. See the [browser guide](run-in-browser.md) for model settings, runtime images and existing records. After installing a wheel, use `corsi-lab --root /absolute/path/to/co-rsi --no-agent` with a platform checkout.

## Check SearchQA

Start Docker and prepare the model settings in the command directory. Preview the role bindings and inspect failed readiness checks before starting the baseline.

```sh
uv run corsi agent plan --config builtin:searchqa/searchqa.yaml
uv run corsi doctor --experiment builtin:searchqa/searchqa.yaml
```

Continue with [the browser experiment guide](run-in-browser.md), or use the [CLI commands](../tutorial/01-first-evolution.md#cli-commands-and-reports) for scripting.

## Run a JiuwenSwarm source experiment

Prepare the locked source and its dependencies on Linux x86-64 with Python 3.12. Use a private directory outside the checkout.

```sh
uv run corsi agent setup --backend jiuwenswarm-source --directory /absolute/private/jiuwenswarm-source
uv run corsi agent check --backend jiuwenswarm-source --environment /absolute/private/jiuwenswarm-source
```

Use `jiuwenswarm-source` as the Target backend and set `agent.target.source_environment` to the prepared directory. Choose the source layout with `agent.target.source_layout` and narrow the editable paths with `evolution.modules`. The `harness-subtrees` layout permits changes to Python files within the declared scope. For an external Broker, make the source environment's artifact directory available read-only to the Broker and Docker daemon at the same absolute path.

When building a JiuwenSwarm Task image locally, set `CORSI_JIUWENSWARM_SOURCE_CACHE` to a local Git cache accepted by `corsi agent setup --source-cache`. Each cached repository must contain its pinned commit. The build reads the cache through a read-only context and installs the locked dependencies. [HotpotQA source recipe](../../../examples/searchqa_harness/README.md#hotpotqa-源码子树演进) · [SWE-bench source recipes](../../../examples/swebench/README.md)
