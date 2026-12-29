# ModularRSI

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*ModularRSI: Modular and Generalizable Recursive Harness Self-Improvement*（Siwei Wu, Jincheng Ren, Yizhi Li, ..., Chenghua Lin, 2026, [arXiv:2609.14857v1](https://arxiv.org/abs/2609.14857)）
- **参考代码仓库**：[IQuestLab/ModularRSI](https://github.com/IQuestLab/ModularRSI)
- **参考版本**：commit `ed1e545bc60f050b404474e51ee18021777a0e23`
- **核心参考文件**：
  - `src/harbor/agents/terminus_2_modular/self_evo/phase0.py` 与 `online_evo.py`（Phase0 对比两路主循环、K-roll 采样、反思窗口、门禁修复与跨轮回滚）
  - `src/harbor/agents/terminus_2_modular/self_evo/router.py`（6 路由桶分类、`RouterLedger` 冷却与尝试窗口续期）
  - `src/harbor/agents/terminus_2_modular/self_evo/routing.py`、`backlog.py`、`proposals.py`、`clustering.py`、`evidence_pass.py`（发现落库、`incumbent`/`novelty`/`out_of_scope` 路由、成对同干预去重聚类与提案状态机）
  - `src/harbor/agents/terminus_2_modular/self_evo/portfolio.py`、`two_lane.py`、`dual_implement.py`、`promotion.py`、`rebase.py`（双路投资组合选择、盲隔离实现、Second Implementer 重试、无冲突 Rebase 与门禁复用规则）
  - `src/harbor/agents/terminus_2_modular/self_evo/review_verdict.py`、`smoke_tests.py`、`confirm.py`、`editor_memory.py`（无奖励 Diff Review 熔断器、静态程序检查、跨 epoch 配对退化回滚与防震荡演进记忆）
  - `src/harbor/agents/terminus_2_modular/self_evo/trajectory_analysis.py`（对比分析与效率分析提示词、`<contrast_finding>` 容错解析、无奖励审查指令与修复提示词）

### 算法原理与核心流程

ModularRSI 面向**可泛化的 Agent Harness 递归自我演进（Harness RSI）**，通过「对比轨迹分析 + 模块隔离演进 + 三重验证门禁 + 跨模块集成」解决粗粒度任务奖励下的信用分配与模块间耦合干扰问题：

```text
INIT: 评估初始基线 root (可选 Validation 基线)，按 scope.modules 将 Harness 拆分为 M 个功能模块
  │
  ▼ STAGE A: 独立模块演进（每个模块 m 从同一基线 root 在受限 ScopeGuard 下独立演进 E 个 epoch）
    对每个 epoch 的每个 batch (大小 B)：
    1. K-ROLL 采样     : 对当前模块快照执行 K 次同题 Train 采样（默认 K=3），记录轨迹并做配对退化回滚检查（Confirm/Rollback）
    2. 分桶与轨迹记忆  : 划分为 all_pass_efficient / all_pass_wasteful / mixed / fixable_fail / stuck_fail / infra_only；
                         all-fail 的 fixable_fail 优先从 Trajectory Memory 匹配历史成功轨迹做对比，耗尽题进入 cooldown 并到期续期
    3. 对比/效率诊断   : 对 mixed / fixable_fail 运行反事实对比诊断，对 all_pass_wasteful 运行安全效率诊断（<contrast_finding>）
    4. 路由与成对聚类  : 将可修 culprit 发现路由为 incumbent(modify/replace) / novelty(add) / out_of_scope，成对语义去重并汇总多题投票
    5. 双路隔离实现    : Portfolio 从 incumbent / novelty 各选至多 1 个提案（max_lanes <= 2），在模块窄化 Scope 下独立生成候选
    6. 三重验证门禁    :
       - Gate 1 Program Check + Filter : AST 语法/自属性审计、JSON/YAML 校验、非空与 resource_guard（失败可触发 max_gate_repairs 修复）
       - Gate 2 Reward-Blind Diff Review : 剥离所有奖励/分数，仅基于 Diff + 意图 + 无奖励轨迹审查有效性与过拟合；
                                           reject_class=implementation 触发 Second Implementer 重建（max_impl_retries 后转 taboo）
       - Gate 3 Execution Validation  : 从当前 Train batch 随机抽样 execution_val_samples(默认 2) 题执行验证无代码崩溃（失败可触发修复）
    7. 晋升与 Rebase   : 单路通过直接晋升；双路均通过则先晋升主路、将次路无冲突 Rebase 到新头节点（Diff 不变可复用 Diff Review，重跑树级门禁）
    8. Function Merge  : 模块演进结束后（或按间隔）审计并合并冗余逻辑，保留全部已验证能力
  │
  ▼ STAGE B: 跨模块集成（当独立演进模块数 M > 1 且 enable_cross_module_integration=true）
    将各模块独立演进的验证改动合入统一快照，在 Train 上运行 integration_epochs 轮冲突诊断与最小化协同修复（不新增额外能力），经三重门禁后保留
  │
  ▼ FINALIZE: 在完整 Validation 上评测候选前沿（基线 / 模块快照 / 集成快照），严守 S-05 隔离契约发布最优版本
```

- **适用场景**：由提示词、技能、工具脚本、执行循环代码与配置组成的多模块 Agent Harness 演进（如通用问答/搜索代理、终端交互代理、软件工程仓库修复代理），尤其适合单轮单轨迹噪声大、整库同时改写容易相互干扰的场景。
- **成本与调用量估算**（记独立演进模块数 $M$、每模块轮数 $E = \text{epochs}$、每 epoch 批次数 $W = \lceil N_{\text{train}} / B \rceil$、总反思窗口数 $T = M \cdot E \cdot W$、每题采样次数 $K = \text{k\_rollouts}$、每窗口触发诊断题数 $D \le B$、活跃 lane 数 $L \le \text{max\_lanes}$、执行验证抽样题数 $S_{\text{ev}} = \text{execution\_val\_samples}$、集成批次数 $W_{\text{int}} = \text{integration\_epochs} \cdot W$）：
  - **Target 任务评估次数**：
    - 初始基线 Validation：$N_{\text{val}}$（当 `validate_on_val=true`）；
    - 模块演进 K-roll：$T \times B \times K$（当 `evaluation.repetitions >= K` 时自动复用单次多重复评测，避免重复下发）；
    - 执行验证门禁：约 $T \times L \times S_{\text{ev}}$（含次路 Rebase 重验与门禁修复重验）；
    - 跨模块集成与最终 Validation：$W_{\text{int}} \times B \times K + (M + 1) \times N_{\text{val}}$（多模块合入优先复用 Stage A 已记录的 `root` Train 报告，若缺失则补一次 `ref-train`；当 $M=1$ 时无集成阶段，$W_{\text{int}}=0$ 且最终 Validation 最多 $2 \times N_{\text{val}}$；Sealed Test 审计另计）。
  - **Worker 模型调用次数**：
    - 每反思窗口约 $D$ 次对比/效率诊断 + $\le D$ 次路由 + 少量成对聚类比较 + $L$ 次编辑实现 + $L$ 次无奖励 Diff Review（失败修复或 Second Implementer 另计）；
    - 每个模块至多 `1` 次 Function Merge 审计与合并；跨模块集成每批 `1` 次冲突分析 + 至多 `1` 次协同修复。

### 演进对象（RSI 重点）

- **演进对象**：**按功能模块划分的多组件 Agent Harness 工件**（对应论文将 Terminus-2 拆分为 `agent_loop`、`observation`、`tools`、`context_mgmt`、`verification` 五个模块）。在 CO-RSI 中通过 `scope.modules` 声明各功能模块及其受管路径集合（支持 `prompt`、`skill`、`tool`、`code`、`config` 与子树通配符），每个模块在独立阶段通过 `narrow_scope_spec` 自动将本模块限定为 `editable`、其余模块降级为 `readonly`，在跨模块集成阶段再放开全部声明模块进行协同修复。
- **CO-RSI 角色映射**：
  - `Scope`：`scope_limit: {editable: any, readonly: any}`（多组件、允许子树通配符），编排器自动为每个模块派生 `narrow_scope_spec` 并传给 `runtime.edit(..., scope_override=...)`，由底座 `ScopeGuard` 结构性保证单模块演进绝不越界写其他模块；
  - `Target`：冻结任务环境与评分器，在 Train 上执行 K-roll 采样与 Execution Validation，在 Validation 上仅用于最终选版标量分（严守 S-05）；
  - `Worker`：对比诊断由 `diagnose/modular_rsi_diagnoser` 承载，其余分析拆分为六个扩展只读角色：`efficiency_analyzer/modular_rsi_efficiency_analyzer`、`module_router/modular_rsi_module_router`、`proposal_clusterer/modular_rsi_proposal_clusterer`、`diff_reviewer/modular_rsi_diff_reviewer`、`integration_analyzer/modular_rsi_integration_analyzer`、`merge_analyzer/modular_rsi_merge_analyzer`；代码与文本修改及确定性无冲突 Rebase/跨模块合入由 `modular_rsi_editor` 承载。

## 使用

### 接入方式

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`orchestrator.preset: modular_rsi`，并通过 `scope.modules` 声明功能模块映射（例如基于 [searchqa/recipe.yaml](../../examples/searchqa/recipe.yaml) 组合四模块映射与 `target.runtime.trusted_model_gateway: true`）。
- **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: modular_rsi`、`diagnose: modular_rsi_diagnoser`、六个扩展只读角色（`efficiency_analyzer: modular_rsi_efficiency_analyzer`、`module_router: modular_rsi_module_router`、`proposal_clusterer: modular_rsi_proposal_clusterer`、`diff_reviewer: modular_rsi_diff_reviewer`、`integration_analyzer: modular_rsi_integration_analyzer`、`merge_analyzer: modular_rsi_merge_analyzer`）、`optimize: modular_rsi_editor` 与 `filter: resource_guard`；如在 Terminal-Bench 2.0（`terminal_bench_2`）或 SWE-bench（`swebench`）上使用，请按对应适配指南准备 Harbor 桥接或 Linux/Docker 环境，并在 `scope.modules`（或 `orchestrator.config.modules`）中映射对应可编辑模块文件。

### 前置约束

1. **数据切分约束**：
   - `Train` 必须非空；当 `validate_on_val: true`（默认）时 `Validation` 也必须非空（仅在最终选版阶段消费汇总标量分，绝不将 Val 逐题轨迹或奖励送入任何 Worker）；
   - `Test` 严格密封，仅在运行结束时由 `--audit-final` 执行。
2. **Worker 能力要求**：
   - `modular_rsi_diagnoser`、六个拆分只读分析角色与 `modular_rsi_editor` 仅依赖 OpenAI 兼容文本模型 Worker，跨 Windows/Linux 开箱运行；
   - 当 `max_lanes: 2`（默认双路并发）时，`loop.scheduling.quotas.search.frontier` 与 `loop.scheduling.quotas.compute.slots` 均须 $\ge 2$。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集（如 SearchQA、AIME、Terminal-Bench 2.0 或 SWE-bench）测试时，注意该算法属于**多模块 Harness 演进算法**，必须通过 `scope.modules`（必填非空，允许受控子树通配符）显式声明允许优化的模块及文件路径（`prompt`、`skill`、`tool`、`code` 或 `config`）；
   - 若仅复现官方 `scripts/evolve.sh --locked-module <m>` 单模块模式，可设置 `orchestrator.config.locked_module: <module_name>`；
   - 修改 `prompts/`、`skills/` 之外的可执行代码或配置路径（如 `tools/shell.py`、`runtime/agent.py`、`agent.yaml`）时，必须启用 `target.runtime.trusted_model_gateway: true`。

### 常用命令

准备好 `.venv`、数据与模型环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`）后执行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
# 1. 静态组件与配置自检（不发模型请求）
corsi doctor --config searchqa-modular-rsi.yaml --components

# 2. 启动演进并在结束时执行 Sealed Test 最终审计
corsi run --config searchqa-modular-rsi.yaml --output local_runs/searchqa/modular-rsi --audit-final

# 3. 断点续跑（复用已提交的 K-roll 评测、诊断、审查与计量）
corsi run --resume --output local_runs/searchqa/modular-rsi --audit-final

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/modular-rsi --format json
```

### 成功与正常淘汰判定

- 正常运行结束时，`reason` 为 `modular_evolution_completed`、`attempt_limit`、`evaluation_only`、`deadline` 或 `budget_exhausted`，`selected_version` 非空且指向经保留（并在 `validate_on_val: true` 时具备完整 Validation 评估）的最优快照。
- 单条 lane 因 `no_change`、Program Check / `action_gate` / `resource_guard` 拒绝、无奖励 Diff Review 拒绝（`proposal` 直接关闭，`implementation` 触发有界 Second Implementer 重建，超过 `max_impl_retries` 转 `taboo`）、Execution Validation 崩溃且修复耗尽、双路 Rebase 冲突或被主路吸收、以及跨 epoch Confirm 退化回滚，均属正常演进淘汰机制而非框架异常；效率诊断（`all_pass_wasteful`）作为次级回退仅在当前批无正确性可修 culprit 时触发，且 Stage A 各模块的 `RouterLedger`、`TrajectoryMemory` 与 `ReviewHealth` 彼此隔离。

### 关键配置参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `epochs` / `batch_size` | `3` / `10` | 每模块演进轮数与每反思窗口批大小（对应论文 Sec 5.3 默认值） |
| `k_rollouts` | `3` | 每题同快照采样次数 $K$，用于构建 Positive / Contrastive / Negative 组 |
| `max_lanes` | `2` | 每反思窗口并行实现的独立 lane 上限（`1` 或 `2`：`incumbent` + `novelty`） |
| `locked_module` | `null` | 设为具体模块名时仅演进该模块；为 `null` 时依次独立演进全部声明模块并触发跨模块集成 |
| `modules` | `{}` | 模块名到可编辑路径列表的映射；Experiment 模式下自动继承 `scope.modules` |
| `enable_cross_module_integration` / `integration_epochs` | `true` / `1` | 多模块独立演进后是否执行跨模块合入与冲突修复轮 |
| `enable_function_merge` / `function_merge_interval` | `true` / `0` | 是否执行模块内冗余合并（`0` 表示每模块演进结束后合并一次，`>0` 按窗口间隔） |
| `pass_threshold` | `1.0` | 判定单条 rollout 成功（$r_i^k = 1$）的主指标阈值 |
| `wasteful_episodes` / `wasteful_repeat_ratio` | `30` / `0.5` | 区分 `all_pass_efficient` 与 `all_pass_wasteful` 的步数中位数与重复动作比例阈值 |
| `stuck_n` / `cooldown_m` | `3` / `2` | 连续无进展反思次数进入 `stuck_fail` 冷却的阈值及冷却 epoch 数（到期自动续期） |
| `enable_efficiency_analysis` / `enable_trajectory_memory` | `true` / `true` | 是否开启 `all_pass_wasteful` 效率诊断与跨 epoch 历史成功轨迹配对记忆 |
| `enable_program_check` / `enable_diff_review` / `enable_execution_validation` | `true` / `true` / `true` | 三重验证门禁独立开关 |
| `execution_val_samples` | `2` | Execution Validation 从当前 Train batch 随机抽样的验证题数 |
| `max_impl_retries` / `max_gate_repairs` | `2` / `2` | Diff Review `implementation` 拒绝的 Second Implementer 重试上限 / 静态与执行门禁崩溃修复上限 |
| `novelty_first` | `false` | 双路均通过时的晋升顺序（默认 `incumbent` 优先、次路 Rebase） |
| `enable_confirm_rollback` / `confirm_min_shared` / `confirm_margin` | `true` / `3` / `0.34` | 跨 epoch 同题配对退化检测与自动回滚开关及参数 |
| `validate_on_val` | `true` | 是否在完整 Validation 上评测基线、模块快照与集成快照并择优交付 |
| `shuffle_tasks` / `loop.run_seed` | `true` / `42`（示例配方） | 确定性 epoch 题目洗牌开关与统一运行种子（不再写 `orchestrator.config.seed`） |
| `analyzer_max_attempts` / `max_evidence_chars` / `max_trace_chars` | `3` / `24000` / `3000` | 结构化诊断解析重试次数、透传给 `modular_rsi_diagnoser` 与各只读分析角色的模块文件证据字符上限与单轨迹截断上限 |

## 与原论文/官方仓库未完全对齐项

基于参考仓库 [IQuestLab/ModularRSI（commit `ed1e545bc60f050b404474e51ee18021777a0e23`）](https://github.com/IQuestLab/ModularRSI)，以下项因框架底座边界、公平隔离契约或独立 Benchmark 归属存在差异：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| Task-Aware Function Composer（每题动态多模块变体路由）与 Kernel `module_trace` / `bundle` 埋点 | 论文 Sec 3.7 与 `composer/llm_dynamic.py` / `tracing.py`：每个模块以增量文件库累积多个变体，执行每道题前由独立 `LLMComposer` 读取任务描述与各变体 `DESCRIPTION` 动态选出激活组合，并由 Harbor 内核记录每个 Protocol 方法的 `module_trace` 调用频次。 | 在 CO-RSI 现有静态候选快照 Target 上直接演进并维护统一模块文件集合（通过 `incumbent`/`novelty` 两路提案与 `Function Merge` 控制复杂度），无需修改目标 Harness 内部调度器即可适配任意 CO-RSI Target。 | CO-RSI 当前 Target 适配器将候选快照作为静态资源包加载，尚未提供跨 Harness 的通用任务前动态模块路由与 Protocol 级调用轨迹埋点接口（见 `GAP-007` 及同类 `GAP-001`）。 | 当同一模块需要同时保留多套面向不同任务子类的互斥实现策略时，静态单活实现需要通过文件内条件分支或通用规则承载，表达灵活度略低于每题独立动态拼装；同时缺少基于 `module_trace` 的死代码激活校验。 | **底座能力补齐**：在 `harness-integration` 扩展可选的 Task-Aware Dynamic Module Composer 与结构化模块调用埋点（`GAP-007`），并纳入 Target 计量与快照身份约束。 |
| 编辑器多轮自主查轨迹/改码/本地 `<validate/>` 闭环（`run_editor` ReAct 会话） | 官方仓库 `self_evo/run_editor.py` 使用长会话编码智能体（最多 200 轮）直接用 `<read_file>` / `<grep>` 翻查原始 `episode-*/prompt.txt` 与终端录屏并在 staging 内反复 `<validate/>` 后提交。 | 由确定性编排器按阶段调用受管 `modular_rsi_diagnoser` 及六个只读分析角色（效率/路由/聚类/无奖励审查/集成/合并）与 `modular_rsi_editor`（受管单步结构化补丁 + 确定性 Rebase），并由编排器驱动 Program Check / Execution Validation 与 `max_gate_repairs` 有界修复循环。 | CO-RSI 编排内核采用确定性受管调用键以保障 `--resume` 零重复扣费与精确计量，尚未提供支持跨轮上下文压缩与受管 Train 子集探针自测的长生命周期编辑器协议（见 `GAP-003`、`GAP-004`）。 | 对单次即可定位并修复的 Harness 规则/代码缺陷效果等价且大幅降低无效 token 消耗；对需反复探索超长原始终端录屏或多次本地试跑才能调通的复杂代码改动，灵活性略低于长会话 ReAct 编辑器。 | **底座能力补齐**：补齐 `GAP-003`（`OperatorContext` 内受管 Train 子集探针自测修复）与 `GAP-004`（支持检查点恢复的长生命周期受管 Agentic 会话协议）。 |
| 后台异步滚动推理池（Solver 与 Reflection 并行重叠、跨代 straggler 混入窗口） | 官方仓库 `online_evo.py` 在反思/门禁耗时期间持续派发后台 Solver 任务，已启动的旧代任务完成后落入下一个反思窗口。 | 采用确定性批处理同步推进（每批完成 $K$-roll 后立即触发反思、门禁与 `commit_round` 归档），与论文 Sec 3.1/3.3/5.3 描述的 batch-wise 演进一致。 | 保证 CO-RSI 的严格确定性重放、`--resume` 幂等恢复、零跨代脏信号混叠及与同仓库其他算法的公平预算对比。 | 消除后台 straggler 造成的跨代反馈滞后与非确定性，在相同任务评测预算下信号更干净；吞吐并行度由 `max_lanes` 与 `loop.scheduling` 统一受管调度。 | **刻意不对齐（隔离契约）**：保持确定性批处理与可重放状态机契约。 |
| Execution Validation 与最终选版严守 Train / Validation / Sealed Test 三分隔离 | 官方仓库 `online_evo.py` 的单模块实验曾使用固定 4 道 TerminalBench 2.0 题目作为默认 `DEFAULT_SANITY_TASKS` 做运行时崩溃检查，并在外部流程评估下游测试集。 | Execution Validation 严格遵循论文 Sec 3.5 从当前 **Train** batch 随机抽样 `execution_val_samples`（默认 2）题执行验证；最终选版仅在独立 **Validation** 上比较标量分，**Test** 严格密封至 `--audit-final`。 | 遵循 CO-RSI S-05 三分隔离契约，杜绝任何下游测试题进入演进期门禁或诊断上下文。 | 完全消除基准泄露风险，保证与 CO-RSI 内置基线及其他演进算法在同一公平协议下对比。 | **刻意不对齐（隔离契约）**：维持 Train / Validation / Sealed Test 三分隔离契约。 |
| 论文 Benchmark-Disjoint 2,000 题演进池（`IQuestLab/ModularRSI_2000_Instances`）与 Harbor `Terminus-2-Modular` 专属 Target | 论文在自建 2,000 条 Harbor 格式可执行任务池（1,000 TB + 1,000 SWE，各抽 120 题）上演进 `Terminus-2-Modular`，冻结后在 TerminalBench 2.0（89 题）与 SWE-Bench Verified（500 题）测跨基准与跨模型泛化。 | 算法包保持 Benchmark/Harness 无关，直接运行在 CO-RSI 已有 `searchqa`、`aime`、`swebench`、`terminal_bench_2`、`appworld` 等基准与 `liteagent` / `jiuwenswarm` 等 Harness 上；上述 2,000 题外部数据集与 `Terminus-2-Modular` 五模块 Harbor Target 尚未独立接入。 | 独立外部数据集与专属 Target 适配器归属 `corsi-adapter` 维护，不耦合在算法包内。 | 不影响 ModularRSI 核心对比分桶、模块隔离演进、双路 Rebase、三重验证门禁与跨模块集成在 CO-RSI 已有基准上的完整工作与公平对照；若需直接复现论文 Table 2/3 原数值，须另行接入外部 2,000 题集与 Harbor 桥接。 | **Benchmark 补齐**：按 `corsi-adapter` 接入 `ModularRSI_2000_Instances` 数据集及多题 Harbor/Terminus-2-Modular Target 适配器。 |

## 合理适配说明

- **基于 CO-RSI `narrow_scope_spec` 的结构性模块隔离**：不依赖特定 Harness 的硬编码目录约定，直接将 `scope.modules` 中的每个模块映射为独立窄化 `ScopeSpec`（本模块 `editable`、其余模块自动降级为 `readonly`），由内核 `ScopeGuard` 在 `CandidateWorkspace` 与提交 Diff 双层强制拦截越权写入。
- **确定性无冲突 Rebase 与跨模块组合复用受管 `Optimize` 通道**：双路均通过后的次路 Rebase 及多模块独立演进后的统一组合，均通过 `modular_rsi_editor` 的 `rebase_merge` 确定性模式在受管 `CandidateWorkspace` 内执行，零额外模型调用且完整纳入快照谱系、Diff 归档与 `--resume` 恢复。
- **自适应 `K`-roll 与 `evaluation.repetitions` 协同**：当 `evaluation.repetitions == 1` 时编排器对每批发起 `k_rollouts` 次独立 Train 评估（单次调用级 `repetitions` 覆写需求已登记 `GAP-006`）；当配置已设 `evaluation.repetitions >= k_rollouts` 时直接从单次评估的多重复项提取 $K$ 条轨迹，避免重复消耗 Target 预算。
- **洁净室实现**：完整复现论文与参考仓库的核心算法语义、状态机转移、容错解析与 Prompt 协议，全部 Python 代码与提示词模板均按 CO-RSI 工程规范洁净室独立编写。
