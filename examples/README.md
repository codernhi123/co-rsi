# 官方示例

从下表选择案例。每个案例目录包含运行配置和说明，初始材料随案例保存或由框架按固定版本准备。

| 案例 | 初始材料和运行结果 |
| --- | --- |
| [SearchQA Harness](searchqa_harness/README.md) | 选择 LiteAgent 或 JiuwenSwarm，在同组题池上比较初始与演进版本。 |
| [AIME Harness](aime_harness/README.md) | 用 LiteAgent 或 JiuwenSwarm 优化数学解题，再评估选中版本。 |
| [MBPP 单 Skill](mbpp_harness/README.md) | 生成 Python 函数，使用隔离的私有测试判分。 |
| [GPQA 单 Skill](gpqa_harness/README.md) | 科学选择题推理，Diamond 仅用于最终评测。 |
| [Hello World 自检](hello_world/README.md) | 用同一道 Test 题检查 Codex、DSH、Pi、Claude Code 或 JiuwenSwarm。 |
| [SWE-bench 双轨迹演进](swebench/README.md) | 用官方补丁评分器评估和演进 JiuwenSwarm 与 DSH 基线及双轨迹配方。 |
| [Swarm RSI 三角色团队](swarm_rsi/README.md) | 在 SWE-bench 上用定死 Planner / Editor / Reviewer 协议对照单智能体 smoke。 |
| [LiteAgent 与 JEV 联合演进](jev_model_rsi/README.md#liteagent-与-jev-联合演进) | 交替演进 LiteAgent 和 CPU JEV，核对三轮准入及最终 Test。 |
| [Artifact × Harness 协同演进](artifact_harness_coevolution/README.md) | 纯标准库日志聚合流水线，演示目标源码与指导手册交替协同演进及内置门控过滤。 |
| [ALFWorld](alfworld/README.md) | 在文本环境中完成家务任务，通过独立回放验证目标。 |
| [SpreadsheetBench](spreadsheetbench/README.md) | 在 Verified 400 上按指定工作簿区域评分。 |
| [Aider Polyglot](polyglot/README.md) | 在六种语言的编程练习上评测单个技能。 |
| [自定义题单](task-lists.md) | 为 ALFWorld、SpreadsheetBench 和 Polyglot 生成和复用训练、验证及测试题单。 |
| [论文修订](paper_refinement/README.md) | 修订 LaTeX 论文，查看编译检查、裁判结果和选中版本 |
| [CANNBench 生成指令优化](cannbench/README.md) | 演进 cannforge 的 brief，按算子切分评估生成工程的表现。 |
| [CANNBench 固定算子源码调优](cannbench/PRODUCT_TUNING.md) | 导入一个已有工程，根据同一算子的官方正确性与性能结果选择并导出源码。 |
| [六方向 Tetris](tetris_group/README.md) | 用[六角色种子](tetris_group/seed)运行群体演进，按排名和生存时长逐角色选择策略。 |
| [JEV 模型演进](jev_model_rsi/README.md) | 使用外部权重、题池和 GPU 运行 4B 模型演进。 |
| [τ³-bench](tau_bench/README.md) | 准备客服任务配置、初始提示词和领域技能。 |
| [合作厨房](kitchen_coop/README.md) | 在本地厨房任务中运行和评估协作策略。 |
| [坦克竞技场](tank_arena/README.md) | 运行本地对战并查看回放。 |
| [六人狼人杀](werewolf_arena/README.md) | 运行多 Harness 对局与优化。 |
| [统一游戏任务契约](games/README.md) | Tank、Tetris、Kitchen 与 Werewolf 的共享策略、固定种子与归档规范。 |

比较不同案例配置及核对结果的方法见[查看、恢复和比较已有运行](../docs/zh/how-to/operations/manage-runs.md#比较最终版本)。所有官方案例均通过 `corsi run/prepare/doctor --config <yaml>` 统一运行，无需声明 `schema_version`，并以 `target.kind`（`agent` 或 `workspace`）区分演化对象；通过 wheel 使用内置 benchmark 时，配置选择和单文件 YAML 示例见 [SearchQA 案例](searchqa_harness/README.md)。

## 维护案例

每个案例的 README 说明任务、输入与运行条件，给出可执行入口、结果位置和成功判据。平级入口直接按后端或用途命名；推荐配方之外的可选配置可放在 `variants/`。

运行时加载的初始候选保留在 `seed/`。多个变体可以引用同一起点，确有不同起点时才按材料组织 `seeds/<名称>/`。只在案例有专属实现时建立 `src/`，候选工程内部的源码保留原布局。根目录可保留用户直接调用的脚本。任务和知识资源由实际读取它们的案例或组件维护。

专项消融与历史实验条件由对应的[专项验收文档](../tests/acceptance/hybrid_coevolution/README.md)或案例说明维护，引用时注明具体版本的配置。运行归档、凭据、缓存和临时排错材料保存在用户工作区。

案例的 `task/` 保存运行时交给 Agent 的任务目标、角色指令和交付要求；框架读取的阶段绑定及可选参数可放在案例级 `config/`。领域知识正文放在 `knowledge/`，资源准备步骤写给运行案例的用户。需要用户填写的环境配置可提供 `*.example.yaml`，以占位值和环境变量名说明所需字段。
