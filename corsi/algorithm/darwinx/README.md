# DarwinX

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*DarwinX: Evolving Agent Harnesses Through Natural Selection*（Yifan Zhang, Yutong Dai, Juntao Tan, Luyu Yang, ..., Zeyuan Chen, Salesforce AI Research, 2026, [arXiv:2608.07545v1](https://arxiv.org/abs/2608.07545)）
- **参考代码仓库**：[SalesforceAIResearch/Beagle](https://github.com/SalesforceAIResearch/Beagle)
- **参考版本**：`v0.0.2`（commit `73e112f892aefe6226e4ee7723f23ae849eeb13f`，2026-09-17，Apache-2.0）
- **核心参考文件**：
  - `beagle/algorithms/darwinx/config.py`、`algorithm.py`、`_launch.py`（主循环、父本调度与并发波次控制）
  - `beagle/algorithms/darwinx/vendor/evolve/parent_selection.py`（`mixed` / `llm_first` / `broaden` / `deepest` 父本选择与任务/簇认领）
  - `beagle/algorithms/darwinx/vendor/evolve/preserve_extend.py`（Preserve-and-Extend 契约、Core/Periphery Specialist 分层与 Routed-Code 约束）
  - `beagle/algorithms/darwinx/vendor/evolve/pool.py` 与 `pipeline.py`（种群谱系 Archive、QD 专家节点归档、两阶段评估 `mini-eval → confirmation probe`）
  - `beagle/algorithms/darwinx/vendor/evolve/reasoned_verdict.py`（Reasoned Verifier 语义裁决 `PROMOTE / ARCHIVE / REJECT / POISON` 与确定性标量回退）
  - `beagle/algorithms/darwinx/vendor/evolve/merge_selection.py` 与 `merge_pipeline.py`（互补专家重组选配与并集保全校验）
  - `beagle/algorithms/darwinx/vendor/evolve/generalization.py`、`harness_complexity.py`、`self_contrast.py`（过拟合与局部修改门禁、复杂度指标与 PRUNE/CONSOLIDATE 简化验证、Self-Contrast 成对证据对比）
  - `beagle/algorithms/darwinx/vendor/gate/anti_cheat.py`、`long_term_memory.py`、`vendor/dx_trace/failure_mode.py`（反作弊静态扫描与 Poison 标记、集体长时记忆与跨题失败主题摘要）

### 算法原理与核心流程

DarwinX 将 Agent Harness 演进建模为**自然选择驱动的种群演化（Natural Selection over Harness Populations）**：围绕**保旧扩新契约（Preserve-and-Extend）**，在多分支专家种群上交替执行**增量扩展（ADDITIVE）**、**结构简化（PRUNE / CONSOLIDATE）**与**周期性专家重组（Recombination / MERGE）**，并结合静态安全门禁、多样本均值筛查（`avg@k`）与语义裁判（Reasoned Verifier）控制噪声与退化：

```text
INIT: 在固定 Train 面板评估 root (avg@confirm_k) + 评估基线 Validation -> 初始化种群 Archive 与失败主题摘要
  │
  ▼ (每轮波次执行 1..max_workers 个独立演化分支，直至 total_steps / attempt_limit / deadline)
1. SELECT   : 混合策略选父本 (broaden / deepest / score 或 llm_first) -> 抽取变异类型 (ADDITIVE / PRUNE / CONSOLIDATE)
2. CLAIM    : 认领未解/半解 Train 任务 (优先按簇认领，并发波次间去重) + 抽取已解 Guard Canary 回归哨兵
3. PROPOSE  : 注入 Preserve-and-Extend / Specialist 契约、集体经验、失败主题与 Self-Contrast 证据 -> Analyze + Optimize
4. GUARD    : Filter 作用域与资源校验 -> Anti-Cheat (命中即标 POISON) -> Overfitting Guard -> Additive Locality Guard
5. SCREEN   : 在 claimed + guard 子集上执行 mini-eval (avg@mini_k) -> Reasoned Verifier 裁决 (PROMOTE/ARCHIVE/REJECT/POISON)
              (若未达标且 inner_iter < max_loop_iters，携带裁判教训与下一指令重试)
6. CONFIRM  : 对 PROMOTE 候选执行全 Train 面板 Preservation Probe (avg@confirm_k)，达标进入引导集 S，否则按 QD 策略降级归档
7. MERGE    : 每隔 merge_every 步选取互补专家组合 (Primary + Secondary) -> Recombination 合并 -> 验证并集保全后入池
  │
  ▼
FINALIZE: 从已确认引导集 S 选取 Top-K 候选执行独立 Held-out Validation 评测 -> 晋升验证最优版本（Test 留待 --audit-final）
```

- **适用场景**：任务分布多元、单项改动易顾此失彼（解决新题却导致旧题回归）、需要沉淀多个局部专家并定期合并为通用 Harness 的多组件 Agent 演进任务（提示词、技能库、工具封装、工作流/代码与配置）。
- **成本与调用量估算**（记总演进步数为 $T = \text{total\_steps}$、单步内循环次数均值 $\bar{L} \le \text{max\_loop\_iters}$、通过预筛进入确认的候选数 $P \le T \cdot \bar{L}$、重组次数 $M \le \lfloor(T-1)/\text{merge\_every}\rfloor$（并发波次跨越多个窗口时每波至多触发一次重组）、固定 Train 面板题数 $N_P$、mini-eval 题数 $N_m = n_{\text{fail}} + n_{\text{guard}}$、最终验证候选数 $K \le \text{max\_val\_candidates}$）：
  - **Target 任务评估次数**：
    - 初始基线：$k_{\text{confirm}} \cdot N_P + N_{\text{val}}$；
    - 演化与重组：$T \cdot \bar{L} \cdot k_{\text{mini}} \cdot N_m + (P + M) \cdot k_{\text{confirm}} \cdot N_P$；
    - 最终选版：$K \cdot N_{\text{val}}$（Sealed Test 审计另计）。
  - **Worker 模型调用次数**：
    - 每轮分支单次内迭代：`1` 次 Analyze + `1` 次 Optimize（默认 `direct_llm_patch` 单次调用）+ `1` 次 Reasoned Verifier（开启 `reasoned_verdict: true` 时）；
    - 开启 `parent_strategy: llm_first` 时每步另加 `1` 次选父调用；每次重组加 `1` 次 Merge Plan + `1` 次 Optimize；
    - 全程约 $T \cdot (3\bar{L} + \mathbb{I}[\text{llm\_first}]) + 2M$ 次受管文本模型调用（JSON 解析重试另计）。
  - **自动 `loop.max_attempts` 推导**：未显式填写 `loop.max_attempts` 时，`native_methods.py` 按 `total_steps * max_loop_iters + merges` 自动推导（如默认 SearchQA 配置 `6 * 2 + 1 = 13`）。

### 演进对象（RSI 重点）

- **演进对象**：多组件 Agent Harness（支持 `prompt`、`skill`、`tool`、`code`、`config` 及其受控子树），对应原论文中的 Agent Harness 文件集合（系统提示词、技能文件、辅助工具/路由脚本与配置）。不修改评估器、数据集或核心搜索策略。
- **CO-RSI 角色映射**：
  - `Scope`：多组件开放边界（`scope_limit: {editable: any, readonly: any}`，允许受控子树通配符），由底座 `ScopeGuard` 强制执行编辑边界，并配合 DarwinX 内置 `anti_cheat`、`overfit_guard` 与 `additive_scope` 局部修改预算检查；
  - `Target`：冻结任务评估器与运行环境，分别在 Train（承担 `mini-eval` 与 `confirmation probe`）与独立 Held-out Validation（仅用于最终选版）上评估快照；
  - `Worker`：`diagnose/darwinx_analyzer` 承担分支分析（`analyze`）；`select/darwinx_complementary_selector` 承担互补选父与可选 LLM 选父（`llm_first`）；只读扩展角色 `merge_planner/darwinx_merge_planner` 承担重组规划（`merge_plan`）、`verdict/darwinx_verdict` 承担语义裁判（`verdict`）；`optimize` 默认复用 `direct_llm_patch`（亦可替换为受管 Coding Agent 算子）。

## 使用

### 接入方式

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope`（`editable` / `modules`）与 `orchestrator.preset: darwinx`（例如基于 [searchqa/recipe.yaml](../../examples/searchqa/recipe.yaml) 组合 `scope.modules` 与 `target.runtime.trusted_model_gateway: true`）。
- **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: darwinx`、`select: darwinx_complementary_selector`、`diagnose: darwinx_analyzer`、`merge_planner: darwinx_merge_planner`、`verdict: darwinx_verdict`、`optimize: direct_llm_patch` 与 `filter: resource_guard`。

### 前置约束

1. **数据切分与主指标约束**：
   - `Train` 与 `Validation` 均必须非空：`Train` 承担全部演化、mini-eval、confirmation probe 与重组验收，严禁将 `Validation` 或 `Test` 的题目/轨迹暴露给 Proposer 或 Verifier；
   - `Validation` 仅用于初始基线和演进结束后 Top-K 已确认候选的最终选版；`Test` 严格密封留待 `--audit-final` 最终单次审计；
   - 主指标方向必须为 `maximize`（基于每题通过率与 `pass_threshold` 聚合增益与回归）；若基准声明 `direction: minimize`，编排器会在初始化阶段快速报错拒绝。
2. **Worker 能力与并发配额**：
   - 默认路径（`darwinx_analyzer` / `darwinx_complementary_selector` / `darwinx_merge_planner` / `darwinx_verdict` + `direct_llm_patch`）仅需 OpenAI 兼容文本模型 Worker，跨 Windows/Linux 通用；
   - 并发 `max_workers > 1` 时，`loop.scheduling.quotas.search.frontier` 与 `compute.slots` 均须 $\ge \text{max\_workers}$。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法属于**多组件 Harness 演进算法**，必须通过 `scope.modules`（必填非空，允许受控子树通配符）显式声明允许优化的组件路径（如 `prompts/**`、`skills/**`、工具或代码路径）；
   - 修改非 `prompts/`、`skills/` 路径（如可执行代码、工具或配置）时，须按平台安全策略启用 `target.runtime.trusted_model_gateway: true`。

### 常用命令

准备好 Python 环境、数据与模型环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`）后执行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
# 1. 静态组件与配置自检（不发模型请求）
corsi doctor --config searchqa-darwinx.yaml --components

# 2. 启动演进并在结束时执行 Sealed Test 最终审计
corsi run --config searchqa-darwinx.yaml --output local_runs/searchqa/darwinx --audit-final

# 3. 断点续跑（复用已提交的分析、修改、评测与计量）
corsi run --resume --output local_runs/searchqa/darwinx --audit-final

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/darwinx --format json
```

### 成功与正常淘汰判定

- 正常运行结束时，`reason` 为 `total_steps`、`attempt_limit`、`budget_exhausted`、`deadline` 或 `evaluation_only`（当 `loop.max_attempts: 0` 时），`selected_version` 非空且指向具备完整 Validation 评估的快照（初始 `baseline` 或最终验证分数最高的已确认候选）。
- 单个候选命中 `anti_cheat`（标记 `poisoned` 并以 `rejected_filter` 终止，永不作为父本或合并来源）、命中 `overfit_guard`/`additive_scope`、未通过 `mini-eval` 或在 `confirmation probe` 发生超限回归而降级为 `archived`（QD 专家池）或 `rejected`，均属于正常策略淘汰而非运行失败。

### 关键配置参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `total_steps` | `6` | 总演化分支步数预算（不含周期性重组步；当 `merge_every > 0` 时须满足 `total_steps > merge_every`） |
| `max_workers` | `1` | 单波次并发演化分支数（`> 1` 时需配置 `loop.scheduling.quotas`） |
| `max_loop_iters` | `2` | 单条演化分支内的最大“分析 → 修改 → 预筛 → 裁判”迭代次数 |
| `parent_strategy` | `mixed_high_score` | 父本选择策略：`mixed_high_score`（`broaden_prob` 广度探索 + `parent_deepest_p` 沿最深谱系深化，其余按高分引导）或 `llm_first`（模型选父失败时回退 `mixed_high_score`） |
| `broaden_prob` / `parent_deepest_p` | `0.5` / `0.0` | 混合父本选择中的广度探索概率与深度谱系抽样概率 |
| `n_failure_tasks` | `2` | 每步认领的未解/半解 Train 目标题数 |
| `cluster_claim` / `clusters` | `false` / `{}` | 是否优先按能力簇认领失败题，以及自定义簇名到题号子串的映射 |
| `guard_enabled` / `guard_count` / `guard_strict` | `true` / `2` / `false` | 是否启用已解题回归哨兵、哨兵题数与是否执行零容忍严格守卫 |
| `fixed_eval_panel` / `eval_panel_size` | `false` / `0` | 是否使用确定性固定 Train 评估面板及面板大小（`0` 或 `fixed_eval_panel: false` 时使用全量 Train） |
| `mini_eval_k_samples` / `confirm_k_samples` | `1` / `1` | 预筛与确认阶段的 `avg@k` 重复评测次数（高随机任务可调至 `2–3`） |
| `confirm_before_parent` / `defer_node_full_eval` | `true` / `false` | 是否在进入引导集 `S` 前强制执行全 Train 面板确认评测（`defer_node_full_eval: true` 须同时开启 `fixed_eval_panel: true`） |
| `preserve_extend` / `require_extension` | `true` / `true` | 是否注入保旧扩新契约以及晋升是否要求严格正净增益（$g(c) > 0$） |
| `specialist_contract` / `fragility_cutoff` / `routed_code` | `false` / `0.35` / `false` | 是否启用 Core/Periphery 分层专家契约、脆弱题判定阈值与面向代码修改的按簇路由约束 |
| `regression_tolerance` / `regression_margin` / `pass_threshold` | `0.0` / `0.05` / `1.0` | 允许的有界回归上限 $\delta$、非严格守卫的容错边际与单题判定“已解决”的均值阈值 |
| `prune_enabled` / `prune_rate` / `prune_min_lineage` | `false` / `0.2` / `3` | 是否启用 `PRUNE`（净删减简化变异）、抽取概率与触发所需的最小谱系深度 |
| `consolidate_enabled` / `consolidate_rate` / `consolidate_rate_late` / `consolidate_late_depth` / `consolidate_min_lineage` | `false` / `0.3` / `0.5` / `5` / `2` | 是否启用 `CONSOLIDATE`（降复杂度合并变异）、常规/深层抽取概率、深层深度阈值与最小谱系深度 |
| `consolidate_force_k` / `consolidate_on_bloat` | `0` / `false` | 连续 $k$ 次非简化步后强制触发合并，以及检测到复杂度膨胀时自动触发合并（均要求 `consolidate_enabled: true`） |
| `reasoned_verdict` | `true` | 是否调用语义裁判（`PROMOTE/ARCHIVE/REJECT/POISON`）；关闭或解析失败时回退至确定性标量保旧扩新规则 |
| `anti_cheat` / `overfit_guard` / `additive_scope` | `true` / `true` / `true` | 反作弊静态扫描、过拟合模式拦截与 `ADDITIVE` 局部修改范围守卫 |
| `max_deletions` / `shared_core_churn_budget` / `new_core_file_churn_budget` | `40` / `40` / `250` | `ADDITIVE` 变异允许的最大删除行数、共享核心文件改动行数预算与新建核心文件行数预算 |
| `skill_path_markers` / `shared_core_paths` | `["skills/", "skill.md", "bundled-skills"]` / `["runtime/", "tools/", "src/"]` | 区分 Skill 表面与共享核心代码表面的路径前缀/标记 |
| `qd_archive` / `qd_solved_threshold` / `archive_all` / `archive_max_regressions` | `true` / `0.0` / `false` / `25` | QD 专家归档开关、新攻克题得分下限、是否归档全部可控垫脚石以及归档允许的最大回归题数 |
| `merge_every` / `merge_max_parents` | `3` / `2` | 每隔多少演化步执行一次互补专家重组（`0` 关闭）以及单次合并的父本上限 |
| `collective_knowledge` / `failure_theme` / `self_contrast` / `ltm_max_entries` | `true` / `true` / `true` / `30` | 跨分支集体长时记忆、跨题失败模式主题摘要、成对 Self-Contrast 证据与长时记忆条目上限 |
| `max_val_candidates` / `proposer_max_attempts` | `5` / `3` | 演进结束后送入 Held-out Validation 最终选版的 Top-K 已确认候选数，以及 Proposer JSON 解析重试上限 |
| `max_evidence_chars` / `max_traces_per_candidate` / `max_trace_chars` | `24000` / `12` / `3000` | Proposer 上下文证据字符上限、单次展示的最多 Train 轨迹条数与单条轨迹截断长度 |
| `loop.run_seed` | `42`（示例配方） | 父本抽样、任务认领、哨兵抽取与固定面板采样的确定性随机种子（统一配置于 `loop.run_seed`，不再写 `orchestrator.config.seed`） |

## 与原论文/官方仓库未完全对齐项

基于参考仓库 [SalesforceAIResearch/Beagle（`v0.0.2` / 2026-09-17）](https://github.com/SalesforceAIResearch/Beagle) 与论文 `arXiv:2608.07545v1`，以下项因框架底座边界、公平隔离契约或独立 Benchmark 归属存在差异：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| Proposer/Optimizer 阶段内多轮工具自测与单步内跨快照递增修改 | 原仓库 `pipeline.py` 中每个 Proposer 运行在多轮 Coding Agent 会话内，可反复查码、修改并在工作区本地运行单题验证后再提交。 | 受管 `Optimize`（默认 `direct_llm_patch`）产出单个快照后，由框架内核统一执行 `Filter`、静态门禁与受管 `Train` 评估；若 `max_loop_iters > 1` 且需重试，则在同一步内开启子尝试（`attempt-<step>-i<k>`）携带上一轮失败反馈重新基于 `parent` 发起提案与修改。 | 框架当前尚未在 `Optimize` 阶段向编辑算子暴露可重复调用的受管 Train 子集探针（见 `GAP-003`），且单次 `attempt` 的候选留存契约要求候选以 `attempt` 父快照为直接 `edit_base`。 | 对纯 Prompt/Skill 演进影响极小；对复杂源码修改，单轮缺少编译/运行即时自修时需依赖 `max_loop_iters` 重试或后续演化步迭代完善。 | **底座能力补齐**：在 `OperatorContext` 引入受管 Train 子集探针（含次数上限与统一计量），支持编辑算子在单次尝试内执行“编辑 → 冒烟试跑 → 修复”闭环（见 `GAP-003`）。 |
| 单次评估调用动态覆写 `repetitions` / `seed` 以支持不同阶段 `avg@k` | 原仓库 `mini-eval`（低 `k`）与 `confirmation probe`（高 `k`）在评估器单次调用内按参数直接指定重复次数并汇总为单份报告。 | 通过对同一快照连续发起 $k$ 次带稳定键（`...:s0..s{k-1}`）的受管 `runtime.evaluate` 调用，在编排器内聚合每题通过率实现 `avg@k`，确保计量与 `--resume` 完全一致。 | 当前 `runtime.evaluate` / `runtime.submit_evaluation` 尚未暴露单次调用级 `repetitions` 与 `seed` 覆写参数（见 `GAP-006`）。 | 当 $k > 1$ 时在统计语义上等价，但在报告事件流中表现为 $k$ 条独立评估记录而非单条合并记录，且无法按样本单独注入不同随机种子。 | **底座能力补齐**：为 `runtime.evaluate` 与 `runtime.submit_evaluation` 增加可选 `repetitions` / `seed` 覆写及聚合报告支持（见 `GAP-006`）。 |
| 验证/测试集反馈与最终选版策略（S-05 三分隔离） | 原论文部分实验设置下在开发集上迭代后直接用终态或验证集辅助筛选并报告最终 Benchmark 分数。 | 严格遵守 CO-RSI S-05 三分隔离契约：全部演化、mini-eval、confirmation probe、Reasoned Verifier 与 Recombination 仅消费 `Train`；`Validation` 仅用于初始基线和演进结束后 Top-K 已确认节点的最终选版；`Test` 严格密封留待 `--audit-final`。 | 防止 Validation/Test 泄露导致选择偏差，确保仓库内所有内置算法在相同评估口径下公平可比。 | 消除对最终报告测试集的过拟合风险；最终选版时若 `max_val_candidates` 设置过小可能漏掉个别在 Train 排名靠后但泛化更好的专家，默认 `5` 在成本与稳健性间折中。 | **刻意不对齐（隔离契约）**：保持 Train / Validation / Sealed Test 三分隔离契约。 |
| 外部强模型教师轨迹 $\pi^*$ 引导 | 论文 Section 2.1 提及可选离线教师策略 $\pi^*$ 轨迹参考（Beagle `v0.0.2` 公开配置本身亦未包含该开关）。 | 未引入外部教师模型轨迹，默认启用同源 `self_contrast`（基于本运行历史成功/失败轨迹做自对比）与 `collective_knowledge`。 | 避免引入未受管外部模型算力/数据泄露，保持与所有内置算法一致的公平基线（同时与 Beagle `v0.0.2` 源码一致）。 | 在无额外外部强模型特权下保持自包含与可复现性；若需对比外部示范收益，需作为独立受控实验变量引入。 | **刻意不对齐（隔离契约）**：不引入额外未计费外部教师轨迹，仅使用本运行受管 Train 轨迹。 |
| 论文多基准混合（Multi-Benchmark Mixture / Cross-Bench Gate）与专用 Benchmark 套件 | 论文在 Terminal-Bench 2.1、TerminalWorld、WorkArena/WAI、OSWorld 2.0 及跨基准混合评测上评估通用 Harness 迁移性。 | 算法包保持 Benchmark 无关，直接运行在 CO-RSI 已内置的 `searchqa`、`aime`、`swebench`、`terminal_bench_2`、`appworld` 等基准上；上述论文专属新基准及单次运行内多基准混合评估器尚未接入。 | 独立 Benchmark 适配器归属 `corsi-adapter` 维护，多基准聚合评估器属底座评估层扩展，不耦合在算法包内。 | 不影响单 Benchmark 内的自然选择演进与仓库内算法横向对照；若要复现论文跨基准迁移表，需先补齐对应 Benchmark 与多基准评估适配。 | **Benchmark 补齐**：按 `corsi-adapter` 规范补齐 TerminalWorld、WAI、OSWorld 2.0 适配器及可选多基准组合评测套。 |

## 合理适配说明

- **确定性混合父本选择与波次去重**：完整实现原版 `mixed_high_score`（`broaden_prob` 探索宽覆盖、`parent_deepest_p` 沿最深谱系深化、其余按高分引导）与 `llm_first`（失败自动回退 `mixed_high_score`），在 `max_workers > 1` 并发波次内通过 `active_claims` 确保兄弟分支认领互不重叠的目标失败题。
- **单尝试单父本契约下的内循环重试**：当 `max_loop_iters > 1` 时，每次内迭代开启独立子尝试（`attempt-<step>` / `attempt-<step>-i<k>`）并以 `parent.snapshot_id` 为直接 `edit_base`，将先前迭代的门禁/裁判教训写入 `prior_feedback_block`；一旦 `PROMOTE` 且通过确认评测即以 `retain_update` 留存并提前结束内循环，既保留内循环自修正能力，又保证静态复杂度/局部修改预算精确对照 `parent` 且与 CO-RSI `retain_update` 留存谱系契约严格一致。
- **跨平台零外部 CLI 依赖与严格续跑**：默认组合 `darwinx_analyzer` / `darwinx_complementary_selector` / `darwinx_merge_planner` / `darwinx_verdict` + `direct_llm_patch` + `resource_guard`，无需外部 Coding Agent CLI 即可在 Windows 与 Linux 容器一致运行；全部 Archive 节点、长时记忆、失败主题与评估引用随 `commit_round` 持久化，所有阶段调用与评估使用确定性稳定键，`--resume` 会从已记录的 `eval_ids` 自动重建 `trials_by_task`，支持轮中中断后零重复扣费恢复。
- **默认超参与内部辅助机制裁剪说明**：相较 Beagle `v0.0.2` 面向大型 Coding Benchmark（如 TB2）的长程默认配置，CO-RSI 采用更轻量的默认预算（如 `total_steps=6`、`max_loop_iters=2`、`mini_eval_k_samples=1`、`confirm_k_samples=1`），并在公开配置契约外未暴露 Beagle 内部的 `gate_escalate_k` 阶梯升级、合并失败后多轮 merge repair 与 `MergeGateConfig` 细粒度效用配对器，保留可配置 `avg@k`、QD 专家归档、风险类降级与核心互补并集重组路径。
