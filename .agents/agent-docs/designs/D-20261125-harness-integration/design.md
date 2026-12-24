---
title: CO-RSI 官方 Harness 接入与内核源码演进设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261125-harness-integration
modules:
- harness-integration
files:
- corsi/harness/registry.py
- corsi/application/harness.py
- corsi/adapters/target/agent.py
- corsi/harness/transport/acp.py
- corsi/adapters/target/sandbox_agent.py
- corsi/adapters/shared/task_entry.py
- corsi/substrate/sandbox/git_workspace.py
- corsi/adapters/shared/task_workspace.py
- corsi/harness/jiuwenswarm/runtime/run_agent.py
- corsi/harness/node_source.py
sources:
- id: D-20261125-1040-official-harness-integration
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 516fe2c09ad0b396736ec7fa475cb8e735323bff
- id: D-20261106-1015-corsi-agent-integration
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 438cdcc541ded6f6102aa39874f7ed114b5ffee8
- id: D-20261117-1055-corsi-jiuwenswarm-benchmarks
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: a648bc468ba2d83578eafbad81c1a44656cd9f9b
- id: D-20261110-1623-corsi-multi-resource-evolution
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 1c2cd0c1cf535c3403a8458515ac6ddaa1853d0b
- id: F_20261115_1702_continuous-session-mutator
  author: yumotu
  author_email: 924602224@qq.com
  git_blob: 01dc68affd95d43b89b4cde41b4379f9badc6bd9
- id: F_20261125_1745_jiuwenswarm-harness-unification
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: caad6513700290c140af4aa851335bb900fef5a8
- id: F_20261125_1424_official_claude_harness
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 53d365fe88fdbe6a268997abe01dc8e6b944b824
- id: F_20261117_1111_jiuwenswarm-benchmarks
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: f639d20c5e8af89d4f39bf37e9ee8cbd58f80b74
- id: F_20261130_1232_harness-runtime-liteagent
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: b2370d0346b5c1dbb6056fb5a7bbaa8ae7a7baa9
- id: F_20261117_1252_corsi-flashrsi-miniagent-alignment
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: a47625c02fb38d4773d54d8b5b1be575a5b673b9
- id: F_20261125_1356_official_pi_harness
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 76419fc5f7b1cb7b687496c3b7b9cf7a62d28f8a
- id: F_20261126_1638_miniagent-baseagent
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 7b5b8faa7a23afca0a2b40bceda7dfa40d87e357
- id: F_20261125_1329_official_dsh_harness
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 6f97c88ee06e3c3b981e2d35e21e9e5908eb4133
- id: F_20261125_1040_official-codex-harness
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: efb5260159facd298f47cdb8793b05644c5721a0
- id: F_20261119_1946_managed-harness-environment
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 2f96c7eddc83a42ca285b9cbcb67d70165712ce2
- id: B_20261120_0922_jiuwen-run-storage
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 0367667808d7980f56ae83ddfe34ac7a01508aa3
- id: B_20261119_1607_codex-responses-review
  author: gxh_1995
  author_email: aldPqlD8pFlEMl6X.gxh_1995@noreply.gitcode.com
  git_blob: 1df9e312473225e4e7c3a0d9001e7b0bbe3bc841
- id: B_20261119_1000_harness-resource-category
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 409053687e0025973462ca1c24cc26c612f6365a
- id: B_20261124_1453_windows-harness-catalog
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: ba8583bf7a5d67cfac26bc351d104fe0102664d1
- id: B_20261125_1406_node_source_publication_recovery
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 7f6357c64e97a2b0295a35c6a67affef1351f02b
- id: B_20261119_1722_jiuwenswarm-stream-timeout
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: f954075e4e5bd2f08866ee1b85f971cb70ce1a15
- id: B_20261116_0939_continuous-session-recovery
  author: yumotu
  author_email: 924602224@qq.com
  git_blob: af4c82e97b20e86649bdf34793ef6d2276d119e2
