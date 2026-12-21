# Co-RSI

[中文](README.zh.md) | [English](README.md)

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%E2%80%933.13-3776AB.svg)](pyproject.toml)
[![openJiuwen](https://img.shields.io/badge/openJiuwen-JiuwenAgentOS-0F7B5C.svg)](https://www.openjiuwen.com/)

**Co-RSI (Collaborative Recursive Self-Improvement)** is an open-source openJiuwen engine for JiuwenAgentOS and other AI systems. It coordinates improvements to artifacts, agent harnesses, and models to improve task accuracy, reduce latency and cost, and reuse experience. A common runtime, evaluation protocol, and budget allow different improvement algorithms to be compared on equal terms.

[Engine architecture](#co-rsi-engine-architecture) · [Core features](#core-features) · [Installation](#installation) · [Quick start](#quick-start) · [WorkSwarm](#workswarm)

---

## Co-RSI engine architecture

Artifacts, harnesses, and models can evolve independently or together. A task might refine kernel code or a paper, or tune prompts, skills, and workflows. Cross-layer evolution alternates which object changes while retaining a common version history and evaluation baseline.

Four layers implement this design. A programmable Orchestrator coordinates Auto-Evolve for artifacts, Auto-Harness for execution frameworks, and Continual Learning for models. The evolution engine binds stage strategies, the shared substrate supplies runtime services, and adapter contracts connect external systems.

![Co-RSI collaborative self-improvement architecture](docs/en/images/architecture/architecture-overview.svg)

- **Programmable orchestration.** Within a layer, an algorithm can omit stages, repeat edits, explore branches or evolution trees, rotate modules, and screen candidates. Across layers, the orchestrator changes which object is editable. The design covers fixed schedules, metric-triggered switches, and dynamic routing.
- **Managed substrate.** Operators define policy, the kernel schedules work, and the substrate provides snapshots, lineage, trajectory management, permission checks on actual changes, container isolation, a model credential gateway, checkpoint recovery, and usage accounting.
- **Adapters and recipes.** Target, Benchmark, and Worker connect execution frameworks, evaluators, and editing backends. Trainer is a proposed extension for model training. A recipe binds adapters, editing scope, and six interchangeable operator types for a reproducible experiment.

[Explore the engine architecture](docs/en/explanation/architecture.md)

---

## Core features

- **Independent and collaborative evolution.** Improve artifacts or harness resources individually, or alternate improvements across layers within a shared lineage.
- **Extensible algorithms.** Compare GEPA, ACE, AHE, OPRO, RRSI, and custom orchestrators or operators on the same tasks, splits, and budgets.
- **Isolated validation and separate costs.** Credential-free sandboxes, Scope checks, separate training, validation, and test data, and admission policies reduce leakage and regression risk. Meter Target inference separately from Worker development costs.
- **Recovery and between-round updates.** Reuse completed stage results and continue an interrupted run with `--resume`. Use `corsi hotfix` to adjust operators, workers, and resource limits for the next round.
- **WorkSwarm RSI Lab.** Configure recipes and editing boundaries, track container progress, adopt background runs, and compare baseline and evolution results after checking the initial snapshot, evaluation set, scoring protocol, and model.

---

## Installation

Source installation is recommended. Use the standalone RSI Lab web interface to configure experiments and inspect their progress and reports. The CLI and optional WorkSwarm plugin share the same run capabilities.

Prepare Git, uv and Python 3.11–3.13. On Windows, run inside WSL2 (Ubuntu) with Docker Desktop and keep the repository on the native WSL2 Linux filesystem (such as `~/`); pure native Windows is unsupported. Opening the interface and browsing local records requires the Python environment; running experiments also requires Docker, model access and the selected case resources.

```sh
git clone --branch develop https://github.com/openJiuwen-ai/co-rsi.git co-rsi
cd co-rsi
uv sync --locked
```

See the [installation guide](docs/en/how-to/setup/install.md) for environment checks and configuration previews.

---

## Quick start

Use the standalone web interface by default; WorkSwarm is optional. Run these commands from the repository root.

### Start the web interface

**1. Start the service.** The default Co-RSI Agent does not require Codex:

```sh
uv run corsi-lab
```

Open **<http://127.0.0.1:8080>** in your browser. The page connects to the checkout where you started the service. Keep the terminal running; press `Ctrl+C` to stop the Web service. Use `--no-agent` for the manual workbench only.

**2. Prepare models and the runtime image.** Open [Model settings](http://127.0.0.1:8080/#/settings) and save the endpoint, model name and key for a Chat Completions service with tool support. The planner, Target and Worker can share the default connection or use separate ones. Before running SearchQA, start Docker and build the framework image from the repository root:

```sh
docker buildx build --platform linux/amd64 --target framework -f containers/agents/Dockerfile -t corsi-corsi:latest --load .
```

**3. Select and launch an experiment.** Select **searchqa → Harness → LiteAgent**, task template `examples/searchqa_harness/searchqa.yaml`, and keep the task template method. Choose a unique experiment name and check split sizes, budget and maximum attempts: `0` evaluates the initial version; a positive count runs evolution. Confirm real model calls and select **Generate and run**.

**4. Open the record.** Under **Experiment records**, inspect stages, scores, usage and final Test completion. Records appear first; summaries load in the background.

The [web interface guide](docs/en/how-to/setup/run-in-browser.md) covers baseline comparison, existing records and recovery. See [service and assistant configuration](apps/rsi_lab/README.md) for ports and persistent Agent setup.

### Natural-language planning

The built-in LiteAgent runs on openJiuwen and uses the Lab model by default. Planning may incur model charges before you approve an experiment. A new conversation can override the planning model or select an installed JiuwenSwarm or Codex backend. Only the Codex backend and Agent-assisted dataset adapter generation require the Codex CLI.

Open <http://127.0.0.1:8080> for Co-RSI Agent. Describe an experiment, review or revise the plan, then explicitly confirm the run. The homepage shows progress from Lab records. Open RSI Lab for that run's details, or go directly to the [workbench](http://127.0.0.1:8080/#/lab) for manual setup. Case shortcuts require matching workspace templates.

The default ports are `8080` for Web and `8081` for the independent Agent service. Selecting a planner does not change the recipe's Worker or Target.

### CLI

For scripts, batch runs or direct Recipe execution, use the [CLI tutorial](docs/en/tutorial/01-first-evolution.md#cli-commands-and-reports).

<a id="workswarm"></a>

### Optional WorkSwarm plugin

Existing WorkSwarm users can follow the [plugin installation guide](plugins/rsi-lab/README.md#安装和连接). The plugin shares the web interface and business APIs. Only one service should manage a workspace at a time; stop the previous service before switching interfaces.

---

## Read results after the run

In the web interface, open the run under Experiment records. For CLI, open `README.md` in the run directory. Read the final Test score, selected version and attempt decision, then follow `changes.md` to inspect the edits.

This illustrative record shows how the fields fit together:

| Report field | Example | Meaning |
| --- | --- | --- |
| Attempt 1 | Edited `prompts/system.md`; candidate accepted | The change passed the admission decision |
| Selected version | Candidate from attempt 1 | Final Test evaluates this version |
| Final Test | 32/32 tasks completed; Hard 50% | All 32 tasks were scored; 16 matched exactly |
| Actual edits | File differences in `changes.md` | Inspect what the candidate changed |

If an attempt is rejected, check the selected version to identify which version received the final Test score.

![Selected version and Test results](docs/en/images/workswarm/workswarm-result.png)

The [web interface guide](docs/en/how-to/setup/run-in-browser.md) covers progress, comparison and recovery.

---

## Next steps

- [Developing Co-RSI](docs/en/how-to/develop-corsi.md): add algorithms, benchmarks and harnesses.
- [Full SearchQA experiment](examples/searchqa_harness/README.md): evaluate a baseline and compare evolution results.
- [First experiment and CLI commands](docs/en/tutorial/01-first-evolution.md).
- [Use your own question-answering data](docs/en/tutorial/01-first-evolution.md#use-your-own-question-answering-data).
- [More examples](examples/README.md) and [all documentation](docs/README.md).

## Related links

- [openJiuwen website](https://www.openjiuwen.com/en/)
- [WorkSwarm website and downloads](https://www.openjiuwen.com/en/workswarm)
- openJiuwen repositories: [GitCode](https://gitcode.com/openJiuwen) · [GitHub](https://github.com/openJiuwen-ai)
- Co-RSI source repository: [GitCode](https://gitcode.com/openJiuwen/co-rsi) · [GitHub](https://github.com/openJiuwen-ai/co-rsi)

## License

Co-RSI code is licensed under the [Apache License 2.0](LICENSE). See the [third-party notices](Third_Party_Open_Source_Software_Notice.txt) for bundled materials and their terms.

This product serves solely as a workflow orchestration tool and does not embed any AI model capabilities. When users integrate AI models for specific business scenarios, they shall bear full responsibility for compliance obligations under the EU AI Act and other relevant regulatory frameworks.
