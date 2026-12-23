---
id: D-20261105-benchmark-integration
type: D
title: Benchmark 接入设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- benchmark-integration
files:
- corsi/adapters/benchmark/registry.py
- corsi/contracts/benchmark.py
- corsi/kernel/evaluation/evaluator.py
- corsi/substrate/preparation.py
- corsi/application/experiment.py
sources:
- id: D-20261109-0949-corsi-qa-benchmarks
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: c42d2e192d97db2f2b36f44c492c22ba299fd226
- id: B_20261126_1821_qa_jsonl_record_boundaries
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 1f474c85a36cb1dfda299788821df897338ccb8f
- id: F_20261126_1815_benchmark_dataset_layout
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: ace5f09b5e1cdad05cb5bdc3ca7d42c2922e5b70
---

# Benchmark 接入设计

Benchmark 将数据或任务定义转成可执行的公开任务，再按自己的协议解释执行输出、生成分数。例如，用户提交 HotpotQA 的 Test JSONL，实验入口选择 HotpotQA 适配器，适配器准备题面与私有答案；Target 作答后，由 HotpotQA 评分。任务怎样排队、失败后是否重试，以及成绩能否用于候选准入，分别由评估层和 Gate 负责。

## 1. 职责与代码组织

本模块维护 Benchmark 的接入方式、数据解释和评分实现。它覆盖多种实现，共享的是准备与判分接口，不要求所有数据集使用同一种题面、评分算法或数据来源。

```text
corsi/adapters/benchmark/
├── split_dataset.py     # QA 数据切分与准备的共享逻辑
├── searchqa/            # 固定来源、用户输入及两种评分协议
├── cannbench/           # 官方评分、报告核验与阶段工具
├── paper/               # 论文量表、证据与专用比较
├── common/judge/        # 共用模型调用、证据检查与双向比较机制
├── configured/          # 按任务配置组合检查
└── games/tasks.py       # 游戏种子分区与任务计划
corsi/adapters/benchmark/registry.py         # 正式名称、变体与绑定声明
corsi/adapters/benchmark/registration.py # 注册数据类型、校验与按需加载
corsi/contracts/benchmark.py        # Task、准备及判分契约
corsi/adapters/benchmark/binding.py # 接入及运行绑定
corsi/algorithm/ace/reflection_grading.py # ACE 专属评分包装
```

| 协作者 | 拥有的决定 | 与 Benchmark 的交接 |
| --- | --- | --- |
| 实验作者 | 对照成员、顺序、切分与迁移关系 | 提供数据与配方；本地 QA 不替作者重新抽样 |
| Experiment/Recipe 装配 | 选择组件、解析配置、准备与冻结运行输入 | 调用数据准备或适配器准备，保存配置与准备事实 |
| Benchmark | 解释数据、构造任务、定义评分和汇总语义 | 提供公开任务、私有判分资源及条件；返回评分 |
| Target/Harness | 执行候选、返回输出和执行事实 | 只取得执行所需的公开输入与资源 |
| Evaluator/受管执行 | 计划、调用、有限恢复、结果校验与报告 | 调用 `grade` 并按声明汇总，保存输出及判分事实 |
| Gate | 根据正式结果决定准入 | 消费评估报告，不由 Benchmark 代做准入决策 |

代码入口：[注册表](../../../../corsi/adapters/benchmark/registry.py)、[Benchmark 契约](../../../../corsi/contracts/benchmark.py)、[准备数据结构](../../../../corsi/substrate/preparation.py)。评估调度仍由 [S-05](../../specs/S-05-evaluation-engine.md)维护；Recipe 初始化与恢复由 [S-11](../../specs/S-11-recipe-assembly.md)维护。

## 2. 两种接入入口

Recipe 和 Experiment 共用 `use`、可选 `variant` 和 `config`。SearchQA 用 `skillopt-hard-f1` 和 `text-em-f1` 区分评分语义。CANNBench 用 `operator-split` 和 `fixed-operator` 区分任务计划。框架将选择展开为冻结的实现及配置。仓外组件可直接使用 `module/name`，经 Recipe 组件检查后走同一准备及评分链路。ACE 在非零演进时以内部绑定装配包装，并保留内层 Benchmark 的配置。 [支持清单](../../../../docs/zh/reference/supported-components.md)

## 3. 准备结果与事实归属

数据集准备和运行准备是两个交接点。本地 QA 先将原始记录转换为数据集文件及 manifest，随后适配器校验这些文件，生成公开 Task 与私有答案，交给框架保存。数据规划与物化由 Experiment 调用数据提供者，`Benchmark.prepare` 完成公开任务与私有评分产物的运行交接。

| 对象 | 写入方 | 用途与事实来源 |
| --- | --- | --- |
| 数据集 manifest | 数据集的 `data.py` | 固定成员顺序、评分协议、原始输入摘要和转换后文件摘要 |
| Task | Benchmark 运行准备 | 用 `task_id`、`content_id`、`split` 关联任务。`public_input` 提供公开题面，`execution_input` 提供可选的执行环境引用 |
| 私有判分产物 | Benchmark 经 PreparationContext 写入 | 保存答案与来源；引用带路径和摘要，不放入公开题面 |
| conditions | Benchmark 运行准备 | 声明 grader/runtime 身份、指标、失败分以及执行和判分条件 |
| 评估记录与报告 | 评估层 | 保存实际执行、评分、失败及覆盖率；不是适配器内存对象的替代副本 |