---

# CO-RSI 官方 Harness 接入与内核源码演进设计

Harness 通过显式注册把已选候选资源交给指定后端执行。设计统一角色、资源与调用边界，并为能构建官方源码的后端提供独立 Target。现行字段、错误语义与兼容条件统一见 [S-15](../../specs/S-15-agent-components.md)。

## 设计目标与取舍

一次评估必须执行指定快照，编辑该快照的 Worker 可以独立选择。框架统一准备任务、派发与回收，后端负责将快照中的资源装配给上游。固定版适用于更改提示词、技能和插件；需要修改内核的后端提供独立源码 Target，以便冻结和核验构建产物。

## 1 角色与资源选择

普通后端注册固定内核 Target 和 Worker。固定 Target 加载快照中的外围资源。Worker 负责委派查询与编辑，提交前由框架独立核对实际文件差异。源码 Target 通过独立注册名显式选择，使用单独绑定的 Worker。Benchmark 始终持有题面和评分，编排及恢复仍由受管运行时负责。

| 文件 | 谁维护 | 用途 |
| --- | --- | --- |
| `resources.yaml` | 后端维护者 | 按类别定义资源上限。固定版与源码版共用，固定版选取适用类别。 |
| `components.yaml` | 实验准备入口 | 记录本次生效的候选类别和路径，供报告及迁移消费。 |
| `agent.yaml` | 使用该文件的后端候选 | 按后端规则选择资源，例如 LiteAgent 的 Prompt、Tool、Skill、Rail 和子 Agent。JiuwenSwarm 历史候选保留显式 Skill 选择。 |

同名类别下才能收窄路径。Recipe Scope 进一步区分可写、只读和不可见文件。框架以实际快照差异执行权限，Filter 用所选后端检查可见资源，完整候选再由后端校验。

### 1.1 Harness 接入目录

每个后端在注册表关联资源声明、初始候选和 Target runner。以下用 Codex 的目标目录说明代码归属，只列接入时需要定位的文件。

```text
corsi/
├── agents/
│   ├── registry.py               按公开名称绑定角色、资源与入口
│   └── codex/
│       ├── __init__.py           准备初始候选，校验后端资源
│       ├── resources.yaml        固定版与源码版共用的可修改范围
│       ├── seed/                 初始候选材料，如 AGENTS.md 和 config.toml
│       ├── runner.py             后端 Target 入口，使用本次选定的资源启动 Codex
│       ├── runtime/              随框架部署的后端运行代码，按需拆分
│       │   ├── assembly.py       装配候选资源、私有环境和 SDK 请求
│       │   └── run_agent.py      在受监督的子进程内调用 SDK
│       ├── upstream.json         Codex 所用官方发行的身份信息
│       └── source/               支持源码 Target 时使用
│           └── build.py          从选定的源码构建可执行产物
├── run/harness.py                准备实验资源与 Recipe
└── adapters/
    ├── targets/harness/dispatch.py  选择宿主或容器执行路径
    ├── workers/                     公共容器执行、会话和工作区管理
    └── shared/task_entry.py         容器内接收框架任务并准备输入
adapters/
├── targets/harness/codex.py         Codex Task 入口与角色解释
└── workers/codex.py                 Codex Worker 入口
```

例如评估修改过的 Codex 指令时，准备阶段用 `seed/AGENTS.md` 创建初始候选；评估阶段由框架展开选定快照，runner 从该快照装配 `AGENTS.md`。其他模块通过 runner 使用后端；`runtime/run_agent.py` 只负责 Codex 的 SDK 子进程。可选的 process 模块负责父进程的启动与监督。直接调用 SDK 或 CLI 的后端按自身启动方式组织文件。容器适配器解释 Target 与 Worker 操作，把候选资源、工作目录、工具限制及已核验的源码产物交给 runner。框架任务包及角色字段在适配器内消费，后端按收到的执行输入装配上游。[Harness 接入规范](../../../../corsi/harness/AGENTS.md)

