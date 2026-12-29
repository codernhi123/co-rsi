# Co-RSI

[中文](README.zh.md) | [English](README.md)

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%E2%80%933.13-3776AB.svg)](pyproject.toml)
[![openJiuwen](https://img.shields.io/badge/openJiuwen-JiuwenAgentOS-0F7B5C.svg)](https://www.openjiuwen.com/)

**Co-RSI (Collaborative Recursive Self-Improvement)** is an open-source openJiuwen self-evolution framework for AI Agents, engineering workspaces, and models. With `pip install corsi` and an OpenAI-compatible model endpoint, you can initialize, preview, evolve agents or workspaces over unified zero-image ACP, and inspect reproducible reports without cloning the repository (Docker with optional `corsi-liteagent:latest` is only needed when container isolation is enabled).

[Architecture](#co-rsi-engine-architecture) · [Core features](#core-features) · [Installation](#installation) · [Quick start](#quick-start) · [Documentation](docs/README.md) · [Changelog](CHANGELOG.md)

---

## Co-RSI engine architecture

Artifacts, agent harnesses, and models can evolve independently or collaboratively within a unified lineage, `Train / Validation / Test` split isolation, and strict `ScopeGuard` writeback checks. Co-RSI `v0.1.0` converges on an **`Application + Kernel + Substrate`** 12-package layout (`corsi/`).

![Co-RSI collaborative self-improvement architecture](docs/en/images/architecture/architecture-overview.svg)

- **Minimal recipes with provenance.** Write ~15-line `recipe.yaml` files; `corsi plan` expands `User > Preset/Profile > Component Defaults`, validates compatibility before execution, and attributes every field's origin.
- **Zero-image unified ACP & optional container isolation.** All six harnesses (`LiteAgent`, `JiuwenSwarm`, `Codex`, `Claude`, `DSH`, `Pi`) communicate over a unified ACP transport managed by `RuntimeProvider`, requiring no per-harness fat images or legacy Broker; an optional slim `corsi-liteagent:latest` image is available for containerized LiteAgent isolation.
- **Agent + Workspace dual lines.** Evolve agent prompts, skills, and harnesses (`LiteAgent`, `JiuwenSwarm`), or evolve standalone repositories (`WorkspaceTarget` + `LocalCommandBenchmark`).

[Explore the architecture](docs/en/explanation/architecture.md)

---

## Core features

- **Zero-clone packaging & CLI.** `corsi doctor`, `corsi init`, `corsi plan`, `corsi evaluate`, `corsi run`, `corsi report`, `corsi example fetch`, and `corsi harness` (optional OCI sandbox image: `containers/liteagent.Dockerfile`).
- **Six GA algorithms + extensible registry.** Built-in `GEPA`, `ACE`, `AHE`, `OPRO`, `RRSI`, and `SkillOpt` via `orchestrator.preset`, plus 16 Experimental algorithms.
- **Checkpoints & resume.** Persist `schema_version`, `corsi_version`, and frozen identities after every stage for idempotent `corsi run --resume`.
- **Standalone RSI Lab.** Start `corsi-lab` in any working directory (including an empty directory) to inspect templates, runs, comparisons, and interactive ACP sessions in the browser.

---

## Installation

Prepare Python `3.11–3.13` (Docker + Buildx is optional and only needed when running containerized isolation such as `corsi-liteagent:latest`). On Windows, use WSL2 (Ubuntu) with Docker Desktop in Linux containers mode on the native WSL2 filesystem (`~/`); pure native Windows is unsupported.

```sh
# Standard installation (no source checkout required)
pip install corsi
corsi doctor

# Contributor / source installation
git clone --branch develop https://github.com/openJiuwen-ai/co-rsi.git co-rsi
cd co-rsi
uv sync --locked
```

See [Install Co-RSI](docs/en/how-to/setup/install.md) for mirror (`UV_DEFAULT_INDEX`/`UV_INDEX_URL`/`PIP_INDEX_URL`) and proxy (`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`) setup when building the optional `liteagent` image from source.

---

## Quick start

### Agent Evolution (`SearchQA`)

```sh
corsi doctor
corsi init --dir demo
# Copy demo/.env.example -> demo/.env and configure model credentials
corsi plan --config demo/recipe.yaml
corsi run --config demo/recipe.yaml --output ./runs/searchqa-demo
corsi report --output ./runs/searchqa-demo
```

### Pure-Python Workspace Evolution (`workspace_quickstart`)

```sh
corsi example fetch workspace_quickstart --dest ./ws-demo
corsi plan --config ws-demo/recipe.yaml
corsi run --config ws-demo/recipe.yaml --output ./runs/ws-demo
corsi report --output ./runs/ws-demo
```

### Standalone Web UI (`RSI Lab`)

Start from any workspace directory (including an empty directory) — the default Co-RSI Agent does not require Codex:

```sh
corsi-lab
```

Open **<http://127.0.0.1:8080>** for Co-RSI Agent (`#/agent`, backed by the unified `/api/experiment-assistant` API with SSE streaming and single-process `AcpPlannerDriver`, using built-in LiteAgent or an external ACP command) or switch directly to the manual workbench (`#/lab`). Open **Model settings** (`#/settings`) to save a Chat Completions endpoint, model name, and key (shared across planner, Target, and Worker, or assigned separately). The built-in LiteAgent runs natively without requiring openJiuwen. See [Run in the Browser](docs/en/how-to/setup/run-in-browser.md), [Service & Assistant Configuration](corsi/lab/README.md), and [Optional WorkSwarm Integration](plugins/rsi-lab/README.md).

---

## Read results after the run

Open `runs/<name>/experiment/README.md` (or open the run in RSI Lab) to check final `Test` score, selected candidate, attempt admission decisions, and `changes.md` diffs.

![Selected version and Test results](docs/en/images/workswarm/workswarm-result.png)

## Documentation index

- **Tutorials**: [First Evolution](docs/en/tutorial/01-first-evolution.md) · [First Extension](docs/en/tutorial/02-first-extension.md) · [Workspace Quickstart](docs/en/tutorial/03-workspace-quickstart.md)
- **How-to Guides**: [Install Co-RSI](docs/en/how-to/setup/install.md) · [Run Experiments](docs/en/how-to/operations/run-experiment.md) · [Evaluate Candidates](docs/en/how-to/operations/evaluate-candidates.md) · [Run in Browser](docs/en/how-to/setup/run-in-browser.md) · [Develop Co-RSI](docs/en/how-to/develop-corsi.md)
- **Explanation**: [Architecture](docs/en/explanation/architecture.md) · [Recipes & Targets](docs/en/explanation/recipe-and-targets.md) · [Execution & Recovery](docs/en/explanation/execution-and-recovery.md) · [Evaluation & Comparison](docs/en/explanation/evaluation-and-comparison.md)
- **Reference**: [Support Matrix](docs/en/reference/support-matrix.md) · [CLI](docs/en/reference/cli.md) · [Experiment Config](docs/en/reference/experiment-config.md) · [Orchestrators & Algorithms](docs/en/reference/orchestrator-catalog.md) · [Supported Components](docs/en/reference/supported-components.md) · [API Reference](docs/en/reference/README.md)
- **Official Examples (`corsi example fetch`)**: [SearchQA](examples/searchqa/README.md) · [AIME](examples/aime/README.md) · [Hello World](examples/hello_world/README.md) · [Workspace Quickstart](examples/workspace_quickstart/README.md) · [All Docs](docs/README.md)

## Related links

- [openJiuwen website](https://www.openjiuwen.com/en/)
- [WorkSwarm website and downloads](https://www.openjiuwen.com/en/workswarm)
- openJiuwen repositories: [GitCode](https://gitcode.com/openJiuwen) · [GitHub](https://github.com/openJiuwen-ai)
- Co-RSI source repository: [GitCode](https://gitcode.com/openJiuwen/co-rsi) · [GitHub](https://github.com/openJiuwen-ai/co-rsi)

## License

Co-RSI code is licensed under the [Apache License 2.0](LICENSE). See the [third-party notices](Third_Party_Open_Source_Software_Notice.txt) for bundled materials and their terms.

This product serves solely as a workflow orchestration tool and does not embed any AI model capabilities. When users integrate AI models for specific business scenarios, they shall bear full responsibility for compliance obligations under the EU AI Act and other relevant regulatory frameworks.