源数据、切分与评分协议由各数据集维护。框架验证工件摘要和消费权限后，`Benchmark.create` 绑定评分资源。

## 4. 一次本地 HotpotQA Test 运行

用户在 Experiment 中声明 `benchmark.use: hotpotqa`、`benchmark.config.source: local` 和 Test 文件。路径相对配置来源解析，规划时固定输入摘要；数据发布前再次核对输入。HotpotQA 将原生 context 转成题面，将 answer 留在私有判分侧。

```mermaid
sequenceDiagram
    participant U as 实验入口
    participant D as HotpotQA 数据准备
    participant B as HotpotQA 适配器
    participant F as 框架准备与评估
    participant T as Target
    U->>D: 校验来源、切分并规划摘要
    U->>D: 准备数据集并核对原始输入摘要
    D-->>U: manifest 与转换后 JSONL
    F->>B: prepare(config, context)
    B->>B: 核验 manifest，分离题面与答案
    B-->>F: tasks、产物引用、conditions
    F->>T: 执行公开 Task
    T-->>F: 输出与执行事实
    F->>B: grade(task, result, timeout)
    B-->>F: scores 与判分产物引用
    F->>F: 按指标声明汇总并保存正式报告
```

这里的两个准备步骤可能分属不同运行阶段；完整运行的提交和恢复顺序由框架保证。已发布输入和已完成结果的复用不能通过重新读取用户原始文件来替代。相关调用链见[实验规划](../../../../corsi/application/experiment.py)、[实验执行](../../../../corsi/application/experiment_run.py)、[HotpotQA 准备与评分](../../../../corsi/adapters/benchmark/hotpotqa/benchmark.py)和[受管评估](../../../../corsi/kernel/evaluation/managed.py)。

## 5. 失败与边界

输入格式、重复成员、摘要或评分协议不一致时，在相应准备步骤报错；部分文件写入不代表准备已提交。判分时答案被修改、任务或输出身份不一致，参考答案型适配器报设施错误，不把它解释为普通答错。答错但成功判分则返回协议规定的分数。

Benchmark 声明指标单位、方向、聚合方式与失败分，评估层按固定计划校验完整性和可比性。重试与终止确认、Train/Validation/Test 的反馈可见性均由相邻模块约束；私有资源的声明不等同于操作系统级隔离保证。

## SWE-bench 工作区与双轨迹

SWE-bench 数据模块读取固定数据修订，或按配置文件解析本地清单路径并核对摘要。研究配方在 `examples/swebench/` 维护实例名单和切分。Benchmark 准备基础提交归档，在准备结果中声明 Git 工作区和 Git 补丁输出，并把每题的归档回执交给 `Task.execution_input`。Broker 只读挂载归档，Task 底座准备私有 checkout 并把工作目录交给所选 Harness。Target 将生成的补丁作为命名执行工件发布。Benchmark 读取该工件及私有评分材料，执行官方测量。离线策略按本次运行传入受管子进程，评分适配器将该策略传给官方评分进程。官方 Python 评分入口限制依赖下载的连接和读取时长，使准备失败可在评估预算内重试并复用原补丁。

官方评分器为每个补丁建立独立工作目录。依赖请求遇到临时 HTTP 失败时停止当前准备，避免漏装嵌套依赖。适配器结合依赖准备堆栈和实例日志判断能否重试，限定在已确认尚未启动实例的依赖获取失败，沿用该补丁和评分时限。

新实验生成数据清单时，使用固定版本的官方环境脚本生成器预先读取所选题目的评分依赖。它沿用官方的环境提交、候选路径顺序和 requirements 引入规则。可信工作区存储按固定 URL 保存并校验小文件响应，同一依赖可由多道题共享。已有的合法 checkout 可提供文件及文件不存在的证据。评分读取同一份缓存，`--offline` 阻止这类文件请求回退到外网。Docker 镜像和镜像内软件包的准备仍由官方评分器负责。

实验入口先准备 DSH Train 参考，再将同题已评分轨迹冻结到父运行的 Diagnose。Validation 和 Test 保持独立。组件演进可编辑已声明的提示词与 Skill。源码 AHE 的实验配方还将声明的 Python 子树加入编辑范围。对照组沿用相同题目、初始资源和运行预算。[SWE-bench 规约](../../specs/S-38-swebench.md)

源码 AHE 将完整诊断证据留在归档，逐题调试读取带原始轨迹的任务证据。Diagnose 为编辑器提供逐题分数、补丁摘要与摘录及有界动作序列。双轨迹组件和源码 AHE 共用同题配对证据，裁剪时成组保留可关联的调用和回执。双轨迹 AHE 优先为逐题诊断选中的样本保留更多动作细节。Optimize 根据原始索引定位动作，调试报告和归因上下文使用同一证据预算。