## 2 准备、运行与回收

1. `corsi experiment prepare` 按注册项物化种子，验证组件路径并冻结 Scope、角色、环境和 Recipe。直接 Recipe 复用相同的 Target 和资源规则。
2. 评估器将快照编号和公开任务交给 `AgentTarget`。Target 展开快照并创建独立工作目录。公共 dispatch 选择宿主 runner 或 Broker；容器 Task 入口解码请求并准备资源，再交后端 runner 装配上游。
3. runner 消费选中的 Prompt、Skill、插件或源码产物并返回答案、轨迹、用量及错误。可信网关记录实际调用，Benchmark 给分。Worker 的工作区、任务入口和写回独立于 Target。
4. 恢复按冻结 Recipe、调用键、快照和产物身份复用事实。Task 与 Broker 负责截止时间、取消及资源回收。已登记产物缺失时停止恢复并要求找回原产物。

装配、执行与资源检查的入口分别见[配方准备](../../../../corsi/application/harness.py)、[注册表](../../../../corsi/harness/registry.py)、[统一 Agent Target](../../../../corsi/adapters/target/agent.py)、[沙箱 Agent Target](../../../../corsi/adapters/target/sandbox_agent.py)、[ACP 传输](../../../../corsi/harness/transport/acp.py)、[Task 入口](../../../../corsi/adapters/shared/task_entry.py)（旧版 `corsi/adapters/target/harness/dispatch.py` 已退役）。


### 仓库补丁任务

Benchmark 的执行条件声明 Git 工作区后，装配核对所选 Harness 的 `workspace_entry`。Broker 从可信存储只读挂载工件，Task 底座按逐题回执核对工件并准备私有 checkout，再调用该入口。入口装配候选资源、工作目录与后端工具策略，runner 返回执行终态及证据。Harness 通过注册的回调解释后端终态与重试证据，Broker 负责确认回收和可信网关证据，并记录通用终态。Task 底座按声明导出补丁，由 Target 发布命名输出工件，Benchmark 负责评分。[任务及兼容规约](../../specs/S-38-swebench.md)

## 3 六个后端必须保留的差异

| 固定注册名 | 候选与上游差异 | 源码 Target |
| --- | --- | --- |
| `liteagent` | 内置 BaseAgent 候选，隔离进程加载快照代码，Chat Completions。 | 候选 runtime 通过 `liteagent` 的 `benchmark-evolution` profile 开放，无独立源码注册。 |
| `codex` | 官方 SDK、独立 HOME、AGENTS.md、Skill 与本地市场插件，Responses。 | `codex-source` 使用 Rust Builder 产生原生可执行文件。 |
| `jiuwenswarm` | 可信 profile、指令与 Skill，Chat Completions SSE。Broker Worker 默认由镜像提供环境，可显式选择 process。 | `jiuwenswarm-source` 发布 Python 源码归档，绑定固定 Core 与依赖。 |
| `dsh` | 官方预编译发行、Cordis 插件与私有 DSH_HOME，Messages。 | `dsh-source` 离线 Node 构建并启动候选运行态。 |
| `pi` | 官方 CLI、显式扩展与私有 PI_CODING_AGENT_DIR，Chat Completions SSE。 | `pi-source` 离线 Node 构建，由固定 Node 启动候选 CLI。 |
| `claude` | 官方 SDK 和 CLI、私有配置目录，显式插件及 Skill，Messages。 | 源码选择在准备时拒绝，支持范围为官方发行。 |

### 3.1 LiteAgent 与 JiuwenSwarm 的资源加载

LiteAgent Target 在隔离进程中加载选定快照的工具、Rail 和子 Agent。Worker 使用自己的种子，在授权工作区编辑候选。这样可以分别更换被评估的 Agent 和负责修改它的 Worker。

