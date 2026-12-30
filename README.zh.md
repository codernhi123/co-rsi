# Co-RSI

[中文](README.zh.md) | [English](README.md)

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%E2%80%933.13-3776AB.svg)](pyproject.toml)
[![openJiuwen](https://img.shields.io/badge/openJiuwen-JiuwenAgentOS-0F7B5C.svg)](https://www.openjiuwen.com/)

**Co-RSI（Collaborative Recursive Self-Improvement）** 是 openJiuwen 开源、面向 Agent Harness、工程 Workspace 与模型的协同递归自演进引擎。在 `v0.1.0` 中，外部用户无需克隆框架源码或依赖私有镜像仓库，仅凭 `pip install corsi` + 模型服务即可通过零镜像统一 ACP 完成 Agent 与 Workspace 双主线自演进（仅在显式启用容器隔离时才需 Docker 与可选 `corsi-liteagent:latest` 镜像）。

[引擎架构](#co-rsi-引擎架构) · [核心特性](#核心特性) · [安装](#安装) · [快速上手](#快速上手) · [完整文档](docs/README.zh.md) · [更新日志](CHANGELOG.md)

---

## Co-RSI 引擎架构

Co-RSI 采用 **`Application + Kernel + Substrate`** 12 目录单层 `corsi/` 架构，在统一的 `Train / Validation / Test` 三划分隔离、内容寻址快照与 `ScopeGuard` 写回边界下，支持单层独立演进与跨层协同演进。

![Co-RSI 协同自演进架构全景](docs/zh/images/architecture/architecture-overview.svg)

- **15 行极简 Recipe 与来源溯源**：遵循 `用户配置 > Preset/Profile > 组件默认值` 优先级，`corsi plan` 运行前只读展开并输出 8 项计划及字段来源。
- **零镜像统一 ACP 与可选容器隔离**：6 大 Harness（`LiteAgent`、`JiuwenSwarm`、`Codex`、`Claude`、`DSH`、`Pi`）统一经 ACP 传输与 `RuntimeProvider` 调度，退役旧版 Broker 与按 Harness 打包的重型镜像；需要容器隔离时可按需构建可选精简镜像 `corsi-liteagent:latest`。
- **Agent + Workspace 双主线**：支持 `LiteAgent` / `JiuwenSwarm` Agent 演进，也原生支持纯 Python 独立工程演进（`WorkspaceTarget` + `LocalCommandBenchmark`）。

[深入理解核心架构](docs/zh/explanation/architecture.md)

---

## 核心特性

- **零克隆安装包与统一 CLI**：提供 `corsi doctor`、`init`、`plan`、`evaluate`、`run`、`report`、`example fetch`、`harness` 等标准命令（可选 OCI 沙箱镜像见 `containers/liteagent.Dockerfile`）。
- **6 个 GA 算法与一键 Preset**：支持 `GEPA`、`ACE`、`AHE`、`OPRO`、`RRSI`、`SkillOpt` 通过 `orchestrator.preset` 一键装配，保留 18 个 Experimental 算法供研究扩展。
- **阶段级断点续跑**：固定写入 `schema_version` 与 `corsi_version`，支持 `corsi run --resume` 无损复用已完成阶段结果。
- **空白目录可用可视化工作台**：`corsi-lab` 可在任意非仓库空目录直接启动，在浏览器中浏览内置模板、追踪进度、对比实验并使用统一 ACP 交互助手。

---

## 安装

准备 Python `3.11–3.13`（Docker / Podman / nerdctl 仅在显式启用容器隔离如 `corsi-liteagent:latest` 时需要）。Windows 用户须在 WSL2（Ubuntu）+ Docker Desktop Linux 容器模式下工作，并将工作目录置于 WSL2 原生文件系统（如 `~/`）；不支持纯原生 Windows。

```sh
# 方式一：标准用户安装（无需克隆仓库源码）
pip install corsi
corsi doctor

# 方式二：框架开发者源码安装
git clone --branch develop https://gitcode.com/openJiuwen/co-rsi.git co-rsi
cd co-rsi
uv sync --locked
```

从源码构建可选 `liteagent` 隔离镜像时的镜像源（`UV_DEFAULT_INDEX`/`UV_INDEX_URL`/`PIP_INDEX_URL`）与代理透传（`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`）见 [安装 Co-RSI](docs/zh/how-to/setup/install.md)。

---

## 快速上手

### 1. Agent 自演进主线（内置 `SearchQA`，自带离线 `smoke` 小样本）

```sh
corsi doctor
corsi init --dir demo
# 复制 demo/.env.example 为 demo/.env 并填入模型连接凭据
corsi plan --config demo/recipe.yaml
corsi run --config demo/recipe.yaml --output ./runs/searchqa-demo
corsi report --output ./runs/searchqa-demo
```

### 2. 纯 Python Workspace 演进主线（`workspace_quickstart`）

```sh
corsi example fetch workspace_quickstart --dest ./ws-demo
corsi plan --config ws-demo/recipe.yaml
corsi run --config ws-demo/recipe.yaml --output ./runs/ws-demo
corsi report --output ./runs/ws-demo
```

### 3. 独立网页版工作台（`RSI Lab`）

可在任意工作目录（含空白目录）启动，默认进入 Co-RSI Agent，无需安装 Codex：

```sh
corsi-lab
```

浏览器打开 **<http://127.0.0.1:8080>** 即可通过内置 LiteAgent ACP 助手（`#/agent`，基于统一 `/api/experiment-assistant` 接口与 SSE 流式推送，支持切换到外部 ACP 命令）进行自然语言实验规划，或直达手动工作台（`#/lab`）。打开 **模型设置**（`#/settings`）保存支持工具调用的 Chat Completions 连接；规划助手、Target 与 Worker 可共用或分别指定连接。内置 LiteAgent 不依赖 openJiuwen。详细操作见 [网页端指南](docs/zh/how-to/setup/run-in-browser.md)、[服务与助手配置](corsi/lab/README.md) 与 [WorkSwarm 可选插件](plugins/rsi-lab/README.md#安装和连接)。

---

## 运行结束后查看结果

通过 CLI 查看运行目录中的 `README.md` 与 `changes.md`，或在 RSI Lab 「实验记录」打开详情确认最终 `Test` 评分、选中版本、每轮准入结论与 Token 拆分开销。

![演进详情中的选中版本和 Test](docs/zh/images/workswarm/workswarm-result.png)

## 四象限文档导航

- **教程（Tutorials）**：[第一次演进](docs/zh/tutorial/01-first-evolution.md) · [扩展 Filter 算子](docs/zh/tutorial/02-first-extension.md) · [Workspace 快速入门](docs/zh/tutorial/03-workspace-quickstart.md)
- **操作指南（How-to）**：[安装与镜像](docs/zh/how-to/setup/install.md) · [运行实验](docs/zh/how-to/operations/run-experiment.md) · [评测候选](docs/zh/how-to/operations/evaluate-candidates.md) · [网页端指南](docs/zh/how-to/setup/run-in-browser.md) · [开发者接入指南](docs/zh/how-to/develop-corsi.md)
- **原理解析（Explanation）**：[核心架构](docs/zh/explanation/architecture.md) · [极简 Recipe 与 Target](docs/zh/explanation/recipe-and-targets.md) · [执行与恢复](docs/zh/explanation/execution-and-recovery.md) · [评估与对比](docs/zh/explanation/evaluation-and-comparison.md)
- **规范参考（Reference）**：[三维支持矩阵](docs/zh/reference/support-matrix.md) · [CLI 参考](docs/zh/reference/cli.md) · [配置规范](docs/zh/reference/experiment-config.md) · [编排器与算法](docs/zh/reference/orchestrator-catalog.md) · [正式支持清单](docs/zh/reference/supported-components.md) · [API 参考](docs/zh/reference/README.md)
- **官方案例（`corsi example fetch`）**：[SearchQA](examples/searchqa/README.md) · [AIME](examples/aime/README.md) · [Hello World](examples/hello_world/README.md) · [Workspace Quickstart](examples/workspace_quickstart/README.md) · [全部文档目录](docs/README.zh.md)

## 相关链接

- [openJiuwen 官网](https://www.openjiuwen.com/)
- [WorkSwarm 官网与下载](https://www.openjiuwen.com/workswarm)
- openJiuwen 开源仓库：[GitCode](https://gitcode.com/openJiuwen) · [GitHub](https://github.com/openJiuwen-ai)
- Co-RSI 开源代码仓：[GitCode](https://gitcode.com/openJiuwen/co-rsi) · [GitHub](https://github.com/openJiuwen-ai/co-rsi)

## 许可证

Co-RSI 自有代码采用 [Apache License 2.0](LICENSE)。随仓分发的第三方材料及其许可见[第三方声明](Third_Party_Open_Source_Software_Notice.txt)。

本产品仅作为流程编排工具，不包含 AI 模型能力；用户在连接 AI 模型用于特定业务场景时，需自行承担欧盟 AI 法案等相关合规义务。
