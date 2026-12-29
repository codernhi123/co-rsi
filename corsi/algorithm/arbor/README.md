# Arbor

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*Toward Generalist Autonomous Research via Hypothesis-Tree Refinement*（Jiajie Jin, Yuyang Hu, ..., Zhicheng Dou, 2026, [arXiv:2606.11926v1](https://arxiv.org/abs/2606.11926)）
- **参考代码仓库**：[RUC-NLPIR/Arbor](https://github.com/RUC-NLPIR/Arbor)
- **参考版本**：`v0.1.0`（本地源码快照同步至 2026-06-30 更新记录）
- **核心参考文件**：
  - `src/coordinator/idea_tree.py`（`IdeaTree` / `Node` 数据模型、约束视图 `get_constraints_block`、紧凑视图与 Markdown 渲染）
  - `src/coordinator/convergence.py`（`ConvergenceDetector` 滑动窗口速度、连续未改善计数、父节点耗尽检测与 `warn` / `paradigm_shift` / `stop` 升级机制）
  - `src/coordinator/prompts.py`（Coordinator 系统提示词、Arbor 六步循环协议与 Skill/Freeform 双模式 IDEATE）
  - `src/coordinator/tools/tree_ops.py`（树操作与自底向上 `propagate_insights` 洞见抽象）
  - `src/coordinator/tools/executor_run.py` 与 `src/coordinator/tools/executor_io.py`（Executor 并发派发、周期计数、祖先洞见注入、结构化报告解析与 `needs_retry` 重试语义）
  - `src/coordinator/tools/git_ops.py`（Held-out Merge Gate 独立验证与晋升规则）
  - `src/executor/prompts.py`（假设绑定的 Executor 规范）
  - `src/skills/idea_drafting.md` 与 `src/skills/first_principles_probe.md`（第一性原理诊断探针 Q1–Q4、Move A–D 与提交前自检）

### 算法原理与核心流程

Arbor 将长视野自主研究建模为 **Hypothesis-Tree Refinement（HTR，假设树精炼）**，把全局策略规划与局部工程实现解耦为 **Coordinator（协调者）** 与 **Executor（执行者）** 两层结构，并以持久化的 **Idea Tree（假设树）** 作为跨轮次、跨压缩的唯一权威研究状态：

- **节点表示**：每个节点 $n = \langle h_n, \iota_n, \mu_n \rangle$ 绑定一个四段式研究假设（`Mechanism / Hypothesis / Observable / Conflicts`）、提炼后的可复用洞见 `insight` 与元数据（状态 `pending → running → done → {merged, pruned}` / `needs_retry`、Train 分数、验证门禁分、快照引用 `code_ref`）。Depth-1 节点表达宽泛研究方向，Depth-2+ 叶节点表达可执行具体改动。
- **六步 Arbor Cycle**：

```text
INIT: 评估初始主干 root (Train B_dev + Held-out Val 合并基线) -> 初始化 ROOT
  │
  ▼ (每轮重复，直至 max_cycles / attempt_limit / convergence_stop / coordinator_stop)
1. OBSERVE  : 读取树紧凑总览、Constraint View (TREE SHAPE / ROOT INSIGHT / PRUNED LESSONS / VALIDATED FINDINGS) 与当前主干 Train 证据
2. IDEATE   : [skills_enabled=true] 执行 First-Principles Probe (Q1-Q4) + Move A-D + 自检，提出子假设并挂树
3. SELECT   : 从可执行待测叶子（或可重试 needs_retry 节点）选择至多 max_workers 个并行分支
4. DISPATCH : 从当前主干 trunk 独立派生候选 -> Executor 实现 -> Filter 校验 -> [可选 Smoke 预筛] -> 全量 Train (B_dev) 评估
5. UPDATE   : DISTILL 提炼局部 result + insight -> 自底向上回传抽象 (propagate_insights 更新祖先及 ROOT 先验) -> ConvergenceDetector 停滞检测
6. DECIDE   : 本轮最优叶子若达 merge_threshold -> 触发 Held-out Validation Merge Gate (严格优于主干则晋升为新 trunk，否则记录过拟合拒绝) -> Coordinator 剪枝 (TreePrune) 与停止决策
```

- **适用场景**：需要长视野多方向探索、容易在开发集过拟合、且失败经验对后续方向筛选有高价值的任务（如 Harness 工程、提示词/工作流/工具代码优化、数据合成管道或算法源码演进）。
- **成本与调用量估算**（记计划轮数为 $R$、每轮并行叶子数 $P \le \text{max\_workers}$、总执行叶子数 $C \le \text{max\_cycles}$、树最大深度 $D$、触发合并门禁次数 $M \le R$、冒烟题数 $S_{\text{smoke}}$）：
  - **Target 任务评估次数**：
    - 初始基线：$N_{\text{train}} + N_{\text{val}}$；
    - 迭代搜索：$C \times (S_{\text{smoke}} + N_{\text{train}}) + M \times N_{\text{val}}$（若 `repetitions > 1` 按倍放大；最终 Sealed Test 审计另计）。
  - **Worker 模型调用次数**：
    - 每轮 Coordinator：`1` 次 Plan（Observe/Ideate/Select）+ `1` 次 Decide（Prune/Stop）；
    - 每个执行叶子：`1` 次 Executor（`direct_llm_patch` 单次调用，或 Coding Agent 多轮工具调用另计）+ `1` 次 Distill + 至多 $D$ 次自底向上 `propagate_insights`（开启 `enable_insight_propagation: true` 时）；
    - 全程约 $2R + C \times (2 + D)$ 次受管文本模型调用（JSON 解析重试另计）。

### 演进对象（RSI 重点）

- **演进对象**：任意受管声明的研究工件与 Harness 资源（包括 `prompts/` 提示词、`skills/` 技能或经 `trusted_model_gateway` 声明的可编辑代码/配置子树），对应论文的通用 Autonomous Optimization（AO）对象 $M_0$。不修改评估器、数据集或主控搜索逻辑本身。
- **CO-RSI 角色映射**：
  - `Scope`：支持任意声明的可编辑组件与子树（`scope_limit: {editable: any, readonly: any}`，允许受控子树通配符），底座 `ScopeGuard` 强制替代原仓库的 `protected_paths` 篡改校验；
  - `Target`：冻结任务评估器与运行环境，在 Train（充当 `B_dev`）和 Held-out Validation（充当合并门禁 `B_test`）上独立评估候选快照；
  - `Worker`：Coordinator 阶段拆分为 `arbor_planner`（`diagnose` 槽位，负责规划）、`arbor_distiller`（`distiller` 只读槽位，负责 LLM 提炼并写入 `Insight`）、`arbor_propagator`（`propagator` 只读槽位，负责洞见回传）与 `arbor_decider`（`decider` 只读槽位，负责剪枝/停止决策）；Executor 阶段默认使用 `direct_llm_patch`（跨平台单步补丁），在 Linux/容器环境下亦可切换为 `arbor_executor`（基于 `AgenticMutator` 的 Coding Agent）。

## 使用

### 接入方式

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope`（`editable` / `modules`）与 `orchestrator.use: arbor`，参见 SearchQA 对照示例 [liteagent-searchqa-arbor.yaml](../../../examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-arbor.yaml)。
- **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: arbor`、`diagnose: arbor_planner`、`distiller: arbor_distiller`、`propagator: arbor_propagator`、`decider: arbor_decider`、`optimize: direct_llm_patch` 与 `filter: resource_guard`；需要 Coding Agent 编辑代码仓库时，可将 `optimize` 替换为 `arbor_executor`。

### 前置约束

1. **数据切分约束**：
   - `Train` 与 `Validation` 均必须非空：`Train` 承担 Arbor 的 `B_dev` 探索与反思反馈，`Validation` 承担 Held-out Merge Gate 准入验证（仅暴露标量分与是否晋升，不泄露逐题轨迹）；
   - `Test` 严格密封，仅在运行结束后由框架审计入口（`--audit-final`）执行。
2. **Worker 能力要求**：
   - 默认路径（`arbor_planner` / `arbor_distiller` / `arbor_propagator` / `arbor_decider` + `direct_llm_patch`）仅需 OpenAI 兼容文本模型 Worker，跨 Windows/Linux 通用；
   - Coding Agent 路径（`arbor_executor`）需配置对应的 Agentic Worker 后端与隔离执行环境；
   - 并发 `max_workers > 1` 时，`loop.scheduling.quotas.search.frontier` 与 `compute.slots` 均须 $\ge \text{max\_workers}$。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法属于**多组件 Harness / 工件演进算法**，必须通过 `scope.modules`（必填非空，允许受控子树通配符）显式声明允许优化的组件路径（`prompt`、`skill`、`tool`、`code` 或 `config`）；
   - 修改非 `prompts/`、`skills/` 路径（如可执行代码或配置）时，须按平台安全策略启用 `target.runtime.trusted_model_gateway: true`。

### 常用命令

准备好 Python 环境、数据与模型环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`）后执行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
# 1. 静态组件与配置自检（不发模型请求；可在配置中指定 orchestrator.use: arbor）
corsi doctor --config examples/searchqa/recipe.yaml --components

# 2. 启动演进并在结束时执行 Sealed Test 最终审计
corsi run --config examples/searchqa/recipe.yaml --output local_runs/searchqa/arbor --audit-final

# 3. 断点续跑（复用已提交的规划、执行、评测与计量）
corsi run --resume --output local_runs/searchqa/arbor --audit-final

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/arbor --format json
```

### 成功与正常淘汰判定

- 正常运行结束时，`reason` 为 `max_cycles`、`coordinator_stop`、`convergence_stop`、`frontier_exhausted`、`attempt_limit` 或 `deadline`，`selected_version` 非空且指向具备完整 Validation 评估的主干快照（初始 `baseline` 或最新通过 Merge Gate 晋升的候选）。
- 单个叶子出现 `no_change`、`rejected_filter`（含可选冒烟失败）会转入 `needs_retry`（允许在 `max_retries` 内重试或被 Coordinator 剪枝）；候选在 Train 达标但 Validation 未严格超越主干时被 Merge Gate 拒绝并保留为过拟合证据，属于正常策略淘汰而非运行失败。

### 关键配置参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `max_cycles` | `20` | 已执行/终态叶节点的硬预算上限（论文 Table 7 默认 20） |
| `max_tree_depth` | `2` | 假设树最大深度（`0=ROOT`、`1=方向`、`2=可执行叶子`；`null` 表示不限） |
| `branching_factor` | `3` | 单轮 IDEATE 建议新增假设分支数上限 |
| `max_workers` | `1` | 单轮并发派发的叶子数 $P$（需满足 `loop.scheduling` 配额） |
| `merge_threshold` / `merge_threshold_mode` | `0.05` / `absolute` | 触发 Held-out Merge Gate 所需的 Train 增益阈值（`absolute` 绝对增益或 `relative` 相对比例） |
| `skills_enabled` | `true` | 开启严格的 `idea_drafting`（First-Principles Probe Q1–Q4 + Move A–D + 自检）或关闭切换为 Freeform 提案 |
| `enable_insight_propagation` | `true` | 是否自底向上回传并抽象祖先/ROOT 洞见（设为 `false` 可复现论文 Table 4 `w/o insight feedback` 消融） |
| `flat_tree_mode` | `false` | 设为 `true` 强制 `max_tree_depth=1` 且所有实验直挂 `ROOT`（复现论文 Table 4 `w/o tree` 消融） |
| `max_retries` | `3` | `needs_retry` 节点最大重试/修复次数 |
| `smoke_eval_size` / `smoke_min_non_empty` | `0` / `1` | 可选快速冒烟预筛的 Train 子集题数与最少非空输出数（`0` 表示关闭） |
| `convergence_enabled` | `true` | 是否启用 `ConvergenceDetector` 停滞检测与干预 |
| `convergence_min_experiments` / `convergence_window_size` | `4` / `5` | 启用停滞检测的最少完成实验数与滑动速度窗口 |
| `convergence_improvement_threshold` | `0.001` | 计入有效改善的最小相对增量阈值 |
| `convergence_parent_exhaustion_count` | `3` | 同一父节点连续未改善子节点数达该值时标记父节点耗尽 |
| `convergence_warn_after` / `convergence_force_after` / `convergence_stop_after` | `3` / `5` / `8` | 连续未改善实验数升级为 `warn` / `paradigm_shift` / `stop` 的阈值 |
| `coordinator_max_attempts` | `3` | Coordinator 结构化 JSON 解析失败时的最大重试次数 |
| `loop.run_seed` | `42`（示例配方） | 冒烟子集采样等过程的确定性随机种子（统一配置于 `loop.run_seed`，不再写 `orchestrator.config.seed`） |
| `max_evidence_chars` / `max_traces_per_candidate` / `max_trace_chars` | `24000` / `12` / `3000` | Coordinator 上下文证据字符上限、单候选最差优先轨迹条数与单条轨迹截断长度 |

## 与原论文/官方仓库未完全对齐项

基于参考仓库 [RUC-NLPIR/Arbor（`v0.1.0` / 2026-06-30）](https://github.com/RUC-NLPIR/Arbor)，以下项因框架底座边界、公平隔离契约或独立 Benchmark 归属存在差异：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| Executor 内部多轮「编辑 → 本地 `E_dev` 自测 → 诊断修复」闭环（含 `RunTraining`） | 论文 Algorithm 1 第 17–19 行与 `src/executor/prompts.py`：每个 Executor 在隔离 git worktree 内运行多轮 ReAct 工具循环，可先在少量样本 sanity check、再跑完整 `E_dev`，遇到报错或代码路径未生效时在同一次派发内反复调试修复，直至验证通过或触达 `executor_max_turns`。 | 受管 `Optimize`（`direct_llm_patch` / `arbor_executor`）完成编辑并提交快照后，由框架内核统一执行 `Filter`、可选 `smoke_eval_size` 预筛与全量 `Train` 评估；若失败则标记为 `needs_retry`，由编排器在后续轮次基于已有快照 `code_ref` 携带报错上下文发起受管重试（至多 `max_retries` 次）。 | 框架当前仅在 `Filter` 阶段提供 Train 子集探针，尚未在 `Optimize` 阶段向 Executor 暴露可重复调用的受管 Train 试跑与长时训练探针接口（见 `GAP-003`）。 | 对于需要多轮编译/运行报错才能调通的复杂源码修改（如训练脚本或内核算子），单次提交失败率可能高于原版内循环自修复，需要依赖 `needs_retry` 跨轮修复从而多消耗少量 Coordinator 轮次。 | **底座能力补齐**：在 `OperatorContext` 引入受管 Train 子集探针（及可选长时任务进度回传），允许 Executor 在单次受管尝试内执行“编辑 → 冒烟/Train 试跑 → 修复”闭环并统一纳入计量与隔离。 |
| Coordinator 跨轮持久单会话 ReAct 与 4 层上下文压缩（含 `prune_ideate_context`） | 原仓库 `src/coordinator/orchestrator.py` 用单一长生命周期 ReAct Agent 自主调用 `TreeView`/`TreeAddNode`/`TreePrune`/`RunExecutor`/`GitMergeBranch` 等 15+ 工具，依赖 4 层对话压缩并在每次 `TreeAddNode` 后原地裁剪 IDEATE 草稿。 | 由确定性 `ArborOrchestrator` 托管持久化 `IdeaTree`（随 `commit_round` 归档），按 6 步 Arbor Cycle 分阶段调用受管 `ArborPlanner`（`plan`）、`ArborDistiller`（`distill`）、`ArborPropagator`（`propagate`）与 `ArborDecider`（`decide`）执行结构化规划、提炼、洞见回传与决策。 | CO-RSI 编排内核采用确定性阶段调度与稳定调用键以保障 `--resume` 无重复扣费及严格计费归因，尚未提供带跨轮 KV-cache 与框架工具回调的持久会话型 Coordinator 运行时（见 `GAP-004`）。 | 原论文明确指出压缩后持久化 `IdeaTree` 本身即是权威状态，分阶段调用天然消除了 IDEATE 草稿膨胀且避免工具误用；但在极长视野探索中缺少 Coordinator 自主多次 `Read`/`Grep` 查码再决策的即兴灵活性。 | **底座能力补齐**：在编排运行时提供支持受管工具回调与状态检查点的长生命周期 Agentic Coordinator 协议，使工具调用与对话检查点原生兼容 `--resume` 与计量。 |
| 外部文献检索 `SearchAgent`（`SearchIdeaContext` / `ResearchSearch` / `alphaXiv`）与跨运行 `EXPERIENCE.md` | 官方仓库提供可选后台 `SearchAgent`（通过 `alphaXiv`/Web 检查新颖性与先验文献）及跨独立运行的 `EXPERIENCE.md` 经验召回。 | 未接入外网文献搜索与跨运行记忆复用；所有探索严格基于当前运行的 `IdeaTree` 与 Train 公开证据。 | CO-RSI 评测沙箱默认禁止外部互联网检索以防止 Benchmark 数据泄露/污染（且原仓库 `SearchConfig.grounded_ideation` 亦默认关闭以保证 benchmark 公平性）。 | 对受控 Benchmark 公平对比无负面影响（与原论文主实验关闭 `grounded_ideation` 一致）；开放式科研场景若需文献查新，则缺少外部先验。 | **刻意不对齐（隔离契约）**：保持基准测试离线防污染边界；开放式科研可按需通过受管外置只读工具或独立插件扩展。 |
| Held-out Merge Gate 使用 `Validation` 替代 `B_test`（Test 严格密封） | 原论文在开发/测试二切分（`B_dev` / `B_test`）下由 `GitMergeBranch` 在合并门禁中直接跑 `B_test` 决定是否晋升主干，最终报告 `test_trunk_score`。 | 依据 CO-RSI S-05 三分评估契约，合并门禁改在独立 `Validation` 切分上执行（仅消费汇总标量分 `val_score` 决定晋升，绝不向模型暴露 Val 逐题轨迹），真正的 `Test` 严格密封留待 `--audit-final` 最终单次评测。 | 遵循 S-05 三分评估引擎规约，防止在最终报告测试集上因多次合并筛选产生选择偏差，保证仓库内所有算法公平可比。 | 与原论文“防 Dev 过拟合”的机制目标完全等价，且通过独立 Sealed Test 进一步消除多次 Merge Gate 对最终测试集的过拟合风险。 | **刻意不对齐（隔离契约）**：保持 Train / Validation / Sealed Test 三分隔离契约。 |
| 原论文 AO Task Suite 6 个基准与 MLE-Bench Lite 专属适配器 | 论文评估覆盖 NanoGPT-Bench、autoresearch、Terminal-Bench 2.0、BrowseComp、Search-Agent/Math-Reasoning Data Synthesis 与 MLE-Bench Lite，并配带 `mle_kaggle.yaml` 等领域 Plugin。 | 算法包保持 Benchmark 无关，直接运行在 CO-RSI 已内置的 `searchqa`、`aime`、`swebench`、`hotpotqa`、`appworld` 等基准上；上述 7 个原论文基准尚未接入。 | 独立数据集与 Benchmark 适配器归属 `corsi-adapter` 单独维护，不耦合在算法包内。 | 不影响核心 HTR 算法在已接入 Harness/代码基准上的有效性与公平对照；若要直接复现论文表格原数值，需先补齐对应 Benchmark。 | **Benchmark 补齐**：按 `corsi-adapter` 规范分别接入 BrowseComp、Terminal-Bench 2.0、NanoGPT-Bench、autoresearch 或 MLE-Bench Lite 适配器。 |

## 合理适配说明

- **双 Executor 路径兼容（通用补丁 + 原生 Coding Agent）**：默认绑定 `direct_llm_patch` 以实现跨 Windows/Linux 无外部 CLI 依赖开箱运行，同时提供基于 `AgenticMutator` 的 `arbor_executor` 支持 Coding Agent 在隔离工作区自主查码与修改。
- **修正原仓库 `ConvergenceDetector` 合并后滞后误判 Bug**：原仓库 `src/coordinator/convergence.py` 在某节点成功合并并刷新 `trunk_score` 后，由于 `merged` 节点自身相对新 `trunk_score` 的增量为 `0`，回溯计数未在 `merged` 节点处终止，导致合并后仅出现一次未提升实验就会把合并前的历史实验一并计入连续未改善数并误触发 `warn`/`paradigm_shift`。CO-RSI 实现将 `node.status == "merged"` 视为停滞计数重置边界，确保合并后重新累积连续未改善计数。
- **绝对/相对双口径 `merge_threshold`**：原仓库默认对百分比分数使用 `5.0`；为兼容 CO-RSI 中 `[0, 1]` 准确率/F1 与任意量纲（如步数、Loss）指标，配置同时支持 `merge_threshold_mode: absolute`（默认 `0.05`）与 `relative`，并统一支持 `maximize` / `minimize` 方向。
- **全自主无交互运行与确定性恢复**：对应论文 Autonomous Optimization（`interaction_mode: auto`）省略人工审批 `AskUser` 交互；所有树状态与评测引用随 `commit_round` 归档，阶段调用使用稳定 key，支持轮中中断后 `--resume` 无重复扣费恢复。
