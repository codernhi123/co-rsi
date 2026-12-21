# Co-RSI 架构

Co-RSI 将可替换的演进策略建立在统一的受管执行与评估底座之上。一次演进从已知版本和冻结的评测条件出发，通过声明式配方（Recipe）装配编排器、阶段算子、修改边界与外部适配器，在统一的安全隔离、版本谱系与成本计量机制下持续生成、筛选、验证并晋升新版本。

---

## 一、可分可合：单点独立演进与跨层协同

Co-RSI 面向工作产物（Artifact）、执行框架（Harness）与模型（Model）三类演进对象，遵循「可分可合」的设计理念：单个任务既可以只聚焦某一类对象独立演进，也可以在单点优化遇到瓶颈时将多个层次衔接起来，通过交替冻结、轮流演进实现跨层协同。

以优化底层计算算子为例：算子源码是要交付的工作产物（Artifact），可直接针对源码做单层迭代；如果执行修改的 Agent 反复提交编译失败或性能不达标的改动，可以先演进其执行框架（Harness），补充编译与剖析技能；演进过程中积累的交互轨迹又可用于模型持续学习（Continual Learning）；模型更新后，再在相同评测条件下重新验证组合并精简外层冗余提示词。

围绕这一设计，Co-RSI 覆盖三个正交且可组合的演进方向：
- **Auto-Evolve（工作产物演进）**：优化算子源码、业务代码库、科研文档、策略脚本与静态数据集；
- **Auto-Harness（执行框架演进）**：优化提示词、技能、工具、记忆、工作流拓扑与框架代码；
- **Continual Learning（模型与训练演进）**：利用新鲜执行轨迹与去污染数据配方持续更新轻量门控或专用模型权重。

---

## 二、四层架构如何落地为工程体系

Co-RSI 将顶层四层概念架构映射为本仓库可运行的工程体系：

![Co-RSI 协同自演进架构全景](../images/architecture/architecture-overview.svg)

| 架构层 | 本仓库工程承载 | 在一次运行中的主要职责 |
| :--- | :--- | :--- |
| **演进协作层** | **可编程编排器（Orchestrator）** | 组织阶段调用顺序，决定单层搜索拓扑与跨层交替切换时机。 |
| **演进引擎层** | **声明式配方（Recipe）+ 6 类算子（Operator）+ 修改边界（Scope）** | 配方绑定实验配置与组件版本；Scope 限定可修改范围；6 类算子执行各阶段策略。 |
| **公共能力层** | **受管公共底座（Substrate）+ 运行内核（Kernel）** | 底座提供版本快照、轨迹记录、隔离运行、评估与计量；内核负责步骤调度、提交与恢复。 |
| **平台适配层** | **标准适配契约（Adapters）** | `Target` 执行候选，`Benchmark` 准备任务并评分，`Worker` 调用修改后端（并预留面向模型演进的 `Trainer` 扩展契约）。 |

---

## 三、核心原语与职责边界

Co-RSI 采用**「策略归算子，调度归内核，机制归底座」**的分工，核心抽象围绕三大原语展开：

1. **修改边界（`Scope`）**：将工作区划分为 **`Editable`（允许修改）**、**`Readonly`（只读参考）** 与 **`NoAccess`（隐藏保护）**。跨层演进时按阶段收窄 `Editable`，评测脚本与盲测集全程处于 `NoAccess`。
2. **六类标准能力算子（`Operator`）**：

