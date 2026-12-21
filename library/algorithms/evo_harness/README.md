# Evo-Harness

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*EVO-HARNESS: Context-to-Harness Skill Compilation for Self-Evolving Agents*（Wei et al., 2026, [arXiv:2608.15071v2](https://arxiv.org/abs/2608.15071)）
- **参考代码仓库**：[A-EVO-Lab/a-evolve（`release/evo-harness` 分支）](https://github.com/A-EVO-Lab/a-evolve/tree/release/evo-harness)
- **核心参考文件**：
  - `evo_harness/tau_bench.py`（Propose + Topic Curator + General Curator 主循环与解析器）
  - `evo_harness/terminal_bench.py`（失败/成功反思提示词、轨迹信号提取与压缩、消融模式）
  - `evo_harness/cl_bench.py`（跨任务通用技能策展与技能选择）
  - `agent_evolve/contract/workspace.py`（`SKILL.md` YAML frontmatter 工作区契约）

### 算法原理与核心流程

Evo-Harness 在冻结 Solver（Target）参数的前提下，通过 **Context-to-Harness Skill Compilation** 将单次执行轨迹与环境/判分器公开反馈编译为两级可复用技能库（Two-Level Skill Harness）：

1. **Task-Type / Topic Skills（领域局部技能）**：针对特定任务类型、工具接口或业务流程的具体规则与避坑指南。
2. **Cross-Task / General Skills（跨任务通用策略）**：跨多个失败任务提炼出的通用规划、验证、恢复与工具调用策略。

每个训练批次（batch）按如下闭环演进：

```text
Train Batch 执行 -> 逐题反思与提案 (Reflect / Propose)
                 -> 按 Topic 策展合并 (CompileTaskType: ACCEPT / MERGE / SKIP)
                 -> 跨任务通用技能策展 (CompileCrossTask: NEW / UPDATE / DELETE)
                 -> Filter 校验 -> 无条件更新当前版本 current
                 -> [offline 模式] 周期性 Validation 评估追踪 best
```

- **适用场景**：任务具有可复用的操作结构、工具调用规程、验证步骤或领域约束（如问答检索、工具调用、命令行、代码修复、网页交互等）。
- **成本与调用量估算**（记单轮 batch 大小为 $B$、失败率为 $f$、总 batch 步数为 $S = \text{num\_epochs} \times \lceil N_{\text{train}} / B \rceil$、每批涉及的不同 topic 数为 $T$）：
  - **Target 评估任务次数**：
    - `online` 模式：$S \times B$ 次 Train 任务评估；
    - `offline` 模式：$S \times B$ 次 Train 任务评估 + $\bigl(1 + \lfloor S / \text{eval\_steps} \rfloor\bigr) \times N_{\text{val}}$ 次 Validation 任务评估（重复次数 `repetitions > 1` 时按倍放大；最终 Sealed Test 审计另计）。
  - **Worker 模型调用次数**（每批）：
    - 默认 `do_propose: true, evolve_all: false`：约 $f \cdot B$ 次反思调用 + 至多 $T$ 次 Topic Curator 调用 + 至多 $1$ 次 General Curator 调用（当失败数 $\ge \text{min\_general\_failures}$ 时）；
    - 开启 `evolve_all: true` 时，反思调用增至 $B$ 次；关闭 `do_propose: false`（No Propose 消融）时，跳过反思与 Topic 策展，仅保留 General Curator。

### 演进对象（RSI 重点）

- **演进对象**：外部技能库（`skills/` 目录下的 Markdown `SKILL.md` 文件，包含 YAML frontmatter 与分节操作指南，以及可选索引 `skills/SKILL_TREE.md`）。不修改 Solver 模型权重、系统源码或评判器。
- **CO-RSI 角色映射**：
  - `Scope`：仅开放 `skills/**` 可编辑（`scope_limit` 约束 `scope.editable: [skill]`、`scope.readonly: []`）；
  - `Target`：冻结模型与 Harness 内核，执行任务并自动加载快照中的 `skills/` 资源；
  - `Worker`：纯模型结构化调用（`required_capabilities = ("model",)`），承担逐题反思（`evo_harness_reflection`）与两级技能策展（`evo_harness_curator`）。

## 使用

### 接入方式

- **Experiment 单文件配置**：设置 `target.kind: agent`、`scope.editable: [skill]` 与 `orchestrator.use: evo_harness`，参见 SearchQA 对照示例 [liteagent-searchqa-evo-harness.yaml](../../../examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-evo-harness.yaml)。
- **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，绑定 `orchestrator.use: evo_harness`、`diagnose: evo_harness_reflection`、`optimize: evo_harness_curator` 与 `filter: resource_guard`。

### 前置约束

1. **数据切分约束**：
   - `Train` 必须非空；
   - `mode: offline`（默认）要求 `Validation` 非空（用于追踪并交付最佳版本 `best`）；`mode: online` 不要求 `Validation`，在 Train 流上边测边更新并交付最终 `current`；
   - `Test` 严格密封，仅由框架最终审计入口（`--audit-final`）执行。
2. **Worker 能力要求**：
   - 仅需支持文本对话调用的受管模型 Worker（无需文件编辑 Agent 工具或自指 `candidate_snapshot`）。
3. **Target 与 Scope 边界**：
   - **当接入具体数据集或新 Benchmark 进行测试时，注意该算法仅支持优化 `skill` 组件**（`scope.editable: [skill]`、`scope.readonly: []`，`Scope` 仅允许编辑 `skills/**`，配置 `prompts/` 或源码路径会在装配期被直接拒绝）；
   - Target 必须能实际加载快照中的技能文件（`LiteAgent` 默认使用 `skill_layout: flat` 自动发现 `skills/<name>/SKILL.md` 并提供 `read_skill` 工具）。

### 常用命令

准备模型凭据（`MODEL_NAME`、`WORKER_MODEL_NAME`、`OPENAI_API_KEY`、`OPENAI_BASE_URL`）、数据、Docker 与 Broker 后执行：

```sh
# 1. 静态组件与配置自检（不发模型请求）
corsi doctor --config examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-evo-harness.yaml --components

# 2. 启动演进并在结束时执行 Sealed Test 最终审计
corsi run --config examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-evo-harness.yaml --output local_runs/searchqa/evo_harness --audit-final

# 3. 断点续跑（复用已提交调用、评测与计量）
corsi run --resume --output local_runs/searchqa/evo_harness

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/evo_harness --format json
```

### 成功与正常淘汰判定

- 运行正常结束时，`reason` 为 `stream_finished`（或受预算/步数上限触发 `attempt_limit` / `deadline`），`selected_version` 非空；`offline` 模式下所选版本具备完整 Validation 评估，开启 `--audit-final` 时具备完整 Test 评估。
- 单个 batch 出现 `no_change`（例如该批任务全通过、反思均输出 `ACTION: NONE` 或 Curator 均 `SKIP` / `NO_PATTERNS`）或 `rejected_filter` 属于正常策略淘汰，不代表运行失败；若出现 `failed` 尝试，需检查对应阶段日志与模型连通性。

### 关键配置参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `mode` | `offline` | `offline`（Train 演进 + Val 选 `best`）或 `online`（Train 流式更新，交付 `current` 并记录 `online_score`） |
| `num_epochs` / `batch_size` | `1` / `16` | 遍历 Train 的轮数与每批任务数（论文 Appendix F 默认 `batch_size=16`） |
| `eval_steps` | `1` | `offline` 模式每隔多少步做一次 Validation（总步数上限由 `loop.max_attempts` 控制） |
| `shuffle` | `true` | 是否按 `loop.run_seed + epoch * 1000` 洗牌 Train 序列（默认 `run_seed=42`） |
| `success_threshold` | `0.0` | 正常评分且主指标严格大于该阈值视为 PASS |
| `max_skills_per_topic` / `max_general_skills` | `5` / `5` | 每个 topic 与通用技能库的硬容量上限（论文 Appendix F 默认均为 5） |
| `min_general_failures` | `2` | 触发 General Curator 所需的单批最少失败任务数 |
| `feedback_level` | `standard` | 反馈粒度：`minimal`、`standard` 或 `full`（对应论文 Section 4.6） |
| `do_propose` / `evolve_all` | `true` / `false` | `do_propose: false` 对应 No Propose 消融；`evolve_all: true` 对通过任务也提取可迁移技能 |
| `enable_topic_skills` / `enable_general_skills` | `true` / `true` | 分别关闭可复现论文 Table 3 的 General Only / Topic Only 消融 |
| `skill_layout` / `write_skill_tree` | `flat` / `false` | `flat` 输出 `skills/topic--<topic>--<name>/SKILL.md` 与 `skills/general--<name>/SKILL.md` 适配 LiteAgent；`nested` 输出原仓库嵌套目录 |
| `max_failed_summaries` / `max_evidence_chars` | `30` / `null` | 传入 General Curator 的最大失败摘要条数与单题证据字符上限 |

## 与原论文/官方仓库未完全对齐项

基于参考仓库 [A-EVO-Lab/a-evolve（`release/evo-harness` 分支）](https://github.com/A-EVO-Lab/a-evolve/tree/release/evo-harness)，以下项因框架底座边界、公平隔离契约或独立 Benchmark 归属存在差异：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 任务前独立 LLM Selector 与 Eager Prompt Injection（`Select` + `Inject`） | 论文 Algorithm 1 第 5–6 行及官方仓库各管道：每道题执行前，由独立 Selector 模型（论文使用 Claude Sonnet 4.5）根据当前任务描述从 `skills/topic/` 筛选相关技能子集，再将选中技能的**完整正文**与 `general` 技能直接拼入 Solver system prompt（Train/Val/Test 行为一致）。 | `LiteAgent` 内置 `rails/skills.py` 仅将全部 `skills/*/SKILL.md` 的 `name: description` 摘要列表拼入 system prompt，由 Solver 自主调用 `read_skill(name)` 按需读取正文（对应原仓库 `terminal_bench.py` 中非默认的 `lazy_load=True` 模式）。 | 框架当前不在 Target 执行每道题前提供跨 Train/Val/Test 统一的算法侧任务前技能选择与正文动态注入钩子（见 `GAP-001`）。 | 弱模型或短轮次任务可能不会主动调用 `read_skill`，导致演化出的技能未被实际读入上下文，从而削弱演进收益；此外缺少外部 Selector 的过滤，技能数增多时摘要列表本身也会占用一定上下文。 | **底座能力补齐**：在 Target/Harness 适配层（如 `LiteAgent` 的 `skills` Rail）增加跨 Train/Val/Test 一致的可选 `eager_select` 注入模式与 Selector 调用，并纳入受管计量与快照身份约束（见 `GAP-001`）。 |
| Solver 原对话内联反思（In-Context Continuation） | 原仓库 `cl_bench.py`、`terminal_bench.py`、`swe_bench.py` 在 Solver 执行完毕后，直接延续 Solver 的原多轮对话上下文追加 `PROPOSE_SKILL_PROMPT` 追问反思；仅 `tau_bench.py` 采用独立 LLM 调用反思。 | CO-RSI 将 Target 执行与 Worker 诊断解耦：Train 评估仅向算子提供 `output`、`public_feedback` 与事件级 `trace`，由 `EvoHarnessReflector` 将压缩轨迹和反馈信号交给受管 Worker 独立反思。 | Target 与 Worker 角色分离（可能运行在不同模型或隔离容器内），当前评估反馈通道不向 Worker 暴露可续接的完整 Solver 原生对话态（见 `GAP-002`）。 | 压缩后的事件级轨迹会损失部分 Solver 中间推理链与原始上下文细节，在长上下文推理类任务（如 CL-Bench）中反思与提案的精准度可能弱于原对话续接。 | **底座能力补齐**：扩展 Target/评估归档在 Train 公开反馈中可选导出脱敏后的完整 Solver 对话 `messages`，由 `EvoHarnessReflector` 在 `invoke_worker` 中直接续接反思（见 `GAP-002`）。 |
| 在测试集流上边测边学（Test-Time Online Evolution） | 论文主实验在 Benchmark 测试集任务流上按 batch 顺序执行、即时反思编译并更新技能库，报告整条测试流的累计通过率；论文 4.5 节另行验证了 Train-Split Transfer。 | `online` 模式在 Train 任务流上执行边测边更新并统计 `online_score`；默认 `offline` 模式对应论文 4.5 节 Train-Split Transfer，在 Train 演进、Validation 选 `best`，最终由框架审计入口在 Sealed Test 上单次冻结评估。 | 依据 CO-RSI S-05 三分评估引擎规约，Sealed Test 严格隔离，绝不向模型暴露任何反馈或触发演进。 | 依据论文 Figure 5（SWE-bench Lite），Train-Split Transfer 相对 No-Evolve 仍有显著提升（68.8% → 73.4%），但通常略低于测试流原位在线更新（75.0%），因为无法利用测试集局部的实时分布偏移与失败反馈。 | **刻意不对齐（隔离契约）**：保持 Sealed Test 隔离，确保所有算法在统一基准下公平可比。 |
| 原仓库 5 个 Benchmark 专属管道与 Self-Generated LLM Judge | 官方仓库内置 CL-Bench、Terminal-Bench 2、SWE-bench Lite、τ-bench、WebArena-Infinity 五个专属执行与评分脚本，并在部分消融中提供无真值 Self-Generated LLM Judge。 | 算法包保持 Benchmark 无关，直接消费任意 CO-RSI Benchmark 的公开评分与反馈；仓库已内置 `swebench`、`searchqa` 等基准，其余 4 个基准尚未内置。 | 独立 Benchmark 适配器归属 `corsi-adapter` 单独管理，不耦合在算法包内；且论文 Table 4 已证实 Self-Generated 反馈会显著劣化效果（低于 No-Evolve）。 | 不影响核心算法在已接入基准（如 `swebench`、`searchqa`）上的有效性；若要直接横向复现论文其余 4 个基准的数值结果，需先补齐对应 Benchmark 适配器。 | **Benchmark 补齐**：如需在 CL-Bench、Terminal-Bench 2、τ-bench 或 WebArena-Infinity 复现，按 `corsi-adapter` 规范分别接入对应 Benchmark 适配器。 |

## 合理适配说明

- **提示词领域泛化**：保留原仓库 `ANALYZE_AND_PROPOSE_FAIL_PROMPT`、`ANALYZE_AND_PROPOSE_PASS_PROMPT`、`TOPIC_CURATOR_PROMPT` 与 `GENERAL_CURATOR_PROMPT` 的全部结构化标签、约束条款与字数要求，仅将特定 benchmark 措辞（如 customer service / terminal）泛化为通用任务执行表述，以适配 CO-RSI 任意 Benchmark。
- **扁平技能目录适配 `LiteAgent`**：默认 `skill_layout: flat` 将两级技能映射为 `skills/topic--<topic>--<name>/SKILL.md` 与 `skills/general--<name>/SKILL.md`，并在 YAML frontmatter 中保留 `level`、`topic`、`skill_name` 元数据，同时满足 `LiteAgent` 的 `skills/*/SKILL.md` 单层发现与 `skill_description` 校验；支持嵌套目录的自定义 Target 可切回 `skill_layout: nested`。
- **离线选版与受管恢复**：`offline` 模式采用 CO-RSI 标准 Validation 严格更优选版（同分保留较早版本），所有阶段调用使用稳定 key 并通过 `commit_round` 持久化状态，支持轮中中断后 `--resume` 复用已提交调用与计量。
- **修正原仓库两处解析边界问题**：将原仓库 `description[:150]` 按字符硬截断改为按词边界截断（上限 200 字符），避免 `SKILL.md` 摘要截断英文单词；同时过滤 Curator 响应末尾附带的元总结行（如 `No deletions: ...`、`Summary: ...`），避免混入技能正文。