JiuwenSwarm 由可信 profile 选择原生运行条件。候选 YAML 可以在资源上限内选择系统指令和原生 Skill。准备阶段冻结所选文件和 profile，执行时核对原生 SDK 实际收到的提示，保证被评分的配置与冻结配置一致。

SWE-bench 的 `swebench_resources` 仍走单 Agent `agent.work.normal` 与 Process CLI `--run-json`。`swebench_predefined_team` 在候选根目录放入冻结 `team.yaml`，要求 `team_mode: predefined`、`dispatch_mode: scheduled`、`bootstrap_mode: framework`，花名册固定为 Planner 领导、Editor 与 Reviewer。runner 把该花名册写入本次运行配置的 `modes.team`，并把各成员的 `enable_read_image_multimodal` 固定为关闭，避免团队路径在 auto 模式下发出读图探测；权限默认拒绝，只放行文件工具和冻结花名册所需的团队协作工具，并启动 `runtime/run_team.py`。该入口汇总用量时优先采用累计 `chat.usage_summary`，没有累计摘要时按每次 `chat.usage_metadata` 求和。该入口按请求里的 `max_turns` 统计 `chat.usage_metadata`，超过预算即以 `TURN_LIMIT_EXCEEDED` 结束，不把该上限交给上游 Leader 的 `max_iterations`。该入口把本题 git 工作区登记为 work 项目后创建 `team.work.normal` 会话并发送一轮查询，继续输出既有 JSONL。团队运行失败时把异常写入运行日志；协议保留交互拒绝、流未完成和步数超限的具体消息，未知异常只给出通用失败提示。默认 Process CLI 项目会丢掉聊天请求里的 `project_dir`，不登记则成员只能写团队工作区。演进只改共享提示词和修复 Skill；`team.yaml` 对 Worker 隐藏。任务策略仍声明 `workspace.mode: agent.work.normal`，团队路径由候选是否包含合法 `team.yaml` 决定。已有团队 `agent.yaml` 保持原工具声明；缺少该文件时按候选 Skill 目录补写后再绑定 Skill。`run_team.py` 在立即退出前再次核对模块来源，失败则以非零码结束。

### 3.2 源码构建与恢复

上游优先使用官方稳定发行。没有稳定标签时使用官方 RC，升级时建立新的冻结基线。四类源码由显式 `corsi agent setup` 准备固定上游和仓外环境。新候选使用 `codex/`、`jiuwenswarm/`、`dsh/` 或 `pi/`，保留上游相对路径、源码增删和可执行位，排除私有状态、依赖及构建缓存。源码和外围资源随同一快照选取。历史 `project/` 路径在读取边界兼容，历史仅含源码的候选继续使用对应外围种子。已声明 Prompt 但缺少外围文件的候选直接失败。构建键关联来源、环境及有效源码身份，Broker 核对发布回执并只读挂载，Task 再核对产物。Pi、DSH 及 JiuwenSwarm 的独立发布身份用于发现挂载产物及回执同时丢失。可核验的已有产物按后端规则补录相应身份或回执。


## 行为契约与经验

- [Agent 正式接入组件规约](../../specs/S-15-agent-components.md)
- [SWE-bench 评估与双轨迹规约](../../specs/S-38-swebench.md)
- [Jiuwen逐题冷启动的镜像运行缓存与历史Broker状态隔离](../../notes/N-20261124-jiuwen-image-import-cache.md)


## 恢复时的所有权与发布身份

Worker 按受管运行、阶段、算子绑定和作用域管理原生会话。启用会话后，算子每轮仍提交当前父本对应的任务，Worker 校验旧会话身份并刷新工作区。Broker 检查点绑定外层执行身份，归档中的执行结果决定下一轮是否保留该检查点。

