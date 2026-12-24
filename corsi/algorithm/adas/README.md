# ADAS (Automated Design of Agentic Systems — Meta Agent Search)

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*Automated Design of Agentic Systems*（Shengran Hu, Cong Lu, Jeff Clune, ICLR 2025, [arXiv:2408.08435v2](https://arxiv.org/abs/2408.08435)）
- **参考代码仓库**：[ShengranHu/ADAS](https://github.com/ShengranHu/ADAS)（Apache-2.0 协议）
- **参考版本**：commit `2702bee8fefda42255efc5be9f60e3bd3db96ae4`（Apache-2.0）
- **核心参考文件**：
  - `_mgsm/search.py`、`_drop/search.py`、`_mmlu/search.py`、`_gpqa/search.py`、`_arc/search.py`（Meta Agent Search 主循环、两轮自我反思、至多 `debug_max` 次评测报错/全零分调试反思与 Archive 更新）
  - `_mgsm/mgsm_prompt.py`、`_drop/drop_prompt.py`、`_mmlu/mmlu_prompt.py`、`_gpqa/gpqa_prompt.py`、`_arc/arc_prompt.py`（Meta Agent 系统提示词、主提案提示词、`thought`/`name`/`code` 输出格式、`WRONG Implementation examples`、`Reflexion_prompt_1` / `Reflexion_prompt_2` 自我反思模板）
  - `_mgsm/utils.py`（`bootstrap_confidence_interval` 95% Bootstrap 置信区间与中位数 `fitness` 格式化）

### 算法原理与核心流程

ADAS 提出在**代码空间**自动设计完整智能体系统（Automated Design of Agentic Systems），其代表算法 **Meta Agent Search** 让一个元智能体（Meta Agent）以不断增长的历史架构归档（Archive $\mathcal{A}$）为条件，迭代编程发明新智能体工作流与提示词，并通过自我反思与错误驱动调试闭环持续演化：

```text
INIT: 评估初始根快照 root (Train) -> 计算 95% Bootstrap CI + Median -> 写入 Archive (generation="initial")
  │
  ▼ (重复 gen = 1 .. n_generation，直至完成代数、attempt_limit 或预算耗尽)
1. PROPOSE + REFLECT : Meta Agent 阅读完整 Archive（含历史代码与 Bootstrap fitness）、当前工作区可见文件
                       与公开 Train 示例，在同一多轮对话 msg_list 中产出初始设计 JSON（thought/name/operations），
                       随后执行 reflection_rounds（默认 2）轮自我反思：
                       - Round 1: 结合上一代归档批判审视 Interestingness / Implementation Mistakes / Improvement
                       - Round 2: 对照常见实现错误清单二次核验并输出最终修订
2. APPLY + FILTER    : 将结构化文件操作应用到隔离 CandidateWorkspace -> 执行 Filter（ResourceGuard / 语法与契约校验）
3. EVAL + DEBUG LOOP : [可选 smoke_eval_size 预筛] -> 完整 Train 评估
                       - 若应用失败、no_change、Filter 拒绝、任务报错率过高或 Train 分数 < min_valid_score（全零分守卫）：
                         在【同一多轮对话 msg_list】中追加 "Error during evaluation" 调试反思提示词，
                         最多循环 debug_max（论文默认 5）次修复并重评
                       - 若 debug_max 次后仍失败或全零分（默认 accept_low_score_on_final_debug=false）：丢弃该代候选
4. ARCHIVE UPDATE    : 剥离临时 reflection / debug_thought 字段，计算 95% Bootstrap CI + Median，
                       将新架构写入 Archive 并 commit_round 持久化
  │
  ▼
FINAL SELECTION      : 从 Archive 取 Train 排名前 max_val_candidates 候选 + root，在独立 Held-out Validation 上正式选优
```

- **适用场景**：适合需要在代码空间联合设计多步推理工作流、角色分工、反思/辩论/集成策略与提示词的通用推理、问答、数学与代码任务，且希望积累可复用“垫脚石（stepping stones）”架构库。
- **成本与调用量估算**（记演化代数 $G = \text{n\_generation}$、自反思轮数 $R_{\text{ref}} = \text{reflection\_rounds}$、平均每代调试次数 $D_{\text{avg}} \in [1, \text{debug\_max}]$、最终 Validation 选优候选数 $V \le \text{max\_val\_candidates}$、可选冒烟题数 $S_{\text{smoke}}$）：
  - **Target 任务评估次数**：
    - 初始基线：$N_{\text{train}}$；
    - 搜索阶段：约 $G \times D_{\text{avg}} \times (S_{\text{smoke}} + N_{\text{train}})$（若 Filter/no_change 拦截则跳过该次 Train 评估）；
    - 最终选优：$V \times N_{\text{val}}$（若 `repetitions > 1` 按倍放大；最终 `--audit-final` Sealed Test 另计）。
  - **Worker 模型调用次数**：
    - 每代初始提案与自我反思：$1 + R_{\text{ref}}$ 次受管多轮对话调用（默认 `1 + 2 = 3` 次；JSON 解析重试另计）；
    - 每代错误调试反思：$D_{\text{avg}} - 1$ 次（复用同一 `msg_list`）；
    - 默认 `adas_code_applier` 为确定性应用算子，**不额外消耗 LLM 调用**；
    - 全程约 $G \times (R_{\text{ref}} + D_{\text{avg}})$ 次 Worker 调用。

### 演进对象（RSI 重点）

- **演进对象**：完整 Agentic System 的代码与外围配置资源（例如 LiteAgent 的 `runtime/agent.py` 控制流源码 + `prompts/system.md` 系统提示词，或经 `scope.modules` 声明的任意 `code` / `prompt` / `skill` / `tool` / `config` 子集），对应原论文在代码空间中演化的 `forward()` 智能体架构。不修改评测器、数据集或外层搜索编排器本身。
- **CO-RSI 角色映射**：
  - `Scope`：多组件 Harness / 代码空间演进（`scope_limit: {editable: any, readonly: any}`，允许受控子树通配符），强制显式声明 `scope.editable` / `scope.modules`，由底座 `ScopeGuard` 严控读写权限，修改非 `prompts/`、`skills/` 路径时强制要求 `target.runtime.trusted_model_gateway: true`；
  - `Target`：冻结的任务运行环境与评估器（如 `liteagent` 或自定义 `SnapshotTarget`），在 `Train` 上评估架构并产生公开分数/报错摘要，在 `Validation` 上执行最终选版；
  - `Worker`：`diagnose` 阶段绑定 `adas_meta_agent`（单次受管调用内完成多轮提案 + 自反思，以及错误触发时的多轮调试反思）；`optimize` 阶段绑定确定性 `adas_code_applier` 直接把 Meta Agent 的结构化文件操作落盘到 `CandidateWorkspace`。

## 使用

### 接入方式

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope`（`editable` / `modules`）与 `orchestrator.preset: adas`（例如基于 [searchqa/recipe.yaml](../../examples/searchqa/recipe.yaml) 组合 `scope.modules` 与 `target.runtime.trusted_model_gateway: true`）。
- **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: adas`、`diagnose: adas_meta_agent`、`optimize: adas_code_applier` 与 `filter: resource_guard`。

### 前置约束

1. **数据切分约束**：
   - `Train` 与 `Validation` 切分均必须非空：`Train` 承担 Meta Agent Search 的探索评估、Bootstrap 置信区间计算与运行错误调试反馈；`Validation` 仅在搜索结束后用于最终选版（不向 Meta Agent 暴露 Val 逐题轨迹）；
   - `Test` 严格密封，仅在运行结束后由 `--audit-final` 执行最终审计。
2. **Worker 能力要求**：
   - 默认路径（`adas_meta_agent` + `adas_code_applier`）仅需 OpenAI 兼容文本模型 Worker（支持标准多轮 `messages` 对话与 JSON 输出），跨平台通用；
   - `loop.scheduling` 至少需提供 `search.frontier >= 1` 与 `compute.slots >= 1`。
3. **Target 与 Scope 边界（接入数据集测试必读）**：
   - 当接入具体数据集或新 Benchmark 测试时，注意该算法属于**代码空间多组件 Harness 演进算法**，必须通过 `scope.modules`（必填非空，允许受控子树通配符）显式指定要演进的组件（如 LiteAgent 的 `runtime/agent.py` + `prompts/system.md`，或按需仅开放 `prompts/system.md` 做轻量提示词对照）；
   - 一旦可编辑路径超出 `prompts/` 与 `skills/`（例如开放 `runtime/agent.py`、`rails/**`、`tools/**` 或 `agent.yaml`），按平台安全策略必须启用 `target.runtime.trusted_model_gateway: true`。

### 常用命令

准备好 Python 环境、数据与模型环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`）后执行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
# 1. 静态组件与配置自检（不发模型请求）
corsi doctor --config searchqa-adas.yaml --components

# 2. 启动演进并在结束时执行 Sealed Test 最终审计
corsi run --config searchqa-adas.yaml --output local_runs/searchqa/adas --audit-final

# 3. 断点续跑（复用已提交的代数、尝试记录、评测与计量，不重复扣费）
corsi run --resume --output local_runs/searchqa/adas --audit-final

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/adas --format json
```

### 成功与正常淘汰判定

- 正常运行结束时，`reason` 为 `max_generations`、`attempt_limit`、`evaluation_only`、`deadline` 或 `budget_exhausted` 等停机原因，`selected_version` 非空且在留出 Validation 评测完成时指向验证表现最优版本（若预算在 Validation 前已耗尽则安全回退 `root`）。
- 单次尝试出现 `no_change`、`rejected_filter`（含语法/Scope 校验失败、冒烟空输出或全零分/高报错率触发的调试重试）或单代在 `debug_max` 次后被标记 `discarded` 均属于正常演进淘汰，不会中断后续代数。

### 关键配置参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `n_generation` | `30` | Meta Agent Search 最大演化代数（论文 Section 4.2 默认 30，ARC 为 25） |
| `reflection_rounds` | `2` | 每次新提案后的自我反思轮数（论文默认 2 轮；设为 `0` 可做无反思消融） |
| `debug_max` | `5` | 单代遇到应用/Filter/运行报错或全零分时的最大调试尝试次数（论文 Algorithm 1 默认 5；官方脚本为 3） |
| `proposal_max_retries` | `3` | 单轮 Meta Agent 返回非合法 JSON 时的格式修复重试上限 |
| `min_valid_score` | `0.01` | 最大化指标下触发 `"All 0 / near-zero accuracy"` 调试反思的最低 Train 分数阈值（设为 `null` 关闭） |
| `max_task_failure_rate` | `0.5` | 触发调试反思的 Train 任务执行失败率上限 |
| `accept_low_score_on_final_debug` | `false` | 第 `debug_max` 次仍触发低分守卫时是否允许入档（`false` 对齐原版丢弃语义） |
| `edit_base_policy` | `root` | 每代编辑的工作区基线：`root`（从干净框架基线构建新架构，对齐论文）或 `best`（在当前最佳架构上增量演化） |
| `bootstrap_samples` / `bootstrap_confidence` | `2000` / `0.95` | 确定性 Bootstrap 重采样次数与置信水平（用于生成 Archive 中的 `fitness` 置信区间与中位数） |
| `include_reference_patterns` | `true` | 是否在提示词中附带经典智能体设计模式灵感列表（设为 `false` 对齐论文 Appendix I 纯零先验消融） |
| `example_task_count` | `1` | 注入 Meta Agent 领域概览的 Train 公开题目示例数（严格不含答案及 Val/Test） |
| `domain_description` | `""` | 可选领域任务描述（留空时自动回退到优化目标 `objective`） |
| `smoke_eval_size` / `smoke_min_non_empty` | `0` / `1` | 可选快速冒烟预筛的 Train 子集题数与最少非空输出数（`0` 表示关闭） |
| `max_evidence_chars` | `60000` | Archive 与可见工作区代码注入 Meta Agent 提示词的总字符上限（优先保证可编辑文件完整呈现） |
| `max_val_candidates` | `5` | 搜索结束后进入完整 Held-out Validation 选优的候选上限（始终包含 `root`） |
| `loop.run_seed` | `42`（示例配方） | Bootstrap 重采样与冒烟采样的确定性随机种子（统一配置于 `loop.run_seed`，不再写 `orchestrator.config.seed`） |

## 与原论文/官方仓库未完全对齐项

基于参考仓库 [ShengranHu/ADAS（commit `2702bee8fefda42255efc5be9f60e3bd3db96ae4`）](https://github.com/ShengranHu/ADAS)，以下差异均属于 3 类合法豁免：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 多手工种子初始 Archive（7 个预置 `forward()` 基线） | 原仓库 `get_init_archive()` 预置 COT、COT-SC、Self-Refine、LLM-Debate、Step-Back、QD、Role-Assignment 共 7 个手工 Python 智能体，并在第 1 代前逐一评估写入初始 Archive（同时在论文 Appendix I 验证了无初始手工基线的 Empty Initialization）。 | 每次运行从单一初始根快照 `root` 开始评估并写入 `generation="initial"`，同时通过 `include_reference_patterns: true` 在提示词中提供经典模式概念启发（不伪造评分）。 | CO-RSI 运行账本与快照存储默认单根 `expected_root` 模型，暂不支持在一次运行初始化阶段挂载多个异构初始候选快照（已登记 `GAP-005`）。 | 论文 Appendix I（Table 6）表明无手工基线初始化仍显著超越所有手工基线，且在数学任务上反超预置种子（67.5% vs 53.4%）；但在阅读理解等任务上缺少预评估的初始多基线代码样例可能略微减慢前几代收敛速度。 | **底座能力补齐**：在 `SnapshotStore` 与运行准备阶段支持可选多初始种子快照列表（`initial_seeds`）及其独立预评估归档，允许群体/档案类算法从多个已验证基线启动（见 `GAP-005`）。 |
| 评估切分与最终选版（Train 搜索 + Held-out Validation 选版 + 密封 Test） | 原仓库在单一 `valid` 集搜索，结束后将 Archive 中**所有**候选逐一在 `test` 集上评测并展示测试曲线。 | 遵循 CO-RSI S-05 三分评估契约：搜索与调试反思严格限定在 `train` 切分；结束后仅在 `val` 上评测 `root` 与 Train 排名前 `max_val_candidates` 候选并产出单一 `selected_version`；`test` 严格密封留待 `--audit-final` 单次评测。 | 防止在测试集上做多次选择导致评估泄露，保证与仓库内其他演进算法公平可比。 | 消除测试集过拟合与选择偏差；因最终选版经独立 Validation 复核，泛化稳定性通常更可靠。 | **刻意不对齐（隔离契约）**：保持 Train / Validation / Sealed Test 三分隔离契约。 |
| 原论文 5 个主基准（ARC / DROP / MGSM / MMLU / GPQA）与跨领域迁移脚本 | 原仓库在 ARC、DROP、MGSM、MMLU、GPQA 上搜索并评测，并附带向 GSM8K、GSM-Hard、SVAMP、ASDiv 的迁移脚本。 | 算法包与具体数据集解耦，直接运行于 CO-RSI 已内置的 `searchqa`（阅读理解问答，对应 DROP）、`aime`（数学整数题，对应 MGSM）、`hotpotqa`、`musique`、`nq`、`triviaqa`、`swebench` 等基准。 | 独立数据集与评分协议归属 `corsi-adapter` 单独接入，不耦合在算法包内。 | 不影响 Meta Agent Search 在 CO-RSI 基准上的有效性与公平对照；若需直接复现论文表格原数值，需先补齐对应 Benchmark。 | **Benchmark 补齐**：按 `corsi-adapter` 规范分别接入 ARC、DROP、MGSM、MMLU 与 GPQA 适配器。 |

## 合理适配说明

- **泛化代码空间编辑协议替代硬编码 100 行 `LLMAgentBase`/`exec()`**：原仓库把玩具框架 `LLMAgentBase` 与 `exec(forward_str)` 写死在 `search.py` 内；CO-RSI 版解耦为标准 `Scope` 下的受管文件编辑协议（`ADASMetaAgent` 输出结构化 `operations`，同时兼容 `files` 映射与单文件 `code` 字符串，由确定性 `ADASCodeApplier` 经 `CandidateWorkspace` 校验落盘），从而既可演进 LiteAgent 的 `runtime/agent.py` + `prompts/system.md`，也可无缝支持任意自定义 Python `forward.py` Target。
- **修正原仓库 `for n in range(...)` 内 `n -= 1` 无效重试缺陷**：原仓库 `search.py` 在提案解析失败或 `debug_max` 耗尽时执行 `n -= 1; continue`，但在 Python `for` 循环中迭代变量在下轮会被覆盖导致该语句无效；本实现在每轮对话内提供显式 `proposal_max_retries` 格式修复重试，并将 `debug_max` 耗尽的代数清晰记录为 `discarded`。
- **确定性 Bootstrap 种子与受管 `--resume` 恢复**：以 `loop.run_seed` 派生确定性随机数计算 Bootstrap 置信区间（默认 `bootstrap_samples: 2000`，相对原仓库 `100000` 在保证区间稳定性的同时降低纯 Python 重采样耗时，并可按需调高）与可选冒烟预筛（`smoke_eval_size` / `max_task_failure_rate` 守卫）；每次提案、调试、应用、Filter 与 Train 评估均使用稳定调用键并随 `commit_round` 归档，支持轮中中断后 `--resume` 复用已提交调用与计量、无重复扣费。
- **Worker 解码参数与上下文预算适配**：原仓库在 Meta Agent 调用中使用 `temperature=0.8` 与 `response_format={"type": "json_object"}`；CO-RSI 中采样温度与格式参数统一由实验配置的 `worker` 模型适配器控制，同时在 `ADASMetaAgent` 侧提供直接 JSON 优先解析与多轮格式修复重试；工作区与 Archive 提示词受 `max_evidence_chars`（默认 `60000`）保护，优先完整呈现可编辑源码并始终保证裁剪后的 Archive 为合法 JSON。
