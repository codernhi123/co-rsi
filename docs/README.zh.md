# Co-RSI 文档

[中文](README.zh.md) | [English](README.md)

## 教程

- [第一次评测并演进一个 Agent](zh/tutorial/01-first-evolution.md)
- [第一次扩展 Co-RSI：实现自定义 Filter 算子](zh/tutorial/02-first-extension.md)
- [Workspace 快速入门：纯 Python 工程演进](zh/tutorial/03-workspace-quickstart.md)

## 操作指南

### 1. 环境、入口与数据准备（setup）

- [安装 Co-RSI（含离线环境）](zh/how-to/setup/install.md)
- [在网页中完成 SearchQA 实验（含可选 WorkSwarm 插件）](zh/how-to/setup/run-in-browser.md)
- [使用自备问答数据（JSONL）](zh/how-to/setup/prepare-dataset.md)

### 2. 实验与基础设施配置（configure）

- [配置声明式裁判与混合评测](zh/how-to/configure/judge.md)
- [配置判卷先验自奖励与三模式混合评分](zh/how-to/configure/hybrid-reward.md)
- [配置 LiteAgent 候选资源、模型角色与产物回收](zh/how-to/configure/liteagent.md)
- [配置沙箱后端与隔离网络](zh/how-to/configure/sandbox.md)
- [配置调度并发、双时钟超时与预算报价](zh/how-to/configure/scheduling-and-budget.md)
- [配置搜索策略（RRSI 与并行演化树）](zh/how-to/configure/search-strategies.md)
- [配置与运行模型参数演进（Model RSI）](zh/how-to/configure/model-rsi.md)

### 3. 运行控制、迁移与观测（operations）

- [运行实验、评估基线与自动预算](zh/how-to/operations/run-experiment.md)
- [评测候选版本与跨分集审计](zh/how-to/operations/evaluate-candidates.md)
- [查看、恢复和比较已有运行](zh/how-to/operations/manage-runs.md)
- [冻结迁移候选与跨条件评测](zh/how-to/operations/transfer-candidates.md)
- [从检查点分叉与覆盖配置](zh/how-to/operations/branch-from-checkpoint.md)
- [在轮次之间修改运行配置](zh/how-to/operations/hotfix-config.md)
- [使用 Meta Agent 监视实验](zh/how-to/operations/monitor-with-meta-agent.md)

### 4. 二次开发与测试

- [开发 Co-RSI：算法、Benchmark 与 Harness](zh/how-to/develop-corsi.md)
- [CO-RSI 测试规范](testing.md)

## 参考

- [公开 API 与规范参考](zh/reference/README.md)
- [命令行](zh/reference/cli.md)
- [实验配置](zh/reference/experiment-config.md)
- [内置算子](zh/reference/operator-catalog.md)
- [内置编排器](zh/reference/orchestrator-catalog.md)
- [运行报告](zh/reference/run-reports.md)
- [模型报价规范](zh/reference/model-pricing.md)
- [三维支持矩阵（框架 / 算法 / 后端）](zh/reference/support-matrix.md)
- [正式支持清单](zh/reference/supported-components.md)

## 原理

- [Co-RSI 架构](zh/explanation/architecture.md)
- [极简 Recipe、优先级溯源与 Target/Scope 边界](zh/explanation/recipe-and-targets.md)
- [存储、双线快照与受限工作区](zh/explanation/storage-and-workspace.md)
- [运行身份、调度、租约与恢复](zh/explanation/execution-and-recovery.md)
- [V2 三边界清洁沙箱架构](zh/explanation/sandbox-architecture.md)
- [评估、版本比较、复评边界与双轨计量](zh/explanation/evaluation-and-comparison.md)

## 案例

- [SearchQA](../examples/searchqa/README.md)
- [AIME](../examples/aime/README.md)
- [Hello World](../examples/hello_world/README.md)
- [Workspace Quickstart](../examples/workspace_quickstart/README.md)
- [论文改进](../examples/paper_refinement/README.md)
- [Ascend C 算子](../examples/cannbench/README.md)
- [统一游戏任务（Tank / Tetris / Kitchen / Werewolf）](zh/how-to/configure/games.md)
- [JEV 模型演进](../examples/jev_model_rsi/README.md)
- [全部官方案例](../examples/README.md)
