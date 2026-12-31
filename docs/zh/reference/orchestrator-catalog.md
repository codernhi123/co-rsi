# 内置编排器与算法目录

本页是 Co-RSI 内置编排器（`corsi.orchestration.orchestrator.BUILTINS` 共 32 项）与算法目录（`corsi/algorithm/` 共 25 项）的唯一权威清单。阶段算子注册名见[内置 Operator](operator-catalog.md)，Harness 与 Benchmark 选型见[正式支持清单](supported-components.md)。

## 通用编排器

| 注册名 | 类别 | 核心用途 | 源码 |
| --- | --- | --- | --- |
| `default` | 通用 | 每轮从父本单链生成并评估一个候选 | [default.py](../../../corsi/orchestration/orchestrator/default.py) |
| `multi_candidate` | 通用 | 共享一次诊断，并行生成多个候选并分别筛选与准入 | [multi_candidate.py](../../../corsi/orchestration/orchestrator/multi_candidate.py) |
| `evaluation` | 通用 | 仅执行评估，不发起演进修改 | [evaluation.py](../../../corsi/orchestration/orchestrator/evaluation.py) |
| `artifact_group` | 通用 | 组织群体产物的协同优化 | [artifact_group.py](../../../corsi/orchestration/orchestrator/artifact_group.py) |
| `tree_exploration` | 通用 | 组织多父本的演化树探索 | [tree_exploration.py](../../../corsi/orchestration/orchestrator/tree_exploration.py) |
| `composite` | 通用 | 按 sequence、DAG 或 agent router 组合多阶段并应用各阶段 Scope | [composite.py](../../../corsi/orchestration/orchestrator/composite.py) |
| `six_stage` | 通用 | 基于正交原语（`compute`/`edit`/`rollout`/`evaluate`/`retain`）与 `RunState` 的六阶段演进编排器 | [six_stage.py](../../../corsi/orchestration/orchestrator/six_stage.py) |
| `pipeline` | 兼容入口 | 旧 pipeline 配方的兼容入口（新运行使用平台执行） | [pipeline.py](../../../corsi/orchestration/orchestrator/pipeline.py) |

## 算法编排器

算法配方给出策略组合，运行配置选择对应的 Target、Scope、Benchmark 和 Worker。`population` 对应 `gepa` 算法目录。