源码 AHE 的工作区协议由宿主保存编辑状态，Worker 的只读 `ask` 只返回下一轮待执行的动作。算子可以沿用同一请求重新派发已确认的单次上游 HTTP 502，受管模型能力保存两次回执并独立计量。整个 Optimize 共用一次重发额度，确保编辑轮数、候选提交和阶段截止时间仍由原调用控制。

首次会话同步失败只有在派发前、目录所有权与设备号/inode 未变时才允许有限回收；未知非空目录或已经派发的会话不能自动清空重建。源码产物的发布身份独立于公开归档和回执保存，才能识别两者同时丢失或被替换，恢复应补回原文件而非静默重建。Jiuwen 的模型、首 Token 与空闲超时从当前运行预算派生，避免隐藏的常量上限早于公开时限；失败后没有 provider 用量仍保持未知。详见 [S-15](../../specs/S-15-agent-components.md) 与 [S-19](../../specs/S-19-agentic-mutator.md)。

## 相关经验

- [原生响应信封与正文语义的适配边界](../../notes/N-20261119-component-diagnosis-envelope.md)

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261125-1040-official-harness-integration` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261106-1015-corsi-agent-integration` | longyongliu | longyongliu@huawei.com |
| `D-20261117-1055-corsi-jiuwenswarm-benchmarks` | longyongliu | longyongliu@huawei.com |
| `D-20261110-1623-corsi-multi-resource-evolution` | longyongliu | longyongliu@huawei.com |
| `F_20261115_1702_continuous-session-mutator` | yumotu | 924602224@qq.com |
| `F_20261125_1745_jiuwenswarm-harness-unification` | longyongliu | longyongliu@huawei.com |
| `F_20261125_1424_official_claude_harness` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261117_1111_jiuwenswarm-benchmarks` | longyongliu | longyongliu@huawei.com |
| `F_20261130_1232_harness-runtime-liteagent` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261117_1252_corsi-flashrsi-miniagent-alignment` | longyongliu | longyongliu@huawei.com |
| `F_20261125_1356_official_pi_harness` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261126_1638_miniagent-baseagent` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261125_1329_official_dsh_harness` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261125_1040_official-codex-harness` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261119_1946_managed-harness-environment` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261120_0922_jiuwen-run-storage` | longyongliu | longyongliu@huawei.com |
| `B_20261119_1607_codex-responses-review` | gxh_1995 | aldPqlD8pFlEMl6X.gxh_1995@noreply.gitcode.com |
| `B_20261119_1000_harness-resource-category` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261124_1453_windows-harness-catalog` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261125_1406_node_source_publication_recovery` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261119_1722_jiuwenswarm-stream-timeout` | longyongliu | longyongliu@huawei.com |
| `B_20261116_0939_continuous-session-recovery` | yumotu | 924602224@qq.com |

## 本地与外部环境的 Target 模板

`corsi/adapters/target/base.py` 提供可选的 `SnapshotTarget` 基类，统一物化
子类选定的父本资源，并将准备后剩余的超时交给 `run_candidate`。子类负责本地执行
或外部桥接的调用、取消和终态确认；基类不提供远端停止证明或 OS 隔离。已有 Target
协议与六阶段接口不变。临时父本目录结束后清理，正式产物与远端恢复证据须先持久化。

本地与自定义桥接的接入示例见 `examples/target_bridge/README.md`。
`CannBenchProduct` 继承该基类，发布 `project/` 工程包并通过执行器完成服务器测量，
返回评分回执；配套 Benchmark 校验和接纳分数，避免重复评分。外部轨迹保持原始结构，只有经
Benchmark 明确投影的公开反馈才进入 Diagnose。旧配置绑定不变；已冻结运行不切换
实现身份，使用变更后的实现时新建运行。