双轨迹源码 AHE 还按 DSH 的发行提交冻结参考文件。控制端从 Git 提交中取源码并保留来源和摘要，再用 DSH 已评分执行的发行记录校验匹配关系。Optimize 单独读取归档参考。Benchmark、JiuwenSwarm 候选快照和 Target 构建沿用各自的输入。

## 6. 契约与历史依据

| 文档 | 维护内容 |
| --- | --- |
| [S-24 接入与准备](../../specs/S-24-adapter-preparation.md) | 接入入口、准备接口、运行绑定及判分交接 |
| [S-29 用户问答数据](../../specs/S-29-local-qa-inputs.md) | 本地 QA 来源、成员、切分、评分绑定和失败条件 |
| [S-22 运行记录](../../specs/S-22-run-record-migration.md) | 新旧归档格式及读取入口 |

本设计承接旧[评估设计](../D-20261105-evaluation/design.md)中的 Benchmark 职责；评估引擎本身未在本轮迁移。旧实现记录的内容去向见上述 N，历史实施和验证结论保留原版本语义。

## 行为契约与经验

- [Benchmark 接入与准备规约](../../specs/S-24-adapter-preparation.md)
- [用户问答数据准备规约](../../specs/S-29-local-qa-inputs.md)


## 输入解释与旧运行兼容

JSONL 只按 LF/CRLF 分行，题面中的 U+2028 等字符属于字符串；准备输入与恢复产物必须使用一致边界。数据集名称相同不证明成员、顺序或评分协议相同，退役的 FlashRSI 固定题池不能自动替换为另一份本地题集。旧绑定按创建运行的版本恢复，报告可读不等于当前版本可继续执行；更换数据或评分需新配置、新运行。当前本地来源及兼容保证见 [S-29](../../specs/S-29-local-qa-inputs.md)。

## 交互式环境契约（interactive_env / env_artifacts）

有状态交互式 Benchmark（`appworld`、`alfworld`）与执行 Harness 通过 `corsi/contracts/environment.py`（`InteractiveEnvironment`、`EnvironmentHandle`、`ToolCallEndpoint`）解耦，不再注册专属 Harness 或 `Target` 子类：

- `execution.workspace`：`{"kind": "interactive_env", "provider": "<module>:<Class>", "config": {...}}`
- `execution.result`：`{"kind": "env_artifacts", "artifact_name": "<name>"}`
- `Task.execution_input`：`{"environment": {...}}`

环境子进程仅暴露 loopback HTTP `/call`（`execute_token`）与 `/finish`（`control_token`）两个通道；Agent 只通过桥接获得 `/call` 与工具 schema，无法触及控制口或私有评分数据。宿主 `LocalTarget` 托管 `from_execution -> start -> arun_task -> finish -> close` 生命周期，将 `execute_token` 纳入脱敏集合，并通过 `result_artifacts[artifact_name]` 发布环境产物（不发布 `answer`）；`ExecutionUncertain` 始终优先传播，阻止删除清理未确认的临时目录。

`appworld` 与 `alfworld` 均已迁移到该协议并配合 `backend: liteagent`、`resources: resources` 使用：

- **AppWorld**：环境实现位于 `corsi/adapters/benchmark/appworld/environment.py`（`AppWorldEnvironment`），子进程 `session.py` 提供 `/call`、`/execute` 与 `/finish`。Experiment 负责从本地题池按种子选择任务，Benchmark 将共享资源与单题数据库保存为公开执行包、隐藏测试保存为私有评分包；`grade()` 直接读取 `result_artifacts["appworld_state"]` 并核验身份后在独立进程中评分。
- **ALFWorld**：模拟器 `simulator.py`、子进程管理 `process.py` 与环境实现 `environment.py`（`ALFWorldEnvironment`）均位于 `corsi/adapters/benchmark/alfworld/`，不再反向依赖 `corsi.harness`。`grade()` 直接通过 `read_execution_artifact()` 读取 `alfworld_episode` 产物判分。

数据准备、参数和验证边界从[支持清单](../../../../docs/zh/reference/supported-components.md)查阅。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261109-0949-corsi-qa-benchmarks` | longyongliu | longyongliu@huawei.com |
| `B_20261126_1821_qa_jsonl_record_boundaries` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261126_1815_benchmark_dataset_layout` | zhangzhongteng | zhangzhongteng1@huawei.com |

## 配置型公共裁判

已有原生评分器继续直接接入；无原生检查的任务可使用configured Benchmark，冻结任务标准和证据选择后组合规则、LLM/VLM检查。论文复用common/judge中的调用与比较机制，领域量表保留在paper。详细协议见[S-39](../../specs/S-39-configured-judge.md)，实施选择与验证边界见[N-20261208-general-judge](../../notes/N-20261208-general-judge.md)。

函数级代码原生评估的接入契约见[HumanEval+ S-40](../../specs/S-40-humanevalplus-judge.md)；不改变评估引擎与版本提交职责。
