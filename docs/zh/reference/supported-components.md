# 正式支持清单

按需要选择演进策略、任务评分和执行后端，再从对应配方或案例开始。以下列出支持项、用途、运行条件和使用入口。

RSI Lab 支持[独立浏览器入口](../../../apps/rsi_lab/README.md)与 [WorkSwarm 插件](../../../plugins/rsi-lab/README.md)。两端共享页面及业务 API，使用同一实验记录格式；同一工作区由一个 Lab 服务管理。独立助手使用本机 Codex CLI 的持久会话，实验运行后端仍按配方选择。

## 可用的 Harness

Target 执行被评估的候选，Worker 分析反馈或编辑候选。固定内核 Target 支持提示词、Skill 等外围资源演进；源码 Target 用于内核源码演进。

| Harness | Target | Worker | 源码 Target | 主要运行条件与入口 |
| --- | --- | --- | --- | --- |
| LiteAgent | `liteagent` | `liteagent` | — | Python 3.11–3.13、OpenAI 兼容模型服务；隔离执行需要 Docker 和 Broker。[SearchQA 案例](../../../examples/searchqa_harness/README.md) |
| AppWorld Agent | `appworld` | — | — | LiteAgent 交互循环、Linux/WSL、独立 AppWorld 环境；支持外层 Docker，每题使用独立宿主进程。[接入与验证范围](../../../examples/appworld/README.md) |
| JiuwenSwarm | `jiuwenswarm` | `jiuwenswarm` | `jiuwenswarm-source` | 后端使用 Linux x86_64、Python 3.12；按执行方式准备独立环境或容器。[环境与源码准备](../how-to/install.md#jiuwenswarm-源码与-worker) |
| Codex | `codex` | `codex` | `codex-source` | Broker、Linux Task 镜像及流式 Responses 服务；源码模式另需 Rust 构建环境。[源码准备](../how-to/install.md#codex-内核源码实验) |
| DeepSeek Harness RC | `dsh` | `dsh` | `dsh-source` | Broker、Messages 服务和对应运行镜像；源码模式另需 Node 构建环境。[配置入口](../how-to/install.md#dsh-内核源码实验) |
| Pi Coding Agent | `pi` | `pi` | `pi-source` | Broker、Chat Completions 服务和对应运行镜像；源码模式另需 Node 构建环境。[配置入口](../how-to/install.md#pi-内核源码实验) |
| Claude Code | `claude` | `claude` | — | Broker、Anthropic Messages 服务和对应运行镜像。[运行时选择](../../../examples/hello_world/README.md#选择运行时) |

## 可用的 Benchmark

Benchmark 负责准备任务和评分。选择时确认数据格式、评分协议及领域运行条件。

| Benchmark | 任务与评分 | 数据或运行要求 | 使用入口 |
| --- | --- | --- | --- |
| Hello World（`hello_world`） | 去除首尾空白后严格匹配 | 内置一道 Test 题 | [后端自检](../../../examples/hello_world/README.md) |
| SpreadsheetBench Verified 400（`spreadsheetbench`） | 工作簿指定区域全对率 | 本地 Docker，固定镜像和依赖 | [单 Skill TSI](../../../examples/spreadsheetbench/README.md) · [自定义题单](../../../examples/task-lists.md) |
| Aider Polyglot（`polyglot`） | 六语言练习，单提交测试通过率 | Docker 语言环境与 JiuwenSwarm Broker | [单 Skill TSI](../../../examples/polyglot/README.md) · [自定义题单](../../../examples/task-lists.md) |
| ALFWorld（`alfworld`） | 专用 Target 交互，TextWorld 独立重放 | 固定游戏包、独立 Python 环境 | [单 Skill TSI](../../../examples/alfworld/README.md) · [自定义题单](../../../examples/task-lists.md) |
| AppWorld（`appworld`） | 多轮代码操作应用，官方任务完成率与断言通过率 | `appworld==0.1.3.post1`、官方数据和专用 `appworld` Target；支持 Linux 与外层 Docker，执行状态由独立官方评分进程判分 | [AppWorld 案例](../../../examples/appworld/README.md) |
| SearchQA（`searchqa`） | `skillopt-hard-f1` 或 `text-em-f1` | `skillopt2000` 或符合格式的 JSONL | [SearchQA 案例](../../../examples/searchqa_harness/README.md) |
| `jev`（HarnessJevBench 和 DataJevBench） | 选择准确率、概率距离、接口有效率及延迟 | JEV choice 清单与对应模型 | [JEV Recipe](../../../examples/jev_model_rsi/README.md) |
| AIME（`aime`） | 数学题整数答案评分 | 固定 AIME 题池或对应缓存 | [AIME 案例](../../../examples/aime_harness/README.md) |
| HotpotQA（`hotpotqa`） | 多跳问答，答案 EM/F1 | HotpotQA JSONL | [实验配置](experiment-config.md) |
| SWE-bench（`swebench`） | 仓库修复，官方补丁评分 | Lite 固定实例、Verified 固定版本与本地划分，或带摘要的本地清单；Linux 与 Docker | [SWE-bench 配方](../../../examples/swebench/README.md) · [Verified 单 Skill](../../../examples/swebench/VERIFIED.md) |
| Terminal-Bench 2.0（`terminal_bench_2`） | 终端任务，按 Harbor 官方验证器的二值奖励评分 | 固定版本的任务清单、可信 Harbor 桥接程序，以及 Docker 或受支持的沙箱 | [单 Skill TSI](../../../examples/terminal_bench/README.md) |
| τ³-bench（`tau_bench`） | 多轮对话与工具调用（Airline、Retail、Telecom、Banking Knowledge），官方 `EvaluationType.ALL` 奖励评分 | 固定 Sierra v1.0.1 源码与数据、独立 Python 3.12 环境及专用 `TauTarget`；每题独立子进程执行与外部计量 | [τ³-bench 基础集](../../../examples/tau_bench/README.md) |
| MuSiQue（`musique`） | MuSiQue-Ans，答案别名最大 EM/F1 | MuSiQue-Ans JSONL | [实验配置](experiment-config.md) |
| Natural Questions（`nq`）、TriviaQA（`triviaqa`） | 上下文问答，文本 EM/F1 | MRQA v2 格式 JSONL | [实验配置](experiment-config.md) |
| CANNBench（`cannbench`，模式 `operator-split` 或 `fixed-operator`） | 官方编译、正确性和性能测量 | CANNBench 官方测量环境。阶段具名工具支持 Codex 和隔离 UID 下的 Pi | [CANNBench 案例](../../../examples/cannbench/README.md) |
| Paper（`paper`） | 分章节与全文 Judge | 冻结文稿、证据及 Judge 配置 | [论文案例](../../../examples/paper_refinement/README.md) |
| 合作厨房（`kitchen`） | 四席团队得分、完成度与故障数，选择 `team` 或 `self-play` | 合作厨房策略工作区 | [厨房案例](../../../examples/kitchen_coop/README.md) |
| 坦克竞技场（`tank`） | 局内名次、得分与策略故障数 | 坦克对战工作区 | [坦克案例](../../../examples/tank_arena/README.md) |
| 多角色 Tetris（`tetris`） | 局内名次和生存时长 | Tetris 对战工作区 | [Tetris 案例](../../../examples/tetris_group/README.md) |
| Werewolf（`werewolf`） | 双阵营平衡胜率 | Werewolf 对局和角色环境 | [Werewolf 案例](../../../examples/werewolf_arena/README.md) |

## 算法与通用编排

`meta_prompt_repair` 是可选的 Optimize 策略：消费外层 Meta Agent 经热修复提交的局部 prompt 提案，按文件摘要和唯一匹配保护生成候选，再由既有 Filter/Gate 判断。未收到提案时保持不变。[配置与限制](../how-to/meta-agent.md#局部-prompt-修复)

算法配方给出策略组合，运行配置选择对应的 Target、Scope、Benchmark 和 Worker。通用编排可组合所需阶段策略。

| 算法 | 用途 | 配方 |
| --- | --- | --- |
| GEPA | 结合训练反思和验证集 Pareto 选择演进指令 | [GEPA](../../../library/algorithms/gepa/recipe.yaml) |
| ACE | 从任务反馈更新可复用的 Playbook | [ACE](../../../library/algorithms/ace/recipe.yaml) |
| SkillOpt | 原版 patch 路径、cosine 编辑预算与跨 epoch 慢指导；快速更新严格准入，慢指导默认注入当前版本，交付验证最佳版本 | [SkillOpt 配置与协议](../../../library/algorithms/skillopt/README.md) |
| Evo-Harness | 按 batch 执行轨迹反思与两级技能（Topic + General）策展编译；支持 `offline` 验证选版与 `online` 流式更新 | [Evo-Harness 配置与协议](../../../library/algorithms/evo_harness/README.md) |
| EvoPrompt | 连接大语言模型与进化算法（GA / DE）的离散提示词种群优化，支持 Paraphrase 初始化与留出 Validation 选版 | [EvoPrompt 配置与协议](../../../library/algorithms/evoprompt/README.md) |
| AHE | 根据失败诊断修改 Harness，并作归因准入 | [AHE](../../../library/algorithms/ahe/recipe.yaml) |
| OPRO | 利用候选文本及训练成绩历史生成新候选 | [OPRO](../../../library/algorithms/opro/recipe.yaml) |
| RRSI | 组织候选提议、批评筛选和评分反馈 | [RRSI](../../../library/algorithms/rrsi/recipe.yaml) |
| DGM | 开放式 Archive 演化、分数×后代数加权采样与分层 Train 评估 | [DGM](../../../library/algorithms/dgm/recipe.yaml) |
| HyperAgents | 元认知自修改（Task + Meta 共演化）、动态 Top-k 中点父本采样与两级分层 Train 评估 | [HyperAgents](../../../library/algorithms/hyperagents/recipe.yaml) |
| Meta-Harness | 全历史经验文件系统（源码、分数、执行轨迹）、多候选 Pareto 前沿搜索与可选冒烟预筛 | [Meta-Harness](../../../library/algorithms/meta_harness/recipe.yaml) |
| Arbor | 持久假设树（IdeaTree）、第一性原理提案、自底向上洞见回传、停滞检测与 Held-out 验证合并门禁 | [Arbor 配置与协议](../../../library/algorithms/arbor/README.md) |
| ADAS | 代码空间 Meta Agent Search：不断增长的架构 Archive（95% Bootstrap CI）、多轮自我反思与报错/全零分调试反思闭环 | [ADAS 配置与协议](../../../library/algorithms/adas/README.md) |
| DarwinX | 自然选择种群演化、保旧扩新契约、反作弊/过拟合门禁、Reasoned Verifier 语义裁判、QD 专家归档与互补重组 | [DarwinX 配置与协议](../../../library/algorithms/darwinx/README.md) |
| ModularRSI | 对比轨迹分桶与记忆、受限 Scope 独立模块演进、两路 Rebase、三重验证门禁与跨模块集成 | [ModularRSI 配置与协议](../../../library/algorithms/modular_rsi/README.md) |
| AutoSaddler | 基于执行轨迹的离线小批次 Harness 优化、Capability→Steering 分阶段补丁调度、对比因果反思与 EvoDAG 多父本组合 | [AutoSaddler 配置与协议](../../../library/algorithms/autosaddler/README.md) |
| HGM（简化版） | 用分支证据采样扩展父本，异步分配单题二元 Train 评测 | [HGM 配方与约束](../../../library/algorithms/hgm/README.md) |

| 通用编排 | 用途 |
| --- | --- |
| `default` | 每轮生成并处理一个候选 |
| `multi_candidate` | 从同一父本生成多个候选，分别筛选与准入 |
| `evaluation` | 执行评估 |
| `artifact_group` | 组织群体产物的协同优化 |
| `tree_exploration` | 组织多父本的树形探索 |
| `composite` | 按 sequence、DAG 或 agent router 组织多个阶段，并应用各阶段 Scope |

可选阶段策略见[算子目录](operator-catalog.md)，编排参数见[编排器目录](orchestrator-catalog.md)。

## 官方案例与集成

案例提供任务材料和运行配置，具体准备步骤由对应指南维护。

| 案例或集成 | 用途 | 主要运行条件 | 使用入口 |
| --- | --- | --- | --- |
| JEV 模型演进 | 在 CPU 上验证模型训练、权重谱系和准入 | Python、回环网络 | [JEV 案例](../../../examples/jev_model_rsi/README.md) |
| LiteAgent 与 JEV 联合演进 | 验证 Harness、模型、Harness 三阶段交接与准入 | Docker、LiteAgent Task 镜像、CPU、宿主机回环网络 | [联合案例](../../../examples/jev_model_rsi/README.md#liteagent-与-jev-联合演进) |
| SearchQA Harness | 评测并演进 Harness | LiteAgent 或 JiuwenSwarm、模型服务、题库和 Docker | [SearchQA](../../../examples/searchqa_harness/README.md) |
| AIME Harness | 评测并演进数学解题 Harness | LiteAgent 或 JiuwenSwarm、模型服务、固定 AIME 题池和 Docker | [AIME](../../../examples/aime_harness/README.md) |
| 论文修订 | 根据证据修订论文并评审 | LaTeX 初稿、证据目录、TeX 容器、编辑模型和模型裁判 | [论文修订](../../../examples/paper_refinement/README.md) |
| CANNBench 算子 | 评测或演进 Ascend C 工程 | 算子工程、验证数据、Ascend 验证机及支持的编译环境；SSH 送评需相应依赖 | [CANNBench](../../../examples/cannbench/README.md) |
| 俄罗斯方块群体优化 | 六方向策略、固定留出种子和最佳版本回放 | Node、游戏运行镜像及优化模型 | [统一游戏任务](../how-to/games.md) |
| 坦克竞技场 | 四方向策略、私有练习与竞技排名 | Node、Linux UID/Landlock、游戏镜像及优化模型 | [坦克](../../../examples/tank_arena/README.md) |
| 合作厨房 | 四角色独立策略或四席共享策略、原生私有练习与合作得分 | Node、Linux UID/Landlock、游戏镜像及优化模型 | [合作厨房](../../../examples/kitchen_coop/README.md) |
| 狼人杀群体优化 | 优化多个玩家的 Harness | 对应后端、模型服务和案例运行环境 | [狼人杀](../../../examples/werewolf_arena/README.md) |
| 独立网页版 RSI Lab | 在浏览器配置、启动、比较和恢复实验 | Python 环境；执行实验另需 Docker 与案例资源，助手另需本机 Codex CLI | [网页入口](../how-to/run-in-browser.md) |
| WorkSwarm RSI Lab（可选） | 在页面配置、启动和恢复运行 | WorkSwarm、RSI Lab、项目源码、Docker 和所选案例环境 | [插件入口](../../../plugins/rsi-lab/README.md) |

各案例的配置与对照条件见[官方案例](../../../examples/README.md)，结果核对与配对比较见[评估与版本比较](../explanation/evaluation-and-comparison.md)。具体后端版本、平台和资源要求以所选配置及其使用指南为准。

## 轮间配置热修复

正式支持通过 `corsi hotfix` 调整运行中的算子、共享或按角色 Worker、轮次和资源上限。当前轮固定配置，下一轮应用修订；终态运行需另开运行。适用 default、multi_candidate、tree_exploration、artifact_group、GEPA、ACE、AHE、RRSI 和 OPRO，算法自身停止条件继续有效。详见[使用指南](../how-to/hotfix-run.md)。


模型 Recipe 可使用 `JevBatchServingTarget`、`HybridJevAgentTarget` 或 `LocalCausalChatTarget`。Trainer 通过模块和类名选择。便携 JEV 路径可在 CPU 上运行。LLaMA-Factory、verl 和真实模型的运行条件取决于训练器环境、基础权重和 GPU。 [模型演进入口](../../../examples/jev_model_rsi/README.md)
