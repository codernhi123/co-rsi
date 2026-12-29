# Harness²

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*HARNESS²: Recursive Agent Harnessing for an Open World*（Ruiyao Xu, Yanfei Chen, Zhongying CuiZhu, Bhavana Dalvi Mishra, Yifei Ming, Han Yu, Rujun Han, Chen-Yu Lee, and Tomas Pfister; Northwestern University & Google Cloud AI Research, 2026, [arXiv:2610.14224v1](https://arxiv.org/abs/2610.14224)）
- **参考代码仓库**：[google-research/harness2](https://github.com/google-research/harness2)（Apache-2.0 License）
- **参考版本**：`main`（commit `6868817`）
- **核心参考文件**：
  - `harness2/core/recursion.py`（Parallel 与 Sequential 两类任务级递归、阶段验证重试与回退）
  - `harness2/core/prompts.py`（INV/DOM 角色编辑器、并行/串行 Composer、匿名盲选 Selector 与 Experience Reflector 提示词协议）
  - `harness2/core/selection.py`（确定性匿名化洗牌、单候选跳过盲选、盲选回退与反思蒸馏）
  - `harness2/core/library.py`（按域组织的 Harness Improvement Library $\mathcal{R}_t$、`EXPERIENCE.md` 与 `INDEX.md`）
  - `harness2/core/tree.py`（8 组件可编辑面校验、自动技能触发线修补 `autotrigger`、diff 摘要与行级 Jaccard 多样性）
  - `harness2/core/context.py`（无真值证据组织与 `GRADER_VERDICT_MARKERS` 防泄露哨兵）
  - `harness2/core/schedule.py`（确定性分域任务流顺序与跨任务库推进）

### 算法原理与核心流程

Harness² 面向**无真值标签（Label-Free）的开放世界任务流**，通过**两级耦合递归**同时演进“执行当前任务的 Harness（Execution Harness $\mathcal{H}$）”与“指导未来如何改写 Harness 的元改善库（Improvement Harness $\mathcal{R}_t$）”：

```text
INIT: [offline 模式] 在 Validation 上评估初始基线 H_0；按 domain + run_seed 构造确定性任务流 q_1, ..., q_T
  │
  ▼ (对每道任务 q_t，始终从共享基线 H_0 出发，结合同域经验库 R_t 演进)
1. BASE ROLLOUTS : 在 q_t 上执行 k 次基线参考运行 B = {base1..basek}（严格剥离分数与评判结论）
2. TASK-LEVEL RECURSION（二选一）：
   ├─ Parallel (agg) : 并发提出 k 个 INV（过程/工具/校验）与 k 个 DOM（领域知识/技能）候选
   │                   → 静态校验 + CO-RSI Filter（失败携带报错与 diff 重试最多 stage_attempts 次）
   │                   → 并发 Probe 这 2k 个候选获取行为对照 P
   │                   → 并发运行 k 个独立 Composer（agg1..aggk）选择性融合/采纳/KEEP_BASE → 执行得到 k 个终选结果
   └─ Sequential (seq): 串联 k 轮，从 H^(0)=H_0 起，每轮基于历史 E^(r-1) 提出 inv{r}/dom{r}
                        → Probe → Compose 检查点 c{r}（可跨轮融合/复现旧检查点/采纳/KEEP_BASE）→ 执行并累积历史
3. BLIND SELECTION : 丢弃无产出的候选；k=1 跳过盲选直采，k>1 对匿名洗牌产出按 6 项优先级标准盲选 H_t*
4. HARNESSING-LEVEL RECURSION（Experience Reflector）:
   审阅完整任务记录 D_t（基线、全部候选 diff/轨迹/决策与采纳结果），输出 <edits> 逐组件归因
   （helped / hurt / no observed effect / confounded）与至多 1 条可迁移教训 <experience>（或 NO_ENTRY）；
   仅当 cue/lesson/evidence 均有效且无评判器哨兵时，将 (H_t*, EXPERIENCE.md) 写入域经验库 R_{t+1}
5. [offline 模式] 按 eval_every 周期在 Validation 上验证采纳快照；流末若开启 consolidate_library，
   基于全部累积经验库 R_N 蒸馏合并出通用部署快照 H_lib 并验证，按 Validation 标量分交付最优快照
```

- **适用场景**：跨多领域、多步骤工具调用与复杂交付物生成的开放世界 Agent 任务（代码开发、网页交互、办公文档与数据分析、法律/专业检索推理等），尤其适合训练反馈缺少精细验证器、或希望将跨任务改写经验沉淀为可复用技能/脚本/护栏库的场景。
- **成本与调用量估算**（记处理任务数为 $T \le \text{max\_tasks}$、递归预算为 $k$、验证集题数为 $N_{\text{val}}$、开启 `enable_composition: true` 与 `enable_library: true`）：
  - **Target 任务评估次数**：
    - 每道任务固定 **$4k$ 次单题 Train rollout**（$k$ 次 Base + $2k$ 次 Candidate Probe + $k$ 次 Composed Final）；
    - `online` 模式全程约 $4kT$ 次单题 Train 评估；
    - `offline` 模式另计 Validation 评估：$(1 + N_{\text{adopted\_val}} + \mathbb{I}[\text{consolidate}]) \times N_{\text{val}}$ 次（`repetitions > 1` 按倍放大；`--audit-final` Sealed Test 另计）。
  - **Worker 模型调用次数**（每道任务，不含 `stage_attempts` 失败重试）：
    - $2k$ 次 Propose + $k$ 次 Compose（若关闭 `enable_composition` 则省去 $k$ 次）+ $\mathbb{I}[k > 1]$ 次匿名盲选 + $1$ 次 Experience Reflector；
    - 流末若开启 `consolidate_library` 且库非空，另计 $1$ 次 Library Consolidation 调用。

### 演进对象（RSI 重点）

- **双重演进对象**：
  1. **Execution Harness $\mathcal{H}$**：面向多组件文件树（对应论文 C1–C8：系统提示词、护栏、长期记忆、工具指南、子代理、按需技能 `skills/<name>/SKILL.md`、确定性 Python 脚本与工具循环 Hook/Plugin），覆盖 CO-RSI 全部 6 类组件（`prompt` / `skill` / `tool` / `plugin` / `code` / `config`）。
  2. **Improvement Harness $\mathcal{R}_t$**：模型权重、阶段提示词与决策规则保持冻结，跨任务持续演进按域组织的 **Harness Improvement Library**（保留完整采纳快照引用、`EXPERIENCE.md` 与 `INDEX.md`），经 `commit_round` 与 `Harness2Checkpoint` 持久化并支持断点恢复。
- **CO-RSI 角色映射**：
  - `Scope`：开放全组件边界（`scope_limit: {editable: any, readonly: any}`），由 `ScopeGuard` 强制执行路径权限，并叠加 Harness² 静态不变式校验（always-on 字符上限、`SKILL.md` frontmatter 与触发线、Python 语法编译、JSON/Hook schema、脚本引用存在性及 `GRADER_VERDICT_MARKERS` 防泄露哨兵）与 CO-RSI `Filter`（`resource_guard`）。
  - `Target`：冻结执行模型与容器环境；单题 Train rollout 经 S-05 脱敏后再剥离全部 `scores`、`status` 与 `public_feedback`，确保所有模型会话严格 Answer-Free。
  - `Worker`：`diagnose/harness2_proposer` 承载 Propose 会话，并拆分为四个扩展只读角色：`composer/harness2_composer`（Compose）、`blind_selector/harness2_blind_selector`（Blind Select）、`reflector/harness2_reflector`（Experience Reflect）与 `consolidator/harness2_consolidator`（Consolidate）；`optimize/harness2_editor` 确定性物化编辑（含可选 `autotrigger_skills` 自动补齐技能触发线，纯文本计划时自动回退至 `LLMPatchMutator`）。

## 使用

### 接入方式

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope` 与 `orchestrator.use: harness2`，参见 SearchQA 对照示例 [liteagent-searchqa-harness2.yaml](../../../examples/searchqa/variants/liteagent-searchqa-harness2.yaml)。
- **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: harness2`、`diagnose: harness2_proposer`、`composer: harness2_composer`、`blind_selector: harness2_blind_selector`、`reflector: harness2_reflector`、`consolidator: harness2_consolidator`、`optimize: harness2_editor` 与 `filter: resource_guard`。

### 前置约束

1. **数据切分约束**：
   - `Train` 必须非空，作为 Harness² 无真值演进任务流（执行过程中绝不向模型暴露 Train 分数或评判器反馈）；
   - `mode: offline`（默认）要求 `Validation` 非空，仅用于编排器层的标量指标选版（严守 S-05，绝不向任何模型暴露 Validation 逐题内容或分数）；`mode: online` 允许纯 `Train` 运行（无需 Validation），交付最终采纳/合并快照并输出 `online_base_score` 与 `online_adopted_score`；
   - `Test` 严格密封，仅由 `--audit-final` 最终审计执行。
2. **Worker 能力要求**：
   - 默认路径仅需标准 OpenAI 兼容文本模型 Worker（无需外部 OpenCode / Claude CLI），跨 Linux/Windows 通用；开启 `propose_workers > 1` 或 `rollout_workers > 1` 并发时，需在 `loop.scheduling.quotas.{search.frontier,compute.slots}` 中配置不小于最大并发数的配额。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法面向**多组件全栈 Harness 演进**（提示词、按需技能、辅助脚本/工具、Hook/配置均可演进）；
   - 修改非 `prompts/`、`skills/` 路径（如 `tools/`、`runtime/`、`agent.yaml`、`hook.json`）时，须启用 `target.runtime.trusted_model_gateway: true`。

### 常用命令

准备好 Python 环境（`.venv`）、数据与模型凭据（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`）后执行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
# 1. 静态组件与配置自检（不发模型请求）
corsi doctor --config examples/searchqa/variants/liteagent-searchqa-harness2.yaml --components

# 2. 启动演进并在结束时执行 Sealed Test 最终审计
corsi run --config examples/searchqa/variants/liteagent-searchqa-harness2.yaml --output local_runs/searchqa/harness2 --audit-final

# 3. 断点续跑（复用已提交调用、评测与计量）
corsi run --resume --output local_runs/searchqa/harness2 --audit-final

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/harness2 --format json
```

### 成功与正常淘汰判定

- 运行正常结束时，`reason` 为 `stream_finished`、`attempt_limit`、`budget_exhausted`、`deadline` 或 `evaluation_only`（`loop.max_attempts: 0`），`selected_version` 非空；报告同时给出 `online_base_score`、`online_adopted_score` 与各域 `library_entries` 统计。
- 单阶段出现 `KEEP_BASE`（证据不支持改动）、验证失败触发重试或耗尽 `stage_attempts` 后回退（`fell_back: true`）、以及 Experience Reflector 返回 `NO_ENTRY`（证据不足时不写入经验库）均属 Harness² 正常保护机制，而非运行异常。

### 关键配置参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `recursion_mode` | `parallel` | 任务级递归形态：`parallel`（别名 `agg`）或 `sequential`（别名 `seq`） |
| `k` | `1` | 任务级递归预算（每题 $4k$ 次 rollout、$3k$ 次编辑阶段；$k=1$ 跳过盲选，$k>1$ 启用匿名盲选） |
| `mode` | `offline` | `offline`（Train 流演进 + Validation 标量选版）或 `online`（纯 Train 流，记录 `online_*_score`） |
| `max_tasks` / `per_domain_max_tasks` | `4` / `false` | 最多处理的 Train 流任务数（同时受 `loop.max_attempts` 相对分支增量约束）；开启 `per_domain_max_tasks: true` 时改为按每域上限截取（对齐原仓库 `schedule.task_stream`） |
| `stage_attempts` | `2` | 单个 Propose/Compose 阶段校验失败时的最大尝试次数（含重试，对齐原仓库 `STAGE_ATTEMPTS=2`） |
| `propose_workers` / `rollout_workers` | `1` / `1` | Propose/Compose 与 Base/Probe/Final 的并发度（$>1$ 时由 `validate_loop` 校验 `loop.scheduling` 配额） |
| `enable_library` | `true` | 是否启用 Harnessing-Level 经验反思与域经验库读写（设为 `false` 复现论文 Table 3 `w/o library`） |
| `enable_scoping` | `true` | 是否拆分 INV/DOM 角色编辑器（设为 `false` 复现论文 Table 3 `w/o scoping`） |
| `enable_composition` | `true` | 是否执行 Compose 阶段（设为 `false` 复现论文 Table 3 `w/o composition`） |
| `consolidate_library` | `true` | 流末是否从累积经验库 $\mathcal{R}_N$ 蒸馏通用部署 Harness（便于 `offline` 模式静态部署与验证） |
| `eval_every` | `1` | `offline` 模式下每隔多少道任务在 Validation 上验证采纳快照（`0` 表示仅验证流末合并快照） |
| `shuffle` / `domain_field` | `true` / `null` | 是否按 `loop.run_seed` 对域与任务确定性洗牌；`domain_field` 指定 `public_input` 中的域字段名 |
| `always_on_max_chars` / `autotrigger_skills` | `24000` / `true` | Always-on 文本总字符上限（对齐 OpenCode 24,000）与自动补齐缺失技能触发线开关 |
| `verify_python_syntax` / `verify_json_and_hooks` / `verify_skill_frontmatter` / `verify_script_refs` | 全 `true` | 静态校验开关：Python 编译、JSON/Hook schema、技能 frontmatter/触发线、脚本引用存在性 |
| `forbid_grader_verdicts` / `forbid_template_braces` | `true` / `false` | 防评判器标记哨兵；可选 Jinja `StrictUndefined` 花括号检查 |
| `max_evidence_chars` / `max_trace_chars` / `max_deliverable_chars` / `max_diff_chars` | `24000` / `4000` / `4000` / `4000` | 传给模型会话的总证据、单条轨迹、单条交付物与单个 diff 字符预算（当 `k > 1` 候选池较大时建议适当调高 `max_evidence_chars`） |

## 与原论文/官方仓库未完全对齐项

基于参考仓库 [google-research/harness2（commit `6868817`）](https://github.com/google-research/harness2) 与论文 `arXiv:2610.14224v1`，以下项因框架底座边界、公平隔离契约或独立 Benchmark 归属存在差异：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 多轮交互式 Agentic Improver / Selector 会话（OpenCode / Claude CLI） | 原实现为每次 Propose、Compose、Blind Select 与 Experience Reflect 启动多轮 Agentic CLI 会话，将 `context/` 全量文件树挂载到工作区，允许模型按需 grep 超长轨迹与库条目并原地编辑 `context/harness/`。 | CO-RSI 通过确定性编排器将剥离分数的任务、当前/基线/采纳 Harness 文件、有界轨迹/交付物、重基线候选 diff 与域库上下文（最近 `max_library_entries_in_prompt` 条、单文件 1,200 字符预览）组装后，经受管 `harness2_proposer` + 四个只读角色（`harness2_composer`、`harness2_blind_selector`、`harness2_reflector`、`harness2_consolidator`）+ `harness2_editor` 完成单轮结构化推理与受 `ScopeGuard` 约束的文件落盘。 | 框架尚缺带会话压缩、受管工具回调与 `--resume` 精确计量的长生命周期 Agentic Coordinator/Editor 原语（见 `GAP-004`）。 | 对中小规模 Harness 与常规轨迹影响有限；对数十万字符级超长轨迹、大型经验库、或 `k > 1` 多候选池（受 `max_evidence_chars` 截断）不如多轮按需检索细致。 | **底座能力补齐**：补齐 `GAP-004`（长生命周期受管 Agentic Coordinator/Editor 协议），在沙箱工作区内直接挂载 `context/` 并支持多轮文件浏览与编辑。 |
| 单次评估调用动态指定 $k$ 次重复采样与独立种子 | 原实现直接并发启动 $k$ 次独立 Executor 容器获取基线分布 $\mathcal{B}=\{e_1^0,\dots,e_k^0\}$。 | 在 `evaluation.repetitions == 1` 时，编排器对同一任务连发 $k$ 次带稳定键 `t{step}:base{i}` 的受管 `runtime.evaluate` / `submit_evaluation` 调用。 | `runtime.evaluate` 暂不支持按单次调用覆写 `repetitions` 与随机种子（见 `GAP-006`）。 | 功能语义等价，仅在报告中记录为 $k$ 条单题评测而非单份聚合报告。 | **底座能力补齐**：补齐 `GAP-006`（`runtime.evaluate` 支持按调用覆写 `repetitions` 与 `seed`）。 |
| 独立控制面 LLM 会话（Blind Selection 与 Experience Reflector） | 原实现为 Selector 与 Experience Reflector 使用独立于候选编辑尝试的控制面通道（`channels["selector"]`），不依赖候选尝试账本。 | 编排器通过 `control=True` 尝试调用 `blind_selector/harness2_blind_selector` 与 `reflector/harness2_reflector` 承载盲选与反思，锚定到基线快照后以 `no_change` 收口（在无 Validation 报告的 `online` 模式或未验证中间检查点上通过 `require_parent_evaluation=False` 记录合法 `no_change` 终态，确保零孤儿尝试）。 | 内核目前仅向 `Diagnose`/`Optimize` 注入受管模型并要求挂靠 `Attempt` 账本（见 `GAP-008`）。 | 对算法演进效果无实质影响，仅在归档中产生 `control=True` 尝试记录，且默认复用同一 Worker 模型。 | **底座能力补齐**：补齐 `GAP-008`（独立于候选账本的受管控制面模型调用原语与角色级模型路由）。 |
| 在测试集流上逐题在线适应（Test-Time Online Adaptation） | 论文主实验在测试集任务流上逐题执行 $4k$ 次 rollout 与 $3k$ 次编辑，为每道测试题现场定制并提交 $\mathcal{H}_t^\star$ 的产出。 | `online` 与 `offline` 模式均在 `Train` 任务流上忠实执行无真值逐题在线适应并记录 `online_base_score` vs `online_adopted_score`；`offline` 模式通过 Validation 挑选采纳快照或流末 Library Consolidation 快照交付单一冻结快照供 Sealed Test 审计。 | 依据 CO-RSI S-05 三分评估引擎规约，Sealed Test 严格隔离且只能对单一冻结快照单次评估，禁止在测试集上触发演进或读取测试轨迹。 | 测试时静态部署泛化（类似论文 Figure 7 的库迁移/直接编辑设定）通常略低于逐题现场 4k-rollout 定制上限，但保证了与所有 CO-RSI 离线/在线算法在 Sealed Test 上的公平可比。 | **刻意不对齐（隔离契约）**：保持 Sealed Test 冻结单快照审计，同时保留 Train 流上的 `online_base_score` / `online_adopted_score` 作为流式在线适应观测指标。 |
| 论文三个专业基准（WorkBuddy-Bench、JobBench、Harvey LAB）及 OpenCode/Codex 专属容器渲染器 | 原仓库内置上述三个基准的容器执行桥接、二进制交付物文本/图像渲染器及基准专属 `BenchPrompts`。 | 算法包保持 Benchmark 无关，可直接运行在 CO-RSI 已内置的 `searchqa`、`terminal_bench_2`、`swebench` 等基准上，并通过 `work_description` / `domain_word` / `deliverable_word` 配置任务描述。 | 独立 Benchmark 与执行适配器归属 `corsi-adapter` 单独管理，不耦合在算法包内。 | 不影响算法核心协议在现有 CO-RSI 基准上的验证与对比；若需复现论文三基准原表数值需另行接入对应适配器。 | **Benchmark 补齐**：按 `corsi-adapter` 规范分别接入 WorkBuddy-Bench、JobBench 或 Harvey LAB 适配器。 |

## 合理适配说明

- **洁净室提示词与结构化编辑契约**：在不逐段照搬上游源码的前提下，完整保留论文 Appendix H 中 INV/DOM 角色边界、证据决策优先级（Divergence > 重复失败 > 可见风险）、Composer 分布权衡与空交付 UNSAFE 规则、盲选 6 项有序准则以及 Reflector 4 级归因裁决（`helped` / `hurt` / `no observed effect` / `confounded`）与 `NO_ENTRY` 门槛，并通过 `<notes>` + fenced JSON 契约使受管 `Harness2Editor` 零额外 LLM 调用完成文件落盘（模型仅输出自然语言计划时自动回退 `LLMPatchMutator`）。
- **流末经验库蒸馏（`consolidate_library`）**：针对 CO-RSI 最终交付单一冻结快照的契约，在 `offline` 模式流末增加可选的 Library Consolidation 步骤，从各域累积的 `EXPERIENCE.md` 与采纳快照中剥离单题事实、合并通用组件，并与各题采纳快照及基线一起通过 Validation 标量分竞争选优。
- **跨 Harness 布局兼容**：`surface.py` 同时识别 OpenCode（`systemprompt.md`/`guardrails.md`/`LongTermMEMORY.md`/`tool_descriptions/tool_guidance.md`/`skills/*/SKILL.md`/`scripts/*.py`/`plugin/*.ts`）、Codex（`AGENTS.md`/`.agents/skills/*/SKILL.md`/`.codex/hooks.json`）与 CO-RSI `LiteAgent`（`prompts/*.md`/`skills/*/SKILL.md`/`tools/*.py`/`hook.json`）布局，并将 Jinja `StrictUndefined` 花括号检查设为可选开关（`forbid_template_braces: false`），避免误伤非 Jinja 提示词模板。
- **受管并发与非协作测试桩兼容**：`propose_workers > 1` 与 `rollout_workers > 1` 走 CO-RSI 原生 `submit_compute` / `submit_edit` / `submit_evaluation` / `wait_any` 并发调度（受 `validate_loop` 校验）；当在 `direct_evaluation` 离线单进程测试桩下运行时自动降级为顺序评测，保持确定性结果一致。