| 算子阶段 | 主要输入 | 交给下一步的产物 | 核心职责 |
| :--- | :--- | :--- | :--- |
| **Select** | 可选版本谱系与尝试历史 | 本轮父版本（或父本集合） | 决定探索起点（贪心最优、帕累托前沿、演化树择优） |
| **Rollout** | 父版本、训练任务池与已有反馈 | 本轮采样计划与复用范围 | 决定训练集抽样策略（全量、轮内批次、`EpochBatchSampler` 等） |
| **Diagnose** | 父版本及其训练执行反馈 | 结构化诊断报告（根因与修改建议） | 只读分析失败轨迹与开销瓶颈；简单场景支持直通透传 |
| **Optimize** | 诊断报告与受 Scope 约束的候选工作区 | 工作区实际文件改动与修改说明 | 制定修改方案并生成候选（单次补丁、连续会话、热修复提案等） |
| **Filter** | 候选改动、父本与阶段上下文 | 是否进入正式评测及预检理由 | 在内核硬性 Scope 校验后做前置快筛（语法/编译检查、去重、同批探测） |
| **Gate** | 父版本与候选的可比较评测报告 | 准入裁决（晋升 / 归档 / 回退）及理由 | 依据独立验证集得分、旧题保持率与成本账单做纯逻辑准入 |

3. **声明式配方（`Recipe`）**：绑定演进对象、基准、Scope、编排器、六类算子与预算上限。启动准备阶段解析全部实现并冻结运行身份与数据集指纹，保证跨轮与跨实验可复现。

> **三对关键职责分界**：
> - **`Scope` 与 `Filter`**：`Scope` 由底座强制执行，用于限制文件访问与修改范围；`Filter` 属于策略层的候选预检。更换或关闭 `Filter` 时，`Scope` 约束仍然有效。
> - **`Optimize` 与 `Worker`**：制定或调整修改方案归 `Optimize`，启动后端进程、管理连续会话与交接工作区归 `Worker`，中断重启后判定是否重新派发归 `Kernel`。
> - **`Benchmark` 与 `Gate`**：定义单题评分规则归 `Benchmark`，综合得分、旧题保持率与成本作出准入决策归 `Gate`。

---

## 四、算法如何扩展：双尺度可编程编排器

### 1. 单层内搜索拓扑可编程

同一组算子可在不同编排器下组织出不同的搜索流程。例如，默认编排器每轮单链尝试一次修改；多候选编排器共享一次选择、采样与诊断，从 `Optimize` 阶段按 `candidate_count` 并行扇出多个候选分支（图中 A、B），各自经过 `Filter` 与独立验证后进入 `Gate`：

![同一组算子，两种搜索流程](../images/architecture/orchestrator-search.svg)

除 `default` 与 `multi_candidate` 外，仓库还内置 `tree_exploration`（多父本演化树探索）、`artifact_group`（群体协同优化）、`composite`（跨层组合）与 `evaluation`（纯评测），以及 GEPA、ACE、AHE、OPRO、RRSI、SkillOpt、AutoSaddler 等 17 个算法编排器与 `model_harness_rsi` 算子集（完整清单见[内置编排器与算法目录](../reference/orchestrator-catalog.md)），并支持通过 `corsi hotfix` 在轮间调整下一轮算子、Worker 与预算上限。[默认编排](../../../library/common/orchestrators/default.py) · [多候选编排](../../../library/common/orchestrators/multi_candidate.py) · [演化树编排](../../../library/common/orchestrators/tree_exploration.py)

### 2. 跨层级交替协同编排

当任务涉及跨层协同（如 `Harness ⇄ Model` 或 `Artifact ⇄ Harness`）时，外层变更会使历史轨迹分布失效。复合编排器通过**交替冻结非目标层并按阶段切换 `Scope` 与算子组**，衔接不同层次的演进过程，规划支持固定周期交替、按瓶颈指标条件跳转以及元智能体动态路由（持续演进中）三种跨层调度模式：

![Orchestrator 双层可编程编排](../images/architecture/orchestrator-dual-scale.svg)

### 3. 如何选择扩展位置

| 想改变的行为 | 扩展位置 | 示例 |
| :--- | :--- | :--- |
| 保留阶段顺序与分支关系，改变某一步策略 | **Operator** | 替换 `Gate`，在同一份验证报告上引入新的成本上限或旧题保持率条件 |
| 复用阶段策略，改变调用次数、并行度或流转条件 | **Orchestrator** | 将一次诊断扇出给多个修改分支，或在停滞时切换下一演进阶段 |
| 同时改变搜索拓扑与阶段判断 | **Orchestrator + Operator** | 设计多父本树搜索时，由专用 `Select` 挑选父本集，由编排器分配分支预算 |

