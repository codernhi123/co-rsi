# Co-RSI Documentation

[English](README.md) | [中文](README.zh.md)

## Tutorials

- [Evaluate and evolve your first agent](en/tutorial/01-first-evolution.md)
- [Extend Co-RSI: implement a custom Filter operator](en/tutorial/02-first-extension.md)

## How-to guides

### 1. Setup, entrypoints, and data (setup)

- [Install Co-RSI (including offline setups)](en/how-to/setup/install.md)
- [Run SearchQA experiments in the browser (with optional WorkSwarm plugin)](en/how-to/setup/run-in-browser.md)
- [Prepare custom QA datasets (JSONL)](en/how-to/setup/prepare-dataset.md)

### 2. Experiment and infrastructure configuration (configure)

- [Configure declarative judges and hybrid evaluation](en/how-to/configure/judge.md)
- [Configure LiteAgent resources, model roles, and artifact capture](en/how-to/configure/liteagent.md)
- [Configure sandbox backends and egress isolation](en/how-to/configure/sandbox.md)
- [Configure scheduling, dual-clock timeouts, and cost budgets](en/how-to/configure/scheduling-and-budget.md)
- [Configure search strategies (RRSI and parallel tree exploration)](en/how-to/configure/search-strategies.md)
- [Configure and run model-parameter evolution (Model RSI)](en/how-to/configure/model-rsi.md)

### 3. Run operations, transfer, and monitoring (operations)

- [View, resume, and compare runs](en/how-to/operations/manage-runs.md)
- [Transfer frozen candidates for cross-task evaluation](en/how-to/operations/transfer-candidates.md)
- [Branch from checkpoints and override configs](en/how-to/operations/branch-from-checkpoint.md)
- [Modify run config between rounds (hotfix)](en/how-to/operations/hotfix-config.md)
- [Monitor experiments with Meta Agent](en/how-to/operations/monitor-with-meta-agent.md)

### 4. Extending Co-RSI

- [Develop Co-RSI: operators, orchestrators, benchmarks, and harnesses](en/how-to/develop-corsi.md)

## Reference

- [Public API and specification reference](en/reference/README.md)
- [CLI](en/reference/cli.md)
- [Experiment configuration](en/reference/experiment-config.md)
- [Built-in operators](en/reference/operator-catalog.md)
- [Built-in orchestrators](en/reference/orchestrator-catalog.md)
- [Run reports](en/reference/run-reports.md)
- [Model pricing specification](en/reference/model-pricing.md)
- [Supported components](en/reference/supported-components.md)

## Explanation

- [Co-RSI architecture](en/explanation/architecture.md)
- [Storage, dual-line snapshots, and scoped workspaces](en/explanation/storage-and-workspace.md)
- [Run identity, scheduling, leases, and recovery](en/explanation/execution-and-recovery.md)
- [V2 three-boundary clean sandbox architecture](en/explanation/sandbox-architecture.md)
- [Evaluation, version comparison, regrade boundaries, and dual-track metering](en/explanation/evaluation-and-comparison.md)

## Examples

- [SearchQA](../examples/searchqa_harness/README.md)
- [AIME](../examples/aime_harness/README.md)
- [Hello World](../examples/hello_world/README.md)
- [Paper refinement](../examples/paper_refinement/README.md)
- [Ascend C kernels](../examples/cannbench/README.md)
- [Unified game tasks (Tank / Tetris / Kitchen / Werewolf)](../examples/games/README.md)
- [JEV model evolution](../examples/jev_model_rsi/README.md)
- [All official examples](../examples/README.md)
