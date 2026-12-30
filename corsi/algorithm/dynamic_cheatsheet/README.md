# Dynamic Cheatsheet（DC-Cumulative 离线累积版）

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*Dynamic Cheatsheet: Test-Time Learning with Adaptive Memory*（Mirac Suzgun, Mert Yuksekgonul, Federico Bianchi, Dan Jurafsky, James Zou, 2025, [arXiv:2504.07952](https://arxiv.org/abs/2504.07952)）
- **参考代码仓库**：[`suzgunmirac/dynamic-cheatsheet`](https://github.com/suzgunmirac/dynamic-cheatsheet)
- **参考版本**：commit `5cfe3c37e8e52b1d858d0f3df46e7f17c50991b9`
- **核心参考文件**：
  - `dynamic_cheatsheet/language_model.py`（`DynamicCheatsheet_Cumulative` 主循环与同题多轮精炼）
  - `dynamic_cheatsheet/utils/extractor.py`（`extract_cheatsheet` 标签提取器）
  - `prompts/curator_prompt_for_dc_cumulative.txt`（6 段式 Curator 提示词、`<memory_item>` 结构与 `** Count:` 频次计数）
  - `prompts/generator_prompt.txt` 与 `run_benchmark.py`

### 算法原理与核心流程

Dynamic Cheatsheet（DC-Cumulative）维护一份持续演进的自适应外部记忆「速查表（Cheatsheet）」：在不依赖标准答案或评分标签的情况下，每处理一道题后由 **Cheatsheet Reference Curator** 批判性审视模型的解题过程，提炼可迁移的解题模式、代码模板、边界陷阱与元推理策略，并显式保留既有有效条目和更新使用频次计数（`** Count:`），供后续题目复用。

```text
INIT    : 在完整 Validation 上评估初始快照 root -> 记录 baseline（并初始化 best）
  │
  ▼ (遍历 max_epochs 轮 Train 题流，每题执行 max_num_rounds 轮，受 loop.max_attempts 约束)
1. ROLLOUT  : 在当前活跃快照 current 上评估当前 Train 题（单题）
2. CURATE   : dc_curator（Curator）消费公开题面、模型回答/轨迹与当前速查表（不读取标准答案或分数），
              按原版 6 段式 Curator 模板输出 <cheatsheet>...</cheatsheet>（支持前导说明、围栏宽松提取
              及 max_parse_retries 次格式重试）
3. FILTER   : ResourceGuard 校验候选权限与文件完整性；通过则更新 current 并激活快照；
              内容不变记为 no_change，格式无效或空输出保留旧快照继续后续题目
4. VAL CHK  : [可选 val_every_n_steps] 周期性在完整 Validation 上评估 current 并追踪 best
  │
  ▼
FINAL   : 冻结最终快照并在完整 Validation 上评估；select_best_val=true 时交付 Validation 最优快照，
          否则交付最终累积快照（与原版 DC-Cumulative 一致）；Test 仅在 --audit-final 审计一次
```

- **适用场景**：无标签经验累积、通用推理/数学/问答/工具调用 Prompt 演进，可与 `ACE`、`TextGrad`、`MIPROv2`、`EvoPrompt` 在同一 `LiteAgent + SearchQA / AIME` 切分下做公平横向对照。
- **关键配置参数**：
  - 流控与多轮精炼：`max_epochs`（默认 `1`）、`shuffle`（默认 `false`）、`max_num_rounds`（默认 `1`，单题多轮精炼并传递 `PRIOR REFINEMENT ROUND ANSWERS`）；
  - 存储与注入模式：`storage_mode`（`auto` | `inline_block` | `standalone`；`auto` 下 `prompts/system.md` 自动使用 `inline_block` 保留原始系统提示词，`prompts/cheatsheet.md` 自动使用 `standalone` 整文件模式）、`cheatsheet_header`（默认 `## Cheatsheet`）、`initial_cheatsheet`（默认 `(empty)`）；
  - 验证与选版：`val_every_n_steps`（默认 `null`，仅末尾验证；可设正整数做周期性验证）、`select_best_val`（默认 `false`，开启后按 Validation 指标择优交付，避免尾部退化）；
  - 限额与容错：`max_sheet_chars`（默认 `16000`）、`max_evidence_chars`（默认 `24000`）、`max_trace_chars`（默认 `4000`）、`max_parse_retries`（默认 `1`）。
- **成本与调用量估算**（记总步数 $S = \min(N_{\text{train}} \times \text{max\_epochs} \times \text{max\_num\_rounds}, \text{max\_attempts})$、周期验证次数 $M = \lfloor S / \text{val\_every\_n\_steps} \rfloor$）：
  - **Target 任务评估次数**：根 Validation $N_{\text{val}}$ + 迭代 $S$ 题次 + 周期/最终 Validation $(M + 1) \times N_{\text{val}}$（最终 Sealed Test 审计另计）。
  - **Worker 模型调用次数**：每步 1 次 Curator 调用（若触发格式重试，至多 `1 + max_parse_retries` 次）。

### 演进对象（RSI 重点）

- **演进对象**：单个可编辑的 UTF-8 Prompt 文件：
  - **Experiment / LiteAgent 模式（`inline_block`）**：演进 `prompts/system.md` 内由 `<!-- DC_CHEATSHEET_START --> ... <!-- DC_CHEATSHEET_END -->` 包裹的速查表区块，**完整保留基础系统提示词不被覆盖**；
  - **独立速查表 Recipe 模式（`standalone`）**：整文件维护 `prompts/cheatsheet.md`。
- **CO-RSI 角色映射**：
  - `Scope`：`recipe.yaml` 顶层声明 `scope_limit: {editable: [prompt], readonly: []}`，编辑范围严格限定为单一 `prompt` 文件；
  - `Target`：冻结被测 Agent Harness（如 LiteAgent），每步从当前活跃快照加载含速查表的系统提示词执行任务；
  - `Worker`：`dc_curator`（Optimize）仅消费公开 Train 题面与执行输出/轨迹，不消费真值答案或分数。

---

## 使用

### 接入方式与对照配置

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope.editable: [prompt]` 与 `orchestrator.use: dynamic_cheatsheet`，参见 SearchQA 对照示例 [liteagent-searchqa-dynamic-cheatsheet.yaml](../../../examples/searchqa/variants/liteagent-searchqa-dynamic-cheatsheet.yaml)。
- **Direct Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: dynamic_cheatsheet`、`optimize: dc_curator` 与 `filter: resource_guard`。

### 前置约束

1. **数据切分约束**：
   - `Train` 与 `Validation` 均须非空且 `repetitions: 1`；`Train` 用于逐题累积，禁止在 `Validation` 或 `Test` 上写回速查表；
   - `Test` 严格密封，仅在运行结束并通过 `--audit-final` 时审计最终选定快照。
2. **Worker 能力要求**：
   - 仅需支持 OpenAI 兼容文本对话的受管模型 Worker（无需 embedding 服务或外部 Coding Agent）。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法**仅支持优化单一 `prompt` 文件**（`scope.editable` 须解析为恰好 1 个可编辑 UTF-8 Prompt 文件，`readonly` 为空），Target 必须从当前被评估快照加载该文件。

### 常用命令与终态判定

```sh
# 1. 静态配置与组件自检（不发模型请求）
corsi doctor --config examples/searchqa/variants/liteagent-searchqa-dynamic-cheatsheet.yaml --components

# 2. 启动 Dynamic Cheatsheet 演进并在结束后执行 Sealed Test 审计
corsi run --config examples/searchqa/variants/liteagent-searchqa-dynamic-cheatsheet.yaml --output local_runs/searchqa/dynamic-cheatsheet --audit-final

# 3. 中断后断点续跑（复用已提交的 Train 步、Curator 调用与 Validation 检查点）
corsi run --resume --output local_runs/searchqa/dynamic-cheatsheet --audit-final

# 4. 本地离线冒烟夹具（无需真实模型或 Docker）
uv run --no-sync python -m tests.fixtures.dynamic_cheatsheet_searchqa_smoke /tmp/dc-fixture
uv run --no-sync corsi run --recipe /tmp/dc-fixture/recipe.yaml --output /tmp/dc-run --offline --format json
uv run --no-sync corsi run --resume --output /tmp/dc-run --offline --audit-final --format json
```

- **终态判定**：正常结束时 `reason` 为 `stream_finished`、`attempt_limit` 或 `deadline`，`selected_version` 非空且 `selected_evaluation` 指向完整 Validation 报告。若某题无有效输出或 Curator 格式失败，对应 attempt 记为 `failed` 并自动沿用前一快照继续后续题目，不中断整条流。

---

## 与原论文/官方仓库未完全对齐项

基于 `suzgunmirac/dynamic-cheatsheet` commit `5cfe3c37e8e52b1d858d0f3df46e7f17c50991b9` 逐项核对：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 演进所在数据划分（测试时学习 vs 离线 Train 累积） | 原论文核心协议在 `Test` 流上边推理边逐题改写 cheatsheet（Test-Time Learning） | 仅在 `Train` 流上逐题累积，冻结快照后再在独立 `Validation` / `Test` 上只读评估，严禁测试期写回 | 严守 CO-RSI `S-05` 三分隔离与公平对比契约 | 衡量的是跨样本迁移的离线累积记忆效果，而非部署时在线适应能力 | **刻意不对齐（隔离契约）**：保持 `Test` 严禁写回红线（在线测试时学习须另立独立研究协议） |
| 检索增强变体（`DC_RetrievalSynthesis` / `DC_CumulativeRetrieval`） | 计算历史输入 embedding，每道新题前按余弦相似度检索 Top-k 历史问答对动态注入 Generator 或先交 Curator 合成 | 当前完整实现 `DC_Cumulative`（含同题多轮精炼 `max_num_rounds`），未接入任务前按题面动态检索注入 | 底座尚未提供任务前按题面动态资产检索注入 Rail（见 `GAP-001` / `GAP-007`） | 对依赖通用策略与高频技巧的任务影响较小；对强依赖相似历史例题检索的任务略逊于混合检索版 | **底座能力补齐**（关联 `GAP-001` / `GAP-007`）：在通用 Target 适配层引入任务前受管检索注入能力 |
| 公开反馈通道与字符上限 | 原仓库直接将模型完整原始文本（含内置 Python 代码执行器回显）喂给 Curator，且无硬字符截断 | 仅消费经 `S-05` 脱敏的公开任务与执行投影（`task_prompt`/`answer`/`trace`/`error`），并受 `max_sheet_chars` 与 `max_evidence_chars` 保护 | 保持受管反馈隔离与可预期上下文成本上限 | 默认 `max_sheet_chars=16000` 已覆盖原版 2000–2500 词目标，极长轨迹截断略有压缩 | **刻意不对齐（隔离契约）**：保持受管公开反馈边界 |
| AIME / GPQA / Game of 24 等原论文数据集脚本 | `run_benchmark.py` 直接加载自带 Arrow 数据集 | 复用 CO-RSI 已有 Benchmark（`searchqa`、`aime`、`hotpotqa` 等）解耦验证 | Benchmark 接入由 `corsi-adapter` 独立治理 | 不影响算法本体能力 | **Benchmark 补齐**：按 `corsi-adapter` 规范独立接入所需数据集 |

---

## 合理适配说明

1. **双存储模式兼容 LiteAgent 与独立速查表**：
   - `storage_mode: auto` 对 `prompts/system.md` 自动采用 `inline_block` 模式（通过 `<!-- DC_CHEATSHEET_START --> ... <!-- DC_CHEATSHEET_END -->` 幂等维护速查表，完整保留原始系统提示词）；对 `prompts/cheatsheet.md` 自动采用 `standalone` 整文件模式，保持既有 Direct Recipe 100% 兼容。
2. **宽松标签提取与有界格式重试**：
   - `parse_update` 对齐上游 `extractor.py` 语义，允许模型在 `<cheatsheet>...</cheatsheet>` 外输出推理说明、`NEW CHEATSHEET:` 前缀或 Markdown 围栏，同时保留完整闭合标签、非空与长度校验，并在失败时支持 `max_parse_retries` 次带提示重试。
3. **可选周期 Validation 择优与统一检查点**：
   - 编排器声明 `RETIRES_ORCHESTRATOR_SEED = True`，统一从 `loop.run_seed` 派生洗牌种子；新增 `DynamicCheatsheetCheckpoint`（`corsi/algorithm/dynamic_cheatsheet/checkpoint.py`）持久化 `current`/`best`/`eval_ids`，支持 `--resume` 断点续跑并在启用 `select_best_val` 且评分条件变更时拒绝不兼容导入。