| 注册名 | 算法 | 核心用途 | 配方与源码 |
| --- | --- | --- | --- |
| `ace` | ACE | 从任务反馈更新可复用的 Playbook | [配方](../../../corsi/algorithm/ace/recipe.yaml) · [源码](../../../corsi/algorithm/ace/orchestrator.py) |
| `adas` | ADAS | 代码空间 Meta Agent Search：架构 Archive（95% Bootstrap CI）、自我反思与报错调试闭环 | [说明](../../../corsi/algorithm/adas/README.md) · [源码](../../../corsi/algorithm/adas/orchestrator.py) |
| `ahe` | AHE | 根据失败诊断修改 Harness，并作归因准入 | [配方](../../../corsi/algorithm/ahe/recipe.yaml) · [源码](../../../corsi/algorithm/ahe/orchestrator.py) |
| `arbor` | Arbor | 持久假设树（IdeaTree）、自底向上洞见回传、停滞检测与 Held-out 验证合并门禁 | [说明](../../../corsi/algorithm/arbor/README.md) · [源码](../../../corsi/algorithm/arbor/orchestrator.py) |
| `autosaddler` | AutoSaddler | 基于轨迹的离线小批次 Harness 优化、Capability→Steering 补丁调度与 EvoDAG 组合 | [说明](../../../corsi/algorithm/autosaddler/README.md) · [源码](../../../corsi/algorithm/autosaddler/orchestrator.py) |
| `darwinx` | DarwinX | 种群演化、保旧扩新契约、反作弊门禁、语义裁判与 QD 专家归档重组 | [说明](../../../corsi/algorithm/darwinx/README.md) · [源码](../../../corsi/algorithm/darwinx/orchestrator.py) |
| `dgm` | DGM | 开放式 Archive 演化、分数×后代数加权采样与分层 Train 评估 | [配方](../../../corsi/algorithm/dgm/recipe.yaml) · [源码](../../../corsi/algorithm/dgm/orchestrator.py) |
| `dynamic_cheatsheet` | Dynamic Cheatsheet（离线累积） | 6 段式无标签 Curator、内联/独立速查表双模式、多轮精炼与可选 Validation 择优 | [说明](../../../corsi/algorithm/dynamic_cheatsheet/README.md) · [源码](../../../corsi/algorithm/dynamic_cheatsheet/orchestrator.py) |
| `evo_harness` | Evo-Harness | 按 batch 执行轨迹反思与两级技能策展，支持 `offline` 与 `online` 模式 | [说明](../../../corsi/algorithm/evo_harness/README.md) · [源码](../../../corsi/algorithm/evo_harness/orchestrator.py) |
| `evoprompt` | EvoPrompt | 连接 LLM 与 GA/DE 的离散提示词种群优化与留出 Validation 选版 | [说明](../../../corsi/algorithm/evoprompt/README.md) · [源码](../../../corsi/algorithm/evoprompt/orchestrator.py) |
| `harness2` | Harness² | 面向开放世界的两级递归 Harness 演进：无真值 Propose–Probe–Compose、匿名盲选与分域经验库反思 | [说明](../../../corsi/algorithm/harness2/README.md) · [源码](../../../corsi/algorithm/harness2/orchestrator.py) |
| `hgm` | HGM（简化版） | 用分支证据采样扩展父本，异步分配单题二元 Train 评测 | [说明](../../../corsi/algorithm/hgm/README.md) · [源码](../../../corsi/algorithm/hgm/orchestrator.py) |
| `hyperagents` | HyperAgents | 元认知自修改（Task + Meta 共演化）、Top-k 中点父本采样与两级分层 Train 评估 | [配方](../../../corsi/algorithm/hyperagents/recipe.yaml) · [源码](../../../corsi/algorithm/hyperagents/orchestrator.py) |
| `meta_harness` | Meta-Harness | 全历史经验文件系统、多候选 Pareto 前沿搜索与可选冒烟预筛 | [配方](../../../corsi/algorithm/meta_harness/recipe.yaml) · [源码](../../../corsi/algorithm/meta_harness/orchestrator.py) |
| `memevolve` | MemEvolve | 4 阶段记忆架构元演进（LiteAgent Python Memory Rail / 声明式兼容）、AST 校验修复与两阶段多目标锦标赛 | [说明](../../../corsi/algorithm/memevolve/README.md) · [源码](../../../corsi/algorithm/memevolve/orchestrator.py) |
| `miprov2` | MIPROv2 | Train Demo Bootstrap、Grounded 指令提议与内置多变量离散 TPE 联合贝叶斯搜索 | [说明](../../../corsi/algorithm/miprov2/README.md) · [源码](../../../corsi/algorithm/miprov2/orchestrator.py) |
| `modular_rsi` | ModularRSI | 对比轨迹分桶、受限 Scope 独立模块演进、两路 Rebase 与三重验证门禁 | [说明](../../../corsi/algorithm/modular_rsi/README.md) · [源码](../../../corsi/algorithm/modular_rsi/orchestrator.py) |
| `opro` | OPRO | 利用候选文本及训练成绩历史生成新候选 | [配方](../../../corsi/algorithm/opro/recipe.yaml) · [源码](../../../corsi/algorithm/opro/orchestrator.py) |
| `population` | GEPA | 结合训练反思和验证集 Pareto 选择演进指令 | [配方](../../../corsi/algorithm/gepa/recipe.yaml) · [源码](../../../corsi/algorithm/gepa/orchestrator.py) |
| `rrsi` | RRSI | 组织候选提议、批评筛选和评分反馈 | [配方](../../../corsi/algorithm/rrsi/recipe.yaml) · [源码](../../../corsi/algorithm/rrsi/orchestrator.py) |
| `skilladam` | SkillAdam | Stage 0 冷启动、方差驱动 EMA 编辑预算、多级容错 Diff 与 6 动作 Momentum 记忆追踪 | [说明](../../../corsi/algorithm/skilladam/README.md) · [源码](../../../corsi/algorithm/skilladam/orchestrator.py) |
| `skillopt` | SkillOpt | patch 路径、cosine 编辑预算与跨 epoch 慢指导，交付验证最佳版本 | [说明](../../../corsi/algorithm/skillopt/README.md) · [源码](../../../corsi/algorithm/skillopt/orchestrator.py) |
| `textgrad` | TextGrad | 两跳链式文本反向传播、批次梯度归约、带 Momentum/梯度记忆的 TGD 更新与 Validation Revert | [说明](../../../corsi/algorithm/textgrad/README.md) · [源码](../../../corsi/algorithm/textgrad/orchestrator.py) |
| `wallace` | Wallace | 用自适应训练评测搜索 Harness 编辑树，并在保留集上选版 | [说明](../../../corsi/algorithm/wallace/README.md) · [源码](../../../corsi/algorithm/wallace/orchestrator.py) |

注：`corsi/algorithm/model_harness_rsi/` 提供面向模型参数与 Harness 联合演进的专用算子集（`jev_slice_diagnoser`、`jev_prob_guard`、`jev_hook_live_guard`、`model_recipe_optimizer`、`model_rsi_retention_cost_gate`），不注册独立编排器；使用方式见[配置与运行模型参数演进](../how-to/configure/model-rsi.md)。
