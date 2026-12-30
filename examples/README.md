# 官方示例

从下表选择案例。所有案例均位于仓库 `examples/`。用 `corsi example list` 查看已登记的案例，用 `corsi example show` 查看详情，用 `corsi example fetch` 下载可分发的案例。也可在空目录执行 `corsi init --dir demo` 生成包含 `SearchQA smoke` 离线样本的最小独立工作区。

| 案例 | 说明 | 状态 |
| --- | --- | --- |
| [SearchQA Harness](searchqa/README.md) | 默认 Agent 自演进示例（`LiteAgent + GEPA`），使用离线微型 `smoke` 样本。 | GA (fetch) |
| [AIME Harness](aime/README.md) | 数学推理评估与演进示例。 | GA (fetch) |
| [MBPP Harness](mbpp/README.md) | Python 函数合成与私有容器测试，支持单 Skill 演进。 | Experimental |
| [GPQA Harness](gpqa/README.md) | 四选一科学问答（Diamond 留出测试），支持单 Skill 演进。 | Experimental |
| [Hello World 自检](hello_world/README.md) | 最小环境与模型连通性自检示例。 | GA (fetch) |
| [Workspace Quickstart](workspace_quickstart/README.md) | 纯 Python `workspace` 工程演进独立入门案例（零容器依赖）。 | GA (fetch) |
| [Artifact × Harness 协同演进](artifact_harness_coevolution/README.md) | 纯标准库日志聚合流水线，演示目标源码与指导手册交替协同演进及内置门控过滤。 | Experimental |
| [SWE-bench 双轨迹演进](swebench/README.md) | 用官方补丁评分器评估和演进 JiuwenSwarm 与 DSH 基线及双轨迹配方。 | Experimental |
| [Swarm RSI 三角色团队](swarm_rsi/README.md) | 在 SWE-bench 上对照单智能体、单会话三角色和原生固定团队。 | Experimental |
| [ALFWorld](alfworld/README.md) | 在文本环境中完成家务任务，通过独立回放验证目标。 | Experimental |
| [ScienceWorld](scienceworld/README.md) | 从仓库根目录按示例说明运行 LiteAgent，通过官方模拟器独立回放评分。暂不支持 `corsi example fetch`。 | Experimental |
| [SpreadsheetBench](spreadsheetbench/README.md) | 在 Verified 400 上按指定工作簿区域评分。 | Experimental |
| [Aider Polyglot](polyglot/README.md) | 在六种语言的编程练习上评测单个技能。 | Experimental |
| [自定义题单](task-lists.md) | 为 ALFWorld、SpreadsheetBench 和 Polyglot 生成和复用训练、验证及测试题单。 | Experimental |
| [τ³-bench](tau_bench/README.md) | 准备客服任务配置、初始提示词和领域技能。 | Experimental |
| [Harbor 多后端基准](harbor/README.md) | 通过 `SandboxAgentTarget` 与 `HarborBenchmark` 运行 Harbor 沙箱隔离评测任务。 | Experimental |
| [LiteAgent 与 JEV 联合演进](jev_model_rsi/README.md#liteagent-与-jev-联合演进) | 交替演进 LiteAgent 和 CPU JEV，核对三轮准入及最终 Test。 | Experimental |
| [论文修订](paper_refinement/README.md) | 修订 LaTeX 论文，查看编译检查、裁判结果和选中版本。 | Experimental |
| [CANNBench 生成指令优化](cannbench/README.md) | 演进 cannforge 的 brief，按算子切分评估生成工程的表现。 | Experimental |
| [CANNBench 固定算子源码调优](cannbench/PRODUCT_TUNING.md) | 导入一个已有工程，根据同一算子的官方正确性与性能结果选择并导出源码。 | Experimental |
| [六方向 Tetris](tetris_group/README.md) | 用[六角色种子](tetris_group/seed)运行群体演进，按排名和生存时长逐角色选择策略。 | Experimental |
| [JEV 模型演进](jev_model_rsi/README.md) | 使用外部权重、题池和 GPU 运行 4B 模型演进。 | Experimental |
| [合作厨房](kitchen_coop/README.md) | 在本地厨房任务中运行和评估协作策略。 | Experimental |
| [坦克竞技场](tank_arena/README.md) | 运行本地对战并查看回放。 | Experimental |
| [六人狼人杀](werewolf_arena/README.md) | 运行多 Harness 对局与优化。 | Experimental |
| [Java DeepAgent QA 演进](deep_agent_java_rsi/README.md) | 跨语言 Java DeepAgent 与 CO-RSI 评测及提示词/技能演进示例。 | Experimental |

比较不同案例配置及核对结果的方法见[查看、恢复和比较已有运行](../docs/zh/how-to/operations/manage-runs.md#比较最终版本)。所有官方案例均通过 `corsi run/prepare/doctor --config <yaml>` 统一运行，无需声明 `schema_version`，并以 `target.kind`（`agent` 或 `workspace`）区分演化对象；配置选择和单文件 YAML 示例见 [SearchQA 案例](searchqa/README.md)。

四类游戏的固定种子、练习和回放规则见[统一游戏任务指南](../docs/zh/how-to/configure/games.md)。

## 组件接入示例

以下目录提供可复用的实现、配置片段或独立评估命令。使用方式见各自的说明。

- [WebArena-Verified Shopping Admin 交互评估](webarena_verified/README.md)（[English](webarena_verified/README.en.md)，仅限指定的非 Hard 任务）
- [Mind2Web 离线逐步动作预测](mind2web/README.md)（仅使用官方 Train 自划开发和验证）
- [本地命令与外部 Target](target_bridge/README.md)
- [配置型裁判与准入规则](configured_judge/README.md)
- [WorkBuddy-Bench Office：评测、提示词演进、回放与奖励诊断](workbuddy_office/README.md) · [English](workbuddy_office/README.en.md)
- [HumanEval+ 代码裁判](humanevalplus_judge/README.md)
- [PPT-Eval 原生评估](ppteval/README.md)

## 维护案例

每个案例的 README 说明任务、输入与运行条件，给出可执行入口、结果位置和成功判据。平级入口直接按后端或用途命名；推荐配方之外的可选配置可放在 `variants/`。

运行时加载的初始候选保留在 `seed/`。多个变体可以引用同一起点，确有不同起点时才按材料组织 `seeds/<名称>/`。只在案例有专属实现时建立 `src/`，候选工程内部的源码保留原布局。根目录可保留用户直接调用的脚本。任务和知识资源由实际读取它们的案例或组件维护。

专项消融与历史实验条件由对应的[专项验收文档](../tests/acceptance/hybrid_coevolution/README.md)或案例说明维护，引用时注明具体版本的配置。运行归档、凭据、缓存和临时排错材料保存在用户工作区。

案例的 `task/` 保存运行时交给 Agent 的任务目标、角色指令和交付要求；框架读取的阶段绑定及可选参数可放在案例级 `config/`。领域知识正文放在 `knowledge/`，资源准备步骤写给运行案例的用户。需要用户填写的环境配置可提供 `*.example.yaml`，以占位值和环境变量名说明所需字段。
