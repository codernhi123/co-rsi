# Co-RSI

[中文](README.zh.md) | [English](README.md)

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%E2%80%933.13-3776AB.svg)](pyproject.toml)
[![openJiuwen](https://img.shields.io/badge/openJiuwen-JiuwenAgentOS-0F7B5C.svg)](https://www.openjiuwen.com/)

**Co-RSI（Collaborative Recursive Self-Improvement）** 是 openJiuwen 开源、面向 JiuwenAgentOS 与通用 AI 系统的协同递归自演进引擎。它面向工作产物（Artifact）、执行框架（Harness）与模型（Model）的持续演进与跨层协同，在统一的运行环境、评测标准与成本约束下改进 AI 系统，使其运行更快、成本更低、任务更准、经验更足，并支持对不同自演进算法进行公平比较。

[Co-RSI 引擎架构](#co-rsi-引擎架构) · [核心特性](#核心特性) · [安装](#安装) · [快速上手](#快速上手) · [WorkSwarm 界面](#workswarm-上手)

---

## Co-RSI 引擎架构

Co-RSI 面向工作产物（Artifact）、执行框架（Harness）与模型（Model）三类演进对象，遵循「可分可合」的设计理念：既支持按需单独优化某一类对象（如单独迭代代码、算子与文档，或定向调优提示词、技能与工作流），也支持在统一的版本谱系与评测基准下将多个层次衔接起来，通过交替冻结、轮流演进实现跨层协同。

围绕这一理念，Co-RSI 的顶层架构划分为**演进协作层、演进引擎层、公共能力层与平台适配层**四层职责。本仓库将这一设计落地为可运行的工程体系：由**可编程演进编排器（Orchestrator）**承接演进协作层，驱动 Auto-Evolve（产物）、Auto-Harness（框架）与 Continual Learning（模型）三类演进过程；由下沉的**受管公共底座**提供服务化公共能力；通过 `Target`、`Benchmark`、`Worker` 等标准契约完成平台适配。

![Co-RSI 协同自演进架构全景](docs/zh/images/architecture/architecture-overview.svg)

在工程实现上，架构图包含以下三个主要部分：

- **可编程编排器（Orchestrator）**：将搜索流程与具体阶段策略解耦。在单层级内，支持按任务需求裁剪步骤、加入连续编辑内循环、多分支并行与演化树搜索、多模块轮换与前置预筛；在跨层级演进中，支持交替冻结非目标层并切换修改边界，按固定周期、指标条件或动态路由衔接产物、框架与模型的演进过程。
- **受管公共底座（Substrate）**：采用「策略归算子、调度归内核、机制归底座」的分工，跨任务统一提供版本快照与完整谱系、轨迹与数据管理、文件差异越权校验、隔离容器运行与模型凭据网关、阶段级持久化恢复以及用量统计。
- **生态适配与声明式装配**：通过 `Target`、`Benchmark`、`Worker`（及面向模型演进的 `Trainer`）标准契约接入外部框架、评测基准与执行后端，并配合声明式配方（Recipe）、修改边界（Scope）与 6 类可插拔算子完成实验装配与复现。

[了解 Co-RSI 引擎架构](docs/zh/explanation/architecture.md)

---

## 核心特性

- **单点独立演进与跨层协同**：可单独优化代码、算子、文档等工作产物，或调优提示词、技能、工具与工作流等 Harness 资源，也可在统一版本谱系下交替演进多个层次。
- **可扩展算法库与公平对比**：内置 `GEPA`、`ACE`、`AHE`、`OPRO`、`RRSI` 等算法及多种通用编排器；替换编排或算子无需改动底座，便于在相同任务、数据切分与预算下对比算法效果。
- **隔离验证与成本拆分**：在无密钥沙箱与模型代理网关下运行候选，按修改边界（Scope）核验文件改动，结合 Train / Validation / Test 隔离评测与准入门禁降低评测泄漏和已有能力退化风险，并分开计量线上推理（Target）与演进过程（Worker）的 Token 开销。
- **阶段级断点续跑与轮间调整**：单轮内每个算子阶段完成后自动落盘 Checkpoint，中断后可通过 `--resume` 复用已完成结果继续执行；长周期运行中支持通过 `corsi hotfix` 调整下一轮算子、Worker 与资源上限。
- **WorkSwarm 可视化工作台（RSI Lab）**：提供桌面端插件，支持可视化配置修改边界与配方、实时追踪容器化进度、通过 `adopt` 无损接管后台任务，以及在核验初始快照、评测集、评分协议与模型一致的前提下开展基线与演进结果对比。

---

## 安装

推荐从源码安装，使用独立网页版 RSI Lab 配置实验、查看进度和读取报告。CLI 与可选的 WorkSwarm 插件使用同一套运行能力。

准备 Git、uv 和 Python 3.11–3.13。在 Windows 上通过 WSL2（Ubuntu）配合 Docker Desktop 使用，并将仓库置于 WSL2 原生文件系统（如 `~/`）中，不再支持纯原生 Windows。启动页面和浏览已有本地记录只需 Python 环境；运行实验还需 Docker、模型服务及对应案例资源。

```sh
git clone --branch develop https://gitcode.com/openJiuwen/co-rsi.git co-rsi
cd co-rsi
uv sync --locked
```

环境检查与配置预览见[安装指南](docs/zh/how-to/setup/install.md)。

---

## 快速上手

默认使用独立网页版，无需安装 WorkSwarm。以下命令从仓库根目录执行。

### 网页端启动

**1. 启动服务。** 默认进入 Co-RSI Agent，无需安装 Codex：

```sh
uv run corsi-lab
```

在浏览器打开 **<http://127.0.0.1:8080>**。默认连接启动命令所在的项目目录。启动终端需要保持运行；按 `Ctrl+C` 退出 Web 服务。只使用手动工作台时可加 `--no-agent`。

**2. 准备模型和运行镜像。** 打开[模型设置](http://127.0.0.1:8080/#/settings)，保存支持 Chat Completions 和工具调用的服务地址、模型名与密钥。规划助手、Target 和 Worker 可共用默认连接，也可分别指定连接。首次运行 SearchQA 前，先启动 Docker，并在仓库根目录构建运行镜像：

```sh
docker buildx build --platform linux/amd64 --target framework -f containers/agents/Dockerfile -t corsi-corsi:latest --load .
```

**3. 选择并启动实验。** 选择 **searchqa → Harness → LiteAgent**，任务模板选 `examples/searchqa_harness/searchqa.yaml`，方法选「沿用任务模板 / 手动配置」。设置独立的实验名，核对题量、预算和最大尝试次数：`0` 只评测初始版本，正整数运行候选演进。勾选「确认调用真实模型」，点击「生成并运行」。

**4. 查看记录。** 在「实验记录」打开本次运行，查看阶段进度、评分、用量和最终 Test 完成状态。列表先显示记录，再后台补齐摘要。

[完整网页端指南](docs/zh/how-to/setup/run-in-browser.md)包含基线与演进对比、历史记录继承和恢复。[服务与助手配置](apps/rsi_lab/README.md)说明端口、持久化 Agent 和启动方式。

### 自然语言规划

内置 LiteAgent 基于 openJiuwen，默认使用 Lab 模型。发送规划请求即会调用模型，可能产生费用；实验需另行确认。新对话可单独指定规划模型，或切换到已安装的 JiuwenSwarm、Codex。仅使用 Codex 后端或让助手生成数据集适配代码时需要单独配置 Codex CLI。

打开 <http://127.0.0.1:8080> 即进入 Co-RSI Agent。例如输入「用 SearchQA 的 LiteAgent 模板优化一轮，训练、验证、测试各取 8 题」。核对或修订方案，确认调用真实模型后才会启动实验。运行中可问「现在进展怎么样了」，或打开 RSI Lab 查看当前实验详情。直接访问 [工作台](http://127.0.0.1:8080/#/lab) 仍可手动配置实验。

默认 Web 端口为 `8080`，独立 Agent 服务端口为 `8081`。规划后端不会改变实验配方中的 Worker 或 Target。首页案例需匹配当前工作区的模板，不会以模拟任务替代缺失的配置。

### CLI 上手

需要脚本、批量运行或直接调用 Recipe 时，使用 [CLI 教程](docs/zh/tutorial/01-first-evolution.md#cli-操作与报告)。

<a id="workswarm-上手"></a>

### 可选 WorkSwarm 插件

已有 WorkSwarm 环境可使用[插件安装说明](plugins/rsi-lab/README.md#安装和连接)。插件与网页版共享页面和业务 API。同一个实验工作区由一个服务管理；切换入口前先停止原服务。

---

## 运行结束后查看结果

网页端从「实验记录」打开详情；CLI 从运行目录的 `README.md` 读取报告。先看最终 Test 评分，再查看选中版本和尝试结论，最后打开 `changes.md` 核对实际修改。

下面是一条结果记录的阅读示意：

| 报告内容 | 示例 | 含义 |
| :--- | :--- | :--- |
| 尝试 1 | 修改 `prompts/system.md`，候选被采用 | 本次修改通过了准入判断 |
| 选中版本 | 尝试 1 的候选 | 最终 Test 评测这个版本 |
| 最终 Test | 完成 32/32 题，Hard 50% | 32 题均完成评分，其中 16 题严格匹配 |
| 实际修改 | `changes.md` 中的文件差异 | 查看候选具体改了什么 |

若尝试结论为拒绝，沿「选中版本」确认本次最终采用的版本，再读取它的 Test 成绩。

![演进详情中的选中版本和 Test](docs/zh/images/workswarm/workswarm-result.png)

[完整网页端操作指南](docs/zh/how-to/setup/run-in-browser.md)介绍进度跟踪、结果比较与恢复。

---

## 下一步

- [开发 Co-RSI](docs/zh/how-to/develop-corsi.md)：新增算法、Benchmark 和 Harness。
- [完整 SearchQA 实验](examples/searchqa_harness/README.md)：运行基线并比较演进结果。
- [使用自己的问答数据](docs/zh/tutorial/01-first-evolution.md#使用自己的问答数据)。
- [其他案例](examples/README.md)与[全部文档](docs/README.zh.md)。

## 相关链接

- [openJiuwen 官网](https://www.openjiuwen.com/)
- [WorkSwarm 官网与下载](https://www.openjiuwen.com/workswarm)
- openJiuwen 开源仓库：[GitCode](https://gitcode.com/openJiuwen) · [GitHub](https://github.com/openJiuwen-ai)
- Co-RSI 开源代码仓：[GitCode](https://gitcode.com/openJiuwen/co-rsi) · [GitHub](https://github.com/openJiuwen-ai/co-rsi)

## 许可证

Co-RSI 自有代码采用 [Apache License 2.0](LICENSE)。随仓分发的第三方材料及其许可见[第三方声明](Third_Party_Open_Source_Software_Notice.txt)。

本产品仅作为流程编排工具，不包含 AI 模型能力；用户在连接 AI 模型用于特定业务场景时，需自行承担欧盟 AI 法案等相关合规义务。
