# SkillAdam

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*SkillAdam: Adaptive Skill Optimization via Variance-Driven Edit Budgets and Momentum*（[arXiv:2609.08944](https://arxiv.org/abs/2609.08944)）
- **参考代码仓库**：[`ruc-datalab/SkillAdam`](https://github.com/ruc-datalab/SkillAdam)
- **参考版本**：commit `b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1`
- **核心参考文件**：
  - `skilladam/methods/skilladam.py` 与 `skilladam/methods/skilladam_prompts.py`（主控闭环与迭代提示词装配）
  - `skilladam/core/feedback_loop.py`（配对评估状态机、早停与断点恢复）
  - `skilladam/core/edit_budget.py`（逐题配对分差样本方差与 EMA 自适应 hunk 编辑预算）
  - `skilladam/core/momentum.py`（`MomentumTracker` 与 6 类问题追踪/违抗检测/示例状态动作）
  - `skilladam/core/diff_apply.py`（忽略不准确行号的上下文匹配、Markdown 列表 `- ` 恢复、Tier 3 意图回退与逐 hunk 失败诊断）
  - `skilladam/core/stage0.py` 与 `skilladam/core/trajectory_condenser.py`（Stage 0 冷启动 Skill 合成校验与轨迹浓缩）
  - `skilladam/core/prompts/{stage0_system_prompt,iteration_system_prompt,momentum_update_system,skill_writing_policy}.md`

### 算法原理与核心流程

SkillAdam 将 Adam 优化器的**一阶动量（Momentum）**与**二阶自适应步长（Variance-Driven Edit Budget）**迁移至 Agent Skill 文本优化空间：

```text
INIT    : 在完整 Validation 上评估初始快照 root（并校验 gate / variance_metric 指标定义）
  │
  ▼ [可选 stage0_enabled=true]
STAGE 0 : 在 stage0_size 条基线 Train 轨迹上冷启动生成初始 Skill（YAML frontmatter + Workflow /
          Error Avoidance 章节，含字数上限、防泄漏校验与 stage0_attempts 次自动修复重试）
  │
  ▼ (按 validation_mode=same_batch|disjoint 与 sampling_strategy=sequential|random 迭代)
1. ROLLOUT  : 在 Train 批次 B_train 上运行当前 Skill，经 S-05 脱敏并浓缩为结构化 Markdown 轨迹
2. BUDGET   : 根据历史方差 EMA 计算本轮最大 unified diff hunk 数：
              budget = max(minimum, round(base * (1 - clamp(ema / v_max, 0, 1))))
3. PROPOSE  : SkillProposal 综合当前 Skill、浓缩轨迹、Momentum 优化记忆、近期历史与编辑预算，
              输出 {"reasoning", "patch"} JSON，经多级上下文匹配 + Tier 3 意图回退应用补丁；
              失败时附带逐 hunk 差异诊断重试至多 patch_attempts 次，空补丁合法记为 no_change
4. GATE     : 在配对批次（same_batch 同批或 disjoint 独立 Train 批）上比较父/子快照：
              至少一个指标提升 >= min_gain 且所有指标降幅严格小于 max_drop 时准入；
              按任务逐题配对分差样本方差更新 EMA（被拒补丁同样更新 EMA）
5. MOMENTUM : IssueTracker 在决策提交后执行 5 步记忆维护（report_problem / resolve_problem /
              reopen_problem / record_attempt / report_disobedience / set_examples_state）
              并回填本轮 gate 裁决，供后续迭代避免重复试错或针对规则违抗补充正反示例
  │
  ▼
FINAL   : 满足早停（step >= min_iterations 且连续失败 >= max_failures）或轮数上限时，
          通过 finish_candidate_search 交付最后一次被接纳的 Skill 快照（若无提升则回落 root）
```

- **适用场景**：单 Skill 精细迭代优化（SearchQA、ALFWorld、SpreadsheetBench、工具调用与多步决策任务），尤其适合容易过拟合或规则膨胀、需要通过方差控制改动幅度并持续追踪未解/违抗问题的场景。
- **关键配置参数**：
  - 批与验证：`batch_size`（默认 `15`）、`validation_mode`（`same_batch` | `disjoint`）、`validation_batch_size`、`sampling_strategy`（`sequential` | `random`）、`shuffle_optimization_pool`、`include_partial_final_batch`；
  - 迭代与早停：`max_iterations`（默认 `60`）、`min_iterations`（默认 `40`）、`max_failures`（默认 `10`）；
  - Adam 预算与多指标 Gate：`base`（`4`）、`minimum`（`1`）、`beta`（`0.9`）、`v_max`（`0.05`）、`variance_metric`（默认 `correct`）、`gate`（默认 SearchQA `correct`/`f1` 规则，可按任意 Benchmark 指标自定义）；
  - Stage 0 与补丁：`stage0_enabled`（默认 `false`）、`stage0_size`（`10`）、`stage0_attempts`（`2`）、`stage0_max_words`（`300`）、`patch_attempts`（`3`）、`patch_fallback`（`true`）、`optimizer_history_turns`（`3`）、`failure_types`。
- **成本与调用量估算**（记实际主迭代轮数 $T$、批大小 $B = \text{batch\_size}$、验证批大小 $B_v = \text{validation\_batch\_size}$）：
  - **Target 任务评估次数**：根 Validation $N_{\text{val}}$ +（若启用 Stage 0：$2 \times \text{stage0\_size}$）+ `same_batch` 模式下至多 $2 T B$（`disjoint` 模式下至多 $T (B + 2 B_v)$）；坏补丁或空补丁轮不执行候选评估（最终 Sealed Test 审计另计）。
  - **Worker 模型调用次数**：（若启用 Stage 0：至多 `stage0_attempts` 次）+ 每轮至多 `patch_attempts` 次补丁提案 + `1` 次 Momentum 记忆更新。

### 演进对象（RSI 重点）

- **演进对象**：单个可编辑的 Agent Skill 文件（`skills/**/SKILL.md`，含 YAML frontmatter 与执行正文），可同时保留任意只读辅助 Skill。不修改评估器、数据集或编排器逻辑。
- **CO-RSI 角色映射**：
  - `Scope`：`recipe.yaml` 顶层声明 `scope_limit: {editable: [skill], readonly: any}`，编辑范围严格限定为 `skills/` 下单一 `SKILL.md`；
  - `Target`：冻结被测 Agent Harness（如 LiteAgent），从候选快照加载 Skill 并输出轨迹与多指标评分；
  - `Worker`：`skilladam_proposal`（Optimize，承担 Stage 0 与迭代 diff 提案）与 `skilladam_memory`（Diagnose，承担 Momentum 5 步记忆更新）均通过受管文本模型调用并统一计量。

---

## 使用

### 接入方式与对照配置

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope.editable: [skill]` 与 `orchestrator.use: skilladam`，参见 SearchQA 对照示例 [liteagent-searchqa-skilladam.yaml](../../../examples/searchqa/variants/liteagent-searchqa-skilladam.yaml)。
- **Direct Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: skilladam`、`diagnose: skilladam_memory` 与 `optimize: skilladam_proposal`（亦兼容直接按 `module`/`name` 指定 `IssueTracker` 与 `SkillProposal`）。

### 前置约束

1. **数据切分约束**：
   - `Train` 须满足至少 1 个完整批次（`same_batch` 至少 `batch_size` 题；`disjoint` 至少 `batch_size + validation_batch_size` 题）；
   - `Validation` 须非空（仅评根基线与校验指标定义，不参与调参或门禁）；`repetitions` 必须为 `1`；
   - `Test` 严格密封，仅在运行结束并通过 `--audit-final` 时执行一次。
2. **Worker 能力要求**：
   - 仅需支持 OpenAI 兼容文本对话的受管模型 Worker（Momentum 6 动作采用结构化 JSON 数组协议，不依赖外部 function-calling 工具循环）。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法**仅支持优化 `skill` 组件**（且须存在且仅存在一个可编辑的 `skills/**/SKILL.md`，允许同时挂载只读 Skill），Target 必须从当前被评估快照加载对应 Skill；
   - 若切换至非 SearchQA Benchmark，需将 `variance_metric` 与 `gate` 调整为该 Benchmark 声明的真实指标名。

### 常用命令与终态判定

```sh
# 1. 静态配置与组件自检（不发模型请求）
corsi doctor --config examples/searchqa/variants/liteagent-searchqa-skilladam.yaml --components

# 2. 启动 SkillAdam 演进并在结束后执行 Sealed Test 审计
corsi run --config examples/searchqa/variants/liteagent-searchqa-skilladam.yaml --output local_runs/searchqa/skilladam --audit-final

# 3. 中断后断点续跑（复用已提交的 Stage 0、配对评估、Momentum 记忆与 EMA 状态）
corsi run --resume --output local_runs/searchqa/skilladam --audit-final

# 4. 本地离线冒烟夹具（无需真实模型或 Docker）
uv run --no-sync python -m tests.fixtures.skilladam_searchqa_smoke .cache/skilladam-smoke --rounds 3
uv run --no-sync corsi run --recipe .cache/skilladam-smoke/recipe.yaml --output .cache/skilladam-smoke/run --offline
uv run --no-sync corsi report --output .cache/skilladam-smoke/run --format json
```

- **终态判定**：正常结束时 `reason` 为 `stream_finished`、`early_stop_consecutive_failures`、`attempt_limit` 或 `deadline`。当至少有一次候选（或 Stage 0）被接纳时，通过 `selected_search` 交付最后一次晋级版本；当所有尝试均被拒绝或为空补丁（`no_change`）时，安全回落交付 `root` 与 `baseline` 报告。

---

## 与原论文/官方仓库未完全对齐项

基于 `ruc-datalab/SkillAdam` commit `b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1` 逐项核对：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 同批 / `disjoint` Gate 所在数据划分 | 论文在部分 Benchmark 上将 `disjoint` 验证批抽自独立 `validation` 切分，或同批比较直接落于优化池 | 配对比较（`same_batch` 与 `disjoint`）全部落在受管 `Train` 切分内；独立 `Validation` 仅评根基线，不参与迭代调参，`Test` 严格密封 | 严守 CO-RSI `S-05` 三分隔离契约与 `commit_candidate_decision` 证据链 | 同批与 `disjoint` 配对门禁机制均可完整验证，且防止对留出 Validation 集过拟合 | **刻意不对齐（隔离契约）**：保持 `Validation` 不参与内部调参的红线 |
| LLM 轨迹压缩器（`trajectory_compression="llm"`）与分 Benchmark 私有示例资源 | 原仓库对 ALFWorld / DeepPlanning / SpreadsheetBench 额外提供基于 LLM 的 150–350 词轨迹摘要器及各 Benchmark 专属示例 Markdown | 统一使用与上游 `trajectory_condenser.py` 对齐的确定性结构化 Markdown 轨迹浓缩器，支持通过 `vendor_prompt` / `metric_interpretation` / `benchmark_domain_info` 注入领域上下文 | 降低非必要辅助模型开销，保持通用算法包与具体 Benchmark 解耦 | 对 SearchQA 等短/中轨迹任务基本等价；对超长多轮轨迹任务，确定性截断可能略逊于专门 LLM 摘要 | **Benchmark 补齐** / 可选扩展：按需在算子侧增加可选 `trajectory_compression="llm"` 开关 |
| Momentum 6 动作调用通道 | 原仓库通过 Provider 原生 function calling（`build_momentum_tools`）多轮调用 6 个工具 | 采用等价的 6 动作结构化 JSON 数组单轮协议（`report_problem` / `resolve_problem` / `reopen_problem` / `record_attempt` / `report_disobedience` / `set_examples_state`），兼容任意 OpenAI 兼容文本 Worker | CO-RSI 通用模型 Worker 契约为无状态纯文本消息调用，避免绑定特定厂商 tool-calling 语义 | 6 类状态更新字段、违抗检测与示例状态追踪语义完全一致 | 合理适配（若未来底座提供统一受管 tool-calling 能力可无缝复用 `MomentumTracker`） |
| 论文内置 SearchQA / DeepPlanning / OfficeQA 切分与归一化脚本 | 论文脚本自带冻结数据清单与专属归一化器（如冠词先于标点） | 复用 CO-RSI `adapters/benchmarks/` 下已有 Benchmark（`searchqa`、`alfworld`、`spreadsheetbench` 等） | Benchmark 接入由 `corsi-adapter` 独立治理，不耦合在算法包内 | 个别标点/连字符边界分值可能与论文脚本有微小差异 | **Benchmark 补齐**：按 `corsi-adapter` 规范独立接入对应 Benchmark 变体 |

---

## 合理适配说明

1. **多级容错 Diff 与单文件路径安全**：
   - 完整移植上游 `diff_apply.py` 的上下文行定位（忽略 LLM 不准确的 `@@` 行号）、空白修剪、Markdown `- ` 列表符恢复、Tier 3 纯增/纯删意图回退与逐 hunk 失败诊断反馈；同时显式校验 diff 文件头只能指向当前可编辑的目标 Skill（或规范别名 `SKILL.md`），防止越界编辑。
2. **向后兼容与正式内置统一**：
   - `config.prepare()` 同时接受注册短名（`skilladam_memory` / `skilladam_proposal`）与直接 `module`/`name` 绑定；`MomentumTracker` 与 `IssueTracker` 同时支持完整 6 动作协议及旧版扁平 JSON 行格式；
   - 编排器声明 `RETIRES_ORCHESTRATOR_SEED = True`，统一从 `loop.run_seed` 派生洗牌与随机采样种子；`SkillAdamCheckpoint` 保持同运行断点续跑并拒绝跨运行直接导入轮次状态（引导选择 candidate 检查点）。