本地执行子类 `corsi/adapters/target/command.py:LocalCommandTarget` 在候选目录内
通过共享 `ProcessRun` 启动命令，以标准输入交接题目 JSON，标准输出作为文本结果。
标准错误、输出与执行终态另存持久化工件；非零退出及已确认结束的超时保留失败状态，
清理未确认继续抛出 `ExecutionUncertain`。该子类不提供文件系统隔离或模型用量推断。
技能中的 `MinimalTarget` 保留为离线文件读取契约夹具，不代表本地执行实现。

## 原生执行子类与历史入口

公共 `Target` 定义准备配置、绑定运行和执行接口。`LocalTarget` 位于
`corsi/adapters/target/local.py`，承接原 `AgentTarget` 的完整实现，保留候选校验、
Harness 派发、模型与工具配置、宿主或 Broker 执行、用量校验、重试反馈和结果发布。
新生成的 Harness Recipe 默认绑定该类；`harness.agent.AgentTarget` 作为同一实现的
兼容入口，旧补丁点和派生类继续使用相同模块依赖。Local 表示原生流程，不限定必须
在宿主进程执行。原有配置仍可加载；冻结运行不自动切换实现身份。

`SnapshotTarget` 是带候选目录准备能力的桥接模板，CANN 工程交付和自定义外部环境
可继承它；`LocalCommandTarget` 是可选命令执行器，不承担原生 Harness 流程。
Broker 选择、Scope Filter 绑定和冻结迁移的 Target 比较同时识别新旧原生入口。

## 通用 `resources` Profile 与 `target.seed` 覆盖

为避免在公共 Harness 中增加 Benchmark 专属 Profile（如旧 `spreadsheetbench`、`polyglot`），实验级初始资源与可演进范围统一通过通用机制表达：

- **LiteAgent 通用 `resources` Profile**：允许宿主机模式演进 `prompt` 与 `skill`，不要求绑定容器镜像；与 JiuwenSwarm 的 `resources` Profile 保持一致，收窄范围由 Recipe `target.components` 声明。
- **`target.seed` 初始资源覆盖**：`target.kind: agent` 支持声明实验级 `seed` 目录（相对配置来源解析，不追加到 `sources` 列表）。准备阶段先经 `collect_seed_overlay()` 按当前 `profile` 上限（而非整个后端上限）校验路径安全性、拒绝符号链接/越界/保护路径覆盖及未注册 `seed_sync` 的后端，仅允许 `prompt`/`skill` 类别，并在 `plan_experiment()` 中冻结 `seed_checksums`；`apply_seed_overlay()` 核对摘要一致后覆盖到已物化的后端目录并调用 `Harness.seed_sync` 钩子同步配置（LiteAgent 与 JiuwenSwarm）。

## `LocalTarget` 托管交互式环境

`LocalTarget` 支持 `execution.workspace.kind == "interactive_env"` 且 `execution.result.kind == "env_artifacts"` 的宿主机执行（容器执行在 `load_experiment()` 与 `LocalTarget.validate_execution_spec()` 均显式拒绝）。它通过 `corsi/harness/liteagent/runtime/env_tools.py` 将 Benchmark 提供的 loopback `/call` 工具端点注入 LiteAgent 运行时的 `runtime_tools`（HTTP 400 返回给模型，连接失败/超时/非 200 抛出 `EnvironmentChannelError` 立即中止并返回致命 `EnvironmentInfrastructureError`），同时开启 `allow_no_final_text` 使真正耗尽轮次（`max_turns_reached`）在交互任务中正常收尾并交由 `env.finish()` 导出产物。

原专属 Harness `alfworld`、`appworld` 以及 `corsi/adapters/target/{alfworld,appworld}.py` 已移除；在 `corsi.harness.registry.harness()` 中继续引用旧名称会返回明确迁移错误，引导改用 `backend: liteagent` 与 `interactive_env` 协议。具体协议与评分职责见[Benchmark 设计](../D-20261105-benchmark-integration/design.md#交互式环境契约interactive_env--env_artifacts)。