自定义编排器均通过受管运行时发起阶段调用，并为每次逻辑调用提供稳定的调用键（Call Key）。内核据此记录并提交每步结果；中断恢复时，已提交步骤直接复用，不同分支的改动与裁决按各自调用键区分。[受管运行时](../../../src/corsi/orchestration/runtime.py) · [执行与恢复](execution-and-recovery.md)

---

## 五、演进算法共用的受管底座

所有演进算法与编排流程共用同一套受管底座。在任务、评分协议与预算一致的前提下，不同算法产生的候选和开销均按统一口径记录，便于客观比较。

![Co-RSI 公共受管底座：版本快照、隔离沙箱与断点续跑](../images/architecture/substrate-isolation-recovery.svg)

| 底座服务 | 核心机制与不变量 |
| :--- | :--- |
| **版本管理** | 基于双线内容寻址存储（`.corsi-store/` 下的 CAS `TreeManifest` 对象池与只读 `BlobStore` 叶子池）生成不可变快照；大体积模型权重通过 `model/checkpoint_ref.json` 外部指针关联，由 `PinRegistry` 保护活跃引用。[存储与受限工作区](storage-and-workspace.md) |
| **调度与恢复** | `Coordinator` 提供四阶段生命周期、双时钟预算（`wall_deadline` / `working_limit`）与四维正交配额（`loop.scheduling`）；调度与租约真值落在 `scheduling.sqlite3`（WAL + Fencing Token），与正式档案 `archive.jsonl` 分工明确。 |
| **轨迹与数据** | 透明记录执行轨迹、工具调用与阶段产物，并关联至具体任务、版本与调用键，同时支撑上层诊断归因与下游训练样本构建。 |
| **独立评估** | 有标准答案场景执行 `Train / Validation / Test` 三分隔离；容器与 Harbor 等任务支持 Stage A 沙箱执行 + Stage B 离线隔离重评（`ArtifactManifest`）；无标准答案场景支持声明式检查与正反换位匿名盲评。[评估与计量](evaluation-and-comparison.md) |
| **隔离运行** | V2 三边界清洁沙箱统一分离宿主机控制面、隔离执行后端（`os_light` `bwrap`+seccomp / `seatbelt`、`docker` `runc`/`runsc`、`remote_broker`）与可信 Egress Vault，按 `ISOLATION_RANK` fail-closed 防降级。[三边界沙箱架构](sandbox-architecture.md) |
| **成本与指标** | 独立计量被演进对象（`Target` 线上推理）与演进执行器（`Worker` 演进过程）的 Token、耗时与预算，并支持启动前环境检查与运行后四项可比性核验。 |

以 `Optimize` 为例：算子在受限候选工作区提交修改，内核调用底座按 `Scope` 核对真实差异并落盘候选快照，随后提交阶段记录。若中途断网或容器超时，执行 `--resume` 后内核根据稳定调用键核对已提交记录，跳过已完成阶段并对在途任务做防重发保护。[执行与恢复](execution-and-recovery.md) · [存储与受限工作区](storage-and-workspace.md) · [评估与比较](evaluation-and-comparison.md)

---

## 六、平台适配契约与仓库模块地图

### 1. 标准适配契约

一次演进涉及执行候选、委托后端修改、按协议评分以及（在模型演进场景下）触发训练更新。Co-RSI 通过职责正交的适配器解耦外部变化，使配方可独立替换任意一方而不影响编排主循环：

| 外部变化 | 适配契约 | 核心职责与交付物 |
| :--- | :--- | :--- |
| 更换被演进的 Harness、产物或运行环境 | **Target** | 加载指定候选快照执行任务，输出候选结果供评分。 |
| 更换执行诊断或修改的 Agent 后端 | **Worker** | 接收 `Optimize` 制定的修改任务，管理后端进程或连续会话并交回工作区改动与用量回执。 |
| 更换数据集、任务环境或评分协议 | **Benchmark** | 准备冻结切分的任务、投送隔离环境载荷，并按固定协议给出可比较的评测报告。 |
| 对接外部模型微调、强化学习或权重合并引擎 | **Trainer** *(模型演进扩展方向)* | 接收去污染后的训练集与父模型引用，执行训练并返回新权重引用与算力回执。 |

