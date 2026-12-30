# TextGrad

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*TextGrad: Automatic "Differentiation" via Text*（Mert Yuksekgonul, Federico Bianchi, Joseph Boen, Sheng Liu, Zhi Huang, Carlos Guestrin, James Zou, *Nature* 2025, [arXiv:2406.07496](https://arxiv.org/abs/2406.07496)）
- **参考代码仓库**：[`zou-group/textgrad`](https://github.com/zou-group/textgrad)（MIT License）
- **参考版本**：commit `75e912e210864b61999781778cdf756d4468120f`（2025-07-25）
- **核心参考文件**：
  - `evaluation/prompt_optimization.py`（Batch Prompt Optimization 主训练循环与 `run_validation_revert` 门禁）
  - `textgrad/autograd/llm_ops.py` 与 `textgrad/autograd/llm_backward_prompts.py`（`LLMCall` 链式法则文本反向传播）
  - `textgrad/autograd/string_based_ops.py`（`StringBasedFunction` 评分函数反向传播）
  - `textgrad/autograd/algebra.py` 与 `textgrad/autograd/reduce_prompts.py`（`Sum` 与 `Aggregate` 批次梯度汇聚）
  - `textgrad/optimizer/optimizer.py` 与 `textgrad/optimizer/optimizer_prompts.py`（`TextualGradientDescent`、`TextualGradientDescentwithMomentum` 与 TGD 更新提示模板）

### 算法原理与核心流程

TextGrad 将神经网络中的反向传播（Backpropagation）与梯度下降（SGD）类比迁移到自然语言空间：把待优化的提示词或文本工件视为可微变量 `Variable`，利用大语言模型生成的结构化批评建议作为「文本梯度（Textual Gradient）」，沿前向调用链反向归因，并由 **Textual Gradient Descent（TGD）** 聚合批次梯度更新变量。

```text
INIT: [run_validation=true] 在完整 Validation 上评估初始快照 root -> 记录 incumbent (baseline)
  │
  ▼ (按 epoch 乱序切分 batch_size，共 max_epochs × steps_per_epoch 步，受 loop.max_attempts 约束)
1. ROLLOUT  : 在当前活跃快照 current 上评估本步 Train 小批次 (B 题)
2. BACKWARD : TextGradBackwardDiagnoser 对每道题执行两跳链式文本反传
              - Hop 1 (Eval -> Response): 基于公开题面、回答、轨迹与评分反馈计算对模型输出的批评梯度
              - Hop 2 (Response -> Variable): 结合 <LM_SYSTEM_PROMPT>/<LM_INPUT>/<LM_OUTPUT> 反传至目标变量
              - Reduce: 按 gradient_reduction="sum" 拼接上下文与梯度，或 "mean" 调用归约模板汇总
3. TGD STEP : TextGradOptimizer 综合聚合梯度、可选约束/示例/动量历史/梯度记忆，生成 <IMPROVED_VARIABLE> 替换文件
4. FILTER   : ResourceGuard 校验候选权限与格式
5. REVERT   : [run_validation=true 且命中 val_every_n_steps] 在完整 Validation 上评测候选：
              若严格优于或持平于当前 incumbent (>= / <= 按指标方向)，接纳为新 current 并更新 best；
              若严格退化 (< / >)，执行 Validation Revert 回退至原 current。
```

- **适用场景**：系统提示词优化（QA、数学推理、多跳检索、指令遵循）及单/多 UTF-8 文本或独立代码文件的迭代改进，是与 `GEPA`、`OPRO`、`EvoPrompt`、`MIPROv2` 做横向对照的核心 D1 标杆算法。
- **关键配置参数**：
  - `max_epochs`（默认 `3`）、`batch_size`（默认 `3`）、`steps_per_epoch`（默认 `4`，设为 `null` 则遍历完整 epoch）、`shuffle`（默认 `true`）；
  - `run_validation`（默认 `true`）、`val_every_n_steps`（默认 `1`，每步验证回退）；
  - `backward_hops`（默认 `2` 严格两跳链式反传；可设为 `1` 做单跳成本消融）、`gradient_reduction`（`sum` | `mean`）；
  - `skip_perfect_samples`（默认 `false`）、`perfect_score_threshold`（默认 `null`，按指标方向默认 `1.0` / `0.0`）；
  - `momentum_window`（默认 `0`，保留最近 $k$ 步变量文本到 `<PAST_ITERATIONS>`）、`gradient_memory`（默认 `0`，保留最近 $k$ 步原始梯度到 `<PAST_FEEDBACKS>`）；
  - `constraints`、`in_context_examples`、`role_description`、`new_variable_tags`、`max_parse_retries`、`max_evidence_chars`、`max_trace_chars`。
- **成本与调用量估算**（记总步数 $S = \min(\text{max\_epochs} \times \text{steps\_per\_epoch}, \text{max\_attempts})$、批大小 $B = \text{batch\_size}$、可编辑变量文件数 $V$、验证次数 $M = \lfloor S / \text{val\_every\_n\_steps} \rfloor$）：
  - **Target 任务评估次数**：初始验证 $N_{\text{val}}$ + 迭代 $S \times B + M \times N_{\text{val}}$（`repetitions > 1` 按倍放大；最终 Sealed Test 审计另计）。
  - **Worker 模型调用次数**：
    - `backward_hops=2`：每步 $B$（Hop 1）$+ B \times V$（Hop 2）$+ R_{\text{reduce}}$（`mean` 且梯度数 $>1$ 时为 $V$，否则 `0`）$+ V$（TGD Step）；以默认 $B=3, V=1, \text{sum}$ 计，每步 **7 次**受管模型调用（标签解析失败重试另计）。
    - `backward_hops=1`：每步 $B \times V + R_{\text{reduce}} + V$ 次（默认 $B=3, V=1$ 时每步 **4 次**）。

### 演进对象（RSI 重点）

- **演进对象**：UTF-8 文本提示词变量（默认 `prompts/system.md`）；在 Direct Workspace Recipe 模式下亦可扩展至显式声明的多个 UTF-8 文本文件或单个独立代码文件。不修改评估器、数据集或编排逻辑本身。
- **CO-RSI 角色映射**：
  - `Scope`：`recipe.yaml` 顶层声明 `scope_limit: {editable: [prompt], readonly: []}`，在 Agent Experiment 模式下与 `gepa` / `opro` / `evoprompt` 保持一致，仅编辑 `prompt` 类受管资源；Direct Recipe 下只要不声明 `readonly` 与无界 `**`，也可绑定具体文本或代码文件路径；
  - `Target`：冻结被测 Agent Harness 或本地程序，在 Train 小批次与 Validation 全集上分别产出执行轨迹与评分报告；
  - `Worker`：`textgrad_backward`（Diagnose）与 `textgrad_updater`（Optimize）均通过受管文本模型能力调用，所有反向传播与 TGD 更新调用统一纳入 Worker 计量并持久化提示词/响应工件。

---

## 使用

### 接入方式与对照配置

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope.editable: [prompt]` 与 `orchestrator.use: textgrad`，参见 SearchQA 对照示例 [liteagent-searchqa-textgrad.yaml](../../../examples/searchqa/variants/liteagent-searchqa-textgrad.yaml)。
- **Direct Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: textgrad`、`diagnose: textgrad_backward`、`optimize: textgrad_updater` 与 `filter: resource_guard`。

### 前置约束

1. **数据切分约束**：
   - `Train` 必须非空；当 `run_validation: true`（默认）时，`Validation` 必须非空（仅在 Gate/Revert 阶段消费汇总标量指标，绝不向模型暴露逐题验证轨迹）；
   - `Test` 严格密封，仅在运行结束并通过 `--audit-final` 时执行一次。
2. **Worker 能力要求**：
   - 仅需支持 OpenAI 兼容文本对话的受管模型 Worker（无需外部 Coding Agent CLI 或连续会话驱动），跨平台可用。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法在 Agent Experiment 模式下**仅支持优化 `prompt` 组件**（默认 `prompts/system.md`，`readonly` 为空），Target 必须从当前被评估快照加载对应提示词文件；
   - 若在 Direct Workspace Recipe 中用于优化可执行代码文件，需在 `scope.editable` 中显式列出目标相对路径，并按安全要求配置隔离执行环境（无需开启 `trusted_model_gateway` 除非 Target 本身访问受管网关）。

### 常用命令与终态判定

```sh
# 1. 静态配置与组件自检（不发模型请求）
corsi doctor --config examples/searchqa/variants/liteagent-searchqa-textgrad.yaml --components

# 2. 启动 TextGrad 演进并在结束后执行 Sealed Test 审计
corsi run --config examples/searchqa/variants/liteagent-searchqa-textgrad.yaml --output local_runs/searchqa/textgrad --audit-final

# 3. 中断后断点续跑（复用已提交的 Train/Val 评估、反向梯度、优化器记忆与计量）
corsi run --resume --output local_runs/searchqa/textgrad --audit-final

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/textgrad --format json
```

- **终态判定**：正常结束时 `reason` 为 `max_epochs`、`attempt_limit` 或 `deadline`，`selected_version` 非空；当 `run_validation: true` 时，`selected_evaluation` 指向所选快照的完整 Validation 报告。单步候选在 Validation 上严格低于当前版本时，对应 attempt 终态为 `rejected_gate` 并自动回退至原快照，属于正常 Validation Revert 行为而非运行错误。

---

## 与原论文/官方仓库未完全对齐项

基于 `zou-group/textgrad` commit `75e912e210864b61999781778cdf756d4468120f` 逐项核对：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 进程内任意多节点自动微分计算图与多模态变量（`ImageQALoss`） | 同一进程内将多个串联 `LLMCall` / `FormattedLLMCall` / `MultimodalLLMCall` 构造成 DAG，沿拓扑逆序逐节点反传文本梯度 | 黑盒 Target 不暴露中间节点计算图；按两跳（Eval → Response → 声明变量文件）对单/多 UTF-8 文本文件计算文本梯度 | 底座 Target 为沙箱隔离黑盒，且快照与变量按纯文本文件管理 | 对官方标准 Prompt Optimization（2 层图 `prompt → LLM → eval`）几乎无影响；对多模块串联程序仅做粗粒度文件级归因 | **底座能力补齐**（`SUB-D`）：在 Target 与评估协议中引入结构化多阶段中间节点图追踪与多模态变量支持 |
| Test-Time 逐题答案优化（`solution_optimization.py` / LeetCode）与每步跑 `test_set` | MMLU/GPQA/LeetCode 实验在测试题上迭代优化单题回答并多数投票；`prompt_optimization.py` 每步后均评估 `test_set` 绘制曲线 | 仅支持跨样本 `Train` 优化 + `Validation` 回退；`Test` 全程密封，仅在运行结束 `--audit-final` 评估一次 | 严守 CO-RSI `S-05` 三分隔离与公平对比契约，禁止测试期学习与测试集泄漏 | 避免测试集过拟合，确保与 `GEPA`/`OPRO`/`EvoPrompt` 在同一离线评测口径下公平可比 | **刻意不对齐（隔离契约）**：保持隔离红线不变 |
| Hop 1 评分反向直接读取真值参考答案（`ground_truth_answer`） | `StringBasedFunction` / `MultiFieldEvaluation` 直接将 `ground_truth_answer` 拼入 Hop 1 反向提示词 | Hop 1 仅消费 `EvaluationReport` 中经 `S-05` 脱敏的 `public_feedback`、得分、错误与公开轨迹，不读取 Benchmark 私有工件 | 严守 `S-05` 私有评分材料隔离边界，防止算子越权接触隐藏测试/答案 | 若 Benchmark 在 Train `public_feedback` 公开了参考对比信息则效果等价；若仅提供标量分，Hop 1 依赖得分与轨迹推演错因 | **刻意不对齐（隔离契约）**：由各 Benchmark 自主决定 Train 公开反馈粒度 |
| `BBH` / `GSM8K_DSPy` 等内置数据集 | `textgrad/tasks/` 直接下载并切分 BBH、GSM8K、MMLU、GPQA、LeetCode | 使用 CO-RSI 已有 Benchmark（`searchqa`、`hotpotqa`、`aime` 等）解耦验证，不将数据集耦合进算法包 | Benchmark 接入由 `adapters/benchmarks/` 与 `corsi-adapter` 独立治理 | 不影响算法本体能力 | **Benchmark 补齐**：按 `corsi-adapter` 规范独立接入对应数据集适配器 |

---

## 合理适配说明

1. **修复上游 2 处实际代码缺陷**：
   - 官方 `TextualGradientDescentwithMomentum._update_prompt()` 漏写 `return prompt`，且 `TextualGradientDescent` 开启 `gradient_memory > 0` 时传入了 `construct_tgd_prompt` 未声明的 `do_gradient_memory` 参数导致 `TypeError`；本实现在洁净室代码中修复了这两处问题，使 `momentum_window` 与 `gradient_memory` 均可正常生效并随检查点持久化恢复。
   - 官方 `Sum.backward()` 重复向 `variable.gradients` 添加了两次相同梯度；本实现按每个 `(样本, 变量)` 精确记录一次梯度与上下文。
2. **完整变量展示与容错解析重试**：
   - TGD 更新提示中在 `<VARIABLE>` 标签内提供完整变量正文（而非截断的 `get_short_value`），避免长提示词被省略号破坏；
   - 当模型未按 `<IMPROVED_VARIABLE>...</IMPROVED_VARIABLE>` 输出时，按 `max_parse_retries` 执行有界重试，仍失败则安全记为 `no_change` 而不中断整个运行。
3. **运行种子与检查点统一**：
   - 编排器声明 `RETIRES_ORCHESTRATOR_SEED = True`，统一从 `loop.run_seed` 派生每 epoch 洗牌种子（`config.seed` 仅保留作冻结归档兼容）；
   - 通过 `TextGradCheckpoint`（`corsi/algorithm/textgrad/checkpoint.py`）持久化 `current`/`best`/`validated`、`eval_ids`、`momentum_history` 与 `gradient_memory`，支持 `--resume` 无损续跑并在评分条件变更时拒绝不兼容的检查点导入。
