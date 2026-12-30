# 正式支持清单

按需要选择演进策略、任务评分和执行后端，再从对应配方或案例开始。以下列出支持项、用途、运行条件和使用入口。

RSI Lab 支持[独立浏览器入口](../../../corsi/lab/README.md)与 [WorkSwarm 插件](../../../plugins/rsi-lab/README.md)。两端共享页面及业务 API，使用同一实验记录格式；同一工作区由一个 Lab 服务管理。独立助手通过进程内 `AcpPlannerDriver` 运行（默认内置 LiteAgent ACP 规划器，无需 openJiuwen，支持按需切换到外部 ACP 命令），实验运行后端仍按配方选择。

## 可用的 Harness

Target 执行被评估的候选，Worker 分析反馈或编辑候选。固定内核 Target 支持提示词、Skill 等外围资源演进；源码 Target 用于内核源码演进。

| Harness | Target | Worker | 源码 Target | 主要运行条件与入口 |
| --- | --- | --- | --- | --- |
| LiteAgent | `liteagent` | `liteagent` | — | Python 3.11–3.13、OpenAI 兼容模型服务；隔离执行需要 Docker 和 Broker。[SearchQA 案例](../../../examples/searchqa/README.md) |
| ALFWorld Agent | `alfworld` | — | — | 基于 LiteAgent 资源与 `alfworld_step` 工具，配合 `alfworld` Benchmark。[ALFWorld 案例](../../../examples/alfworld/README.md) |
| AppWorld Agent | `appworld` | — | — | LiteAgent 交互循环、Linux/WSL、独立 AppWorld 环境；支持外层 Docker，每题使用独立宿主进程。[接入与验证范围](../../../examples/appworld/README.md) |
| JiuwenSwarm | `jiuwenswarm` | `jiuwenswarm` | `jiuwenswarm-source` | 后端使用 Linux x86_64、Python 3.12；按执行方式准备独立环境或容器。[环境与源码准备](../how-to/setup/install.md#jiuwenswarm-源码与-worker) |
| Codex | `codex` | `codex` | `codex-source` | Broker、Linux Task 镜像及流式 Responses 服务；源码模式另需 Rust 构建环境。[源码准备](../how-to/setup/install.md#codex-内核源码实验) |
| DeepSeek Harness RC | `dsh` | `dsh` | `dsh-source` | Broker、Messages 服务和对应运行镜像；源码模式另需 Node 构建环境。[配置入口](../how-to/setup/install.md#dsh-内核源码实验) |
| Pi Coding Agent | `pi` | `pi` | `pi-source` | Broker、Chat Completions 服务和对应运行镜像；源码模式另需 Node 构建环境。[配置入口](../how-to/setup/install.md#pi-内核源码实验) |
| Claude Code | `claude` | `claude` | — | Broker、Anthropic Messages 服务和对应运行镜像。[Hello World 自检](../../../examples/hello_world/README.md) |
| Sandbox Agent | `sandbox_agent` | — | — | 在沙箱镜像中通过 `target.runtime.agent_argv` 执行自备 Agent 命令，交付工作区产物。[镜像与命令配置](../../../examples/workbuddy_office/README.md) |

## 可用的 Benchmark

Benchmark 负责准备任务和评分。选择时确认数据格式、评分协议及领域运行条件。

| Benchmark | 任务与评分 | 数据或运行要求 | 使用入口 |
| --- | --- | --- | --- |
| Hello World（`hello_world`） | 去除首尾空白后严格匹配 | 内置一道 Test 题 | [后端自检](../../../examples/hello_world/README.md) |
| Local Command（`local_command`） | 受限纯 Python 工作区单/多测例校验或命令评分 | 纯 Python 环境即可，无需容器 | [Workspace Quickstart](../../../examples/workspace_quickstart/README.md) |
| SpreadsheetBench Verified 400（`spreadsheetbench`） | 工作簿指定区域全对率 | 本地 Docker，固定镜像和依赖 | [单 Skill TSI](../../../examples/spreadsheetbench/README.md) · [自定义题单](../../../examples/task-lists.md) |
| Aider Polyglot（`polyglot`） | 六语言练习，单提交测试通过率 | Docker 语言环境与 JiuwenSwarm Broker | [单 Skill TSI](../../../examples/polyglot/README.md) · [自定义题单](../../../examples/task-lists.md) |
| ALFWorld（`alfworld`） | 专用 Target 交互，TextWorld 独立重放 | 固定游戏包、独立 Python 环境 | [单 Skill TSI](../../../examples/alfworld/README.md) · [自定义题单](../../../examples/task-lists.md) |
| WebArena-Verified（`webarena_verified`） | 通过交互环境操作 Shopping Admin，官方响应与 HAR 离线判分 | 已部署的专用站点、独立重置端点、Playwright 与独立评分环境 | [单站评估](../../../examples/webarena_verified/README.md) |
| ScienceWorld（`scienceworld`） | 多步科学实验，独立重放并汇总终局得分（0–100） | 独立 Python 环境、`scienceworld==1.2.3` 和内置 JVM | [LiteAgent 交互示例](../../../examples/scienceworld/README.md) |
| AppWorld（`appworld`） | 多轮代码操作应用，官方任务完成率与断言通过率 | `appworld==0.1.3.post1`、官方数据和专用 `appworld` Target；支持 Linux 与外层 Docker，执行状态由独立官方评分进程判分 | [AppWorld 案例](../../../examples/appworld/README.md) |
| Configured（`configured`） | 声明式规则/模型/多模态 Artifact 校验（`quality_lower_bound`、`coverage`、`judgment_ready`、`required_pass`） | 检查清单 JSON；含 `llm`/`vlm`/`agent` 检查时需配置裁判模型 | [Configured 实现](../../../corsi/adapters/benchmark/configured/benchmark.py) |
| Hybrid（`hybrid`） | 组合原生二值判卷与冻结 `configured` 检查（`effective_hybrid_progress`、`official_plus_progress`、`mechanism_purity`） | 原生 Benchmark 配置与冻结检查清单 JSON | [混合评分指南](../how-to/configure/hybrid-reward.md) |
| Harbor（`harbor`） | 两阶段隔离沙箱执行（`sandbox_image` + `sandbox_artifacts`）与离线 Stage B 验证器评分 | Harbor 任务包及 Docker 或受支持的 `SandboxBackend` | [Harbor 案例](../../../examples/harbor/README.md) |
| SearchQA（`searchqa`） | `skillopt-hard-f1` 或 `text-em-f1` | `skillopt2000` 或符合格式的 JSONL | [SearchQA 案例](../../../examples/searchqa/README.md) |
| `jev`（HarnessJevBench 和 DataJevBench） | 选择准确率、概率距离、接口有效率及延迟 | JEV choice 清单与对应模型 | [JEV Recipe](../../../examples/jev_model_rsi/README.md) |
| AIME（`aime`） | 数学题整数答案评分 | 固定 AIME 题池或对应缓存 | [AIME 案例](../../../examples/aime/README.md) |
| HotpotQA（`hotpotqa`） | 多跳问答，答案 EM/F1 | HotpotQA JSONL | [实验配置](experiment-config.md) |
| MBPP（`mbpp`） | Python 函数合成与私有测试 | 原始 MBPP 与本地 Docker 镜像 | [MBPP](../../../examples/mbpp/README.md) |
| MBPP+ | 冻结源码配对评测 | EvalPlus 0.3.1、Docker | [MBPP+](../../../examples/mbpp/README.md) |
| GPQA（`gpqa`） | 四选一科学问答（Diamond 留出测试） | 固定版本 GPQA 压缩包 | [GPQA](../../../examples/gpqa/README.md) |
| SWE-bench（`swebench`） | 仓库修复，官方补丁评分 | Lite 固定实例、Verified 固定版本与本地划分，或带摘要的本地清单；Linux 与 Docker | [SWE-bench 配方](../../../examples/swebench/README.md) · [Verified 单 Skill](../../../examples/swebench/VERIFIED.md) |
| Terminal-Bench 2.0（`terminal_bench_2`） | 终端任务，按 Harbor 官方验证器的二值奖励评分 | 固定版本的任务清单、可信 Harbor 桥接程序，以及 Docker 或受支持的沙箱 | [单 Skill TSI](../../../examples/terminal_bench/README.md) |
| τ³-bench（`tau_bench`） | 多轮对话与工具调用（Airline、Retail、Telecom、Banking Knowledge），官方 `EvaluationType.ALL` 奖励评分 | 固定 Sierra v1.0.1 源码与数据、独立 Python 3.12 环境及专用 `TauTarget`；每题独立子进程执行与外部计量 | [τ³-bench 基础集](../../../examples/tau_bench/README.md) |
| MuSiQue（`musique`） | MuSiQue-Ans，答案别名最大 EM/F1 | MuSiQue-Ans JSONL | [实验配置](experiment-config.md) |
| Natural Questions（`nq`）、TriviaQA（`triviaqa`） | 上下文问答，文本 EM/F1 | MRQA v2 格式 JSONL | [实验配置](experiment-config.md) |
| CANNBench（`cannbench`，模式 `operator-split` 或 `fixed-operator`） | 官方编译、正确性和性能测量 | CANNBench 官方测量环境。阶段具名工具支持 Codex 和隔离 UID 下的 Pi | [CANNBench 案例](../../../examples/cannbench/README.md) |
| Paper（`paper`） | 分章节与全文 Judge | 冻结文稿、证据及 Judge 配置 | [论文案例](../../../examples/paper_refinement/README.md) |
| WorkBuddy-Bench Office（`workbuddy_office`） | 默认 `composite` 综合评分；`variant: rule` 仅执行规则。支持全量 50 题或 `eval50` 下用 `task_ids` 选题 | Docker；综合评分另需独立 Python 环境和模型端点 | [评测、演进与回放](../../../examples/workbuddy_office/README.md) |
| PersonaMem-v2（`personamem`） | 16 轮 BM25 对话历史检索与阅读门控四选一个性化记忆评测（`reward`） | PersonaMem-v2 JSON 数据集与 `PersonaMemTarget` 工作区（`policy.md`） | [PersonaMem 实现](../../../corsi/adapters/benchmark/personamem/benchmark.py) |
| 合作厨房（`kitchen`） | 四席团队得分、完成度与故障数，选择 `team` 或 `self-play` | 合作厨房策略工作区 | [厨房案例](../../../examples/kitchen_coop/README.md) |
| 坦克竞技场（`tank`） | 局内名次、得分与策略故障数 | 坦克对战工作区 | [坦克案例](../../../examples/tank_arena/README.md) |
| 多角色 Tetris（`tetris`） | 局内名次和生存时长 | Tetris 对战工作区 | [Tetris 案例](../../../examples/tetris_group/README.md) |
| Werewolf（`werewolf`） | 双阵营平衡胜率 | Werewolf 对局和角色环境 | [Werewolf 案例](../../../examples/werewolf_arena/README.md) |

## 特性与扩展支持矩阵

内置编排器与算法目录（31 个编排器 / 24 个算法目录）统一维护在[内置编排器与算法目录](orchestrator-catalog.md)；94 个阶段算子注册名统一维护在[内置 Operator](operator-catalog.md)；框架、算法与后端兼容级别见[三维支持矩阵](support-matrix.md)。以下仅列出跨组件的能力支持范围。

| 能力 | 支持范围与说明 | 入口 |
| --- | --- | --- |
| 判卷先验自奖励与三模式混合评分（`reward`） | 将原生二值 Benchmark 一键展开为 `official`、`self`（`configured`）或 `hybrid` 评测，并绑定 `hybrid_coplay_diagnose` 与 `hybrid_coplay_gate` | [混合评分指南](../how-to/configure/hybrid-reward.md) |
| 轮间配置热修复（`corsi hotfix`） | 调整下一轮算子、共享/按角色 Worker、轮次和资源上限；支持 `default`、`multi_candidate`、`tree_exploration`、`artifact_group`、GEPA、ACE、AHE、RRSI 与 OPRO | [热修复指南](../how-to/operations/hotfix-config.md) |
| 局部 Prompt 修复（`meta_prompt_repair`） | 可选 Optimize 策略，消费 Meta Agent 热修复提案并受文件摘要与唯一匹配保护 | [Meta Agent 指南](../how-to/operations/monitor-with-meta-agent.md#局部-prompt-修复) |
| 模型参数演进（Model RSI） | 支持 `JevBatchServingTarget`、`HybridJevAgentTarget`、`LocalCausalChatTarget`；Trainer 按模块和类名选择，便携 JEV 路径可 CPU 运行 | [Model RSI 指南](../how-to/configure/model-rsi.md) |

## 官方案例与集成

案例提供任务材料和运行配置，具体准备步骤由对应指南维护。

| 案例或集成 | 用途 | 主要运行条件 | 使用入口 |
| --- | --- | --- | --- |
| JEV 模型演进 | 在 CPU 上验证模型训练、权重谱系和准入 | Python、回环网络 | [JEV 案例](../../../examples/jev_model_rsi/README.md) |
| LiteAgent 与 JEV 联合演进 | 验证 Harness、模型、Harness 三阶段交接与准入 | Docker、LiteAgent Task 镜像、CPU、宿主机回环网络 | [联合案例](../../../examples/jev_model_rsi/README.md#liteagent-与-jev-联合演进) |
| SearchQA Harness | 评测并演进 Harness | LiteAgent 或 JiuwenSwarm、模型服务、题库和 Docker | [SearchQA](../../../examples/searchqa/README.md) |
| AIME Harness | 评测并演进数学解题 Harness | LiteAgent 或 JiuwenSwarm、模型服务、固定 AIME 题池和 Docker | [AIME](../../../examples/aime/README.md) |
| MBPP Harness | Python 函数合成与私有测试 | LiteAgent、模型服务与 Docker | [MBPP](../../../examples/mbpp/README.md) |
| GPQA Harness | 四选一科学问答（Diamond 留出测试） | LiteAgent、模型服务与 Docker | [GPQA](../../../examples/gpqa/README.md) |
| 论文修订 | 根据证据修订论文并评审 | LaTeX 初稿、证据目录、TeX 容器、编辑模型和模型裁判 | [论文修订](../../../examples/paper_refinement/README.md) |
| CANNBench 算子 | 评测或演进 Ascend C 工程 | 算子工程、验证数据、Ascend 验证机及支持的编译环境；SSH 送评需相应依赖 | [CANNBench](../../../examples/cannbench/README.md) |
| 俄罗斯方块群体优化 | 六方向策略、固定留出种子和最佳版本回放 | Node、游戏运行镜像及优化模型 | [统一游戏任务](../how-to/configure/games.md) |
| 坦克竞技场 | 四方向策略、私有练习与竞技排名 | Node、Linux UID/Landlock、游戏镜像及优化模型 | [坦克](../../../examples/tank_arena/README.md) |
| 合作厨房 | 四角色独立策略或四席共享策略、原生私有练习与合作得分 | Node、Linux UID/Landlock、游戏镜像及优化模型 | [合作厨房](../../../examples/kitchen_coop/README.md) |
| 狼人杀群体优化 | 优化多个玩家的 Harness | 对应后端、模型服务和案例运行环境 | [狼人杀](../../../examples/werewolf_arena/README.md) |
| 独立网页版 RSI Lab | 在浏览器配置、启动、比较和恢复实验 | Python 环境；执行实验另需 Docker 与案例资源，助手另需本机 Codex CLI | [网页入口](../how-to/setup/run-in-browser.md) |
| WorkSwarm RSI Lab（可选） | 在页面配置、启动和恢复运行 | WorkSwarm、RSI Lab、项目源码、Docker 和所选案例环境 | [插件入口](../../../plugins/rsi-lab/README.md) |

各案例的配置与对照条件见[官方案例](../../../examples/README.md)，结果核对与配对比较见[评估与版本比较](../explanation/evaluation-and-comparison.md)。具体后端版本、平台和资源要求以所选配置及其使用指南为准。