同一种 Harness（如 `LiteAgent`、`JiuwenSwarm`、`Codex`）可以分别或同时承担 `Target` 与 `Worker` 两种角色。以 `LiteAgent` 为例：用它回答 SearchQA 题目时，框架需要的是**指定候选快照对题目的回答**（`Target`）；委托它调整提示词时，框架需要的是**修改任务结束后的工作区改动**（`Worker`）。两种角色按输入、交付物和计费归属明确分离，可独立配置与替换。[组件契约](../../../src/corsi/contracts/) · [适配器实现](../../../src/corsi/adapters/)

### 2. 源码目录职责速查

| 目录 | 维护职责 |
| :--- | :--- |
| [`src/corsi/contracts/`](../../../src/corsi/contracts/) | 六类算子接口、阶段数据模型与输入输出校验契约 |
| [`src/corsi/orchestration/`](../../../src/corsi/orchestration/) | 算子绑定、阶段输入适配与受管运行时调用 |
| [`src/corsi/kernel/`](../../../src/corsi/kernel/) | 调用调度（`scheduling/`）、阶段提交、稳定调用键复用与断点恢复 |
| [`src/corsi/checkpoint/`](../../../src/corsi/checkpoint/) | 轮末清单（schema 2）、历史分支预览与创建、训练步日志、会话现场与 `ModelRef` 读取 |
| [`src/corsi/substrate/`](../../../src/corsi/substrate/) | Scope 校验、双线 CAS 快照存储（`storage/`）、V2 三边界沙箱（`sandbox/{backends,control,egress}/`）、两阶段评测（`evaluation/`）、SQLite 租约（`leasing/`）、计量与观测 |
| [`src/corsi/adapters/`](../../../src/corsi/adapters/) · [`src/corsi/agents/`](../../../src/corsi/agents/) | 共享适配工具、模型 Target（`causal_lm/`、`jev_model/`、`harness/`）与各 Harness 后端环境 |
| [`adapters/`](../../../adapters/) | 顶层正式适配器：`benchmarks/`、`targets/`、`workers/` |
| [`library/`](../../../library/) | 通用阶段算子（`common/`）、内置算法配方（`algorithms/`）与领域知识策略（`domains/`） |
| [`src/corsi/run/`](../../../src/corsi/run/) · [`src/corsi/views/`](../../../src/corsi/views/) | CLI、配方装配、沙箱环境配置、`hotfix` 入口，以及基于正式归档的视图与可比性报告 |
| [`apps/rsi_lab/`](../../../apps/rsi_lab/) · [`plugins/rsi-lab/`](../../../plugins/rsi-lab/) | 独立网页版 RSI Lab（含 `LocalModelRunner` 协议）与 WorkSwarm 桌面插件 |

容器沙箱侧由 `Target` 将题目和候选快照提交给 Broker，由 Broker 管理任务容器，Responses 网关在独立容器内代持上游凭据并回收用量；各组件共用底座的进程管理与沙箱命令载荷入口。[Broker Task 客户端](../../../src/corsi/adapters/shared/broker_task.py) · [Broker 服务](../../../src/corsi/substrate/sandbox/experiment_broker.py) · [Responses 网关](../../../src/corsi/substrate/sandbox/gateways/responses.py) · [进程管理](../../../src/corsi/substrate/process) · [沙箱命令载荷](../../../src/corsi/substrate/sandbox/process.py)

<a id="模块索引与扩展位置"></a>

**继续阅读** · [运行身份、提交与恢复](execution-and-recovery.md) · [评估、版本比较与结果解释](evaluation-and-comparison.md) · [V2 三边界清洁沙箱架构](sandbox-architecture.md) · [开发算法、Benchmark 与 Harness](../how-to/develop-corsi.md)
