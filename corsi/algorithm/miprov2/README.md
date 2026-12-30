# MIPROv2

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*Optimizing Instructions and Demonstrations for Multi-Stage Language Model Programs*（Krista Opsahl-Ong, Michael J. Ryan, Josh Purtell, David Broman, Christopher Potts, Matei Zaharia, Omar Khattab, EMNLP 2024, [arXiv:2406.11695](https://arxiv.org/abs/2406.11695)）
- **参考代码仓库**：[`stanfordnlp/dspy`](https://github.com/stanfordnlp/dspy)（MIT License）
- **参考版本**：commit `2c90703aae625a5513fa5b9ca78b4c6fe75c7d58`
- **核心参考文件**：
  - `dspy/teleprompt/mipro_optimizer_v2.py`（`MIPROv2` 主流程、`AUTO_RUN_SETTINGS`、三阶段编排与 TPE 贝叶斯搜索）
  - `dspy/propose/grounded_proposer.py`（`GroundedProposer`、`TIPS` 提示工程策略集、`DescribeProgram`、`GenerateSingleModuleInstruction`）
  - `dspy/propose/dataset_summary_generator.py`（`create_dataset_summary` 分批观察、`COMPLETE` 提前停止与 `ObservationSummarizer`）
  - `dspy/teleprompt/utils.py`（`create_n_fewshot_demo_sets`、minibatch 评估与均值最优组合挑选）
  - `dspy/propose/utils.py`（`strip_prefix` 与示例格式化工具）

### 算法原理与核心流程

MIPROv2 将提示词优化拆分为**「先构造离散候选空间，再以贝叶斯优化（TPE）联合搜索 `(instruction, few-shot demos)` 组合」**的三阶段流水线：

```text
INIT   : 在完整 Validation 上评估初始快照 root -> 记录 baseline 组合 (0, 0) 与基线分
  │
  ▼
STEP 1 : BOOTSTRAP DEMOS（仅用 Train 公开证据）
         - 在 Train（或 bootstrap_pool_size 子集）上评估 root，按 metric_threshold 筛选成功轨迹
         - 构造 N_fewshot 组候选示例集合：set 0 为 Zero-shot 空集，其余含 Labeled（公开参考存在时）
           与随机尺寸 k ∈ [1, max_bootstrapped_demos] 的 Bootstrapped 示例集
         - Zero-shot 模式下仍抽取最多 3 条上下文 demo 供 Step 2 grounding，随后清空搜索 demo 空间
  │
  ▼
STEP 2 : GROUNDED INSTRUCTION PROPOSAL（MIPROv2Proposer / Diagnose）
         - [data_aware_proposer] 分批观察 Train 公开题面（连续 5 次 COMPLETE 提前终止）并总结数据集摘要
         - [program_aware_proposer] 概括可编辑 Prompt 文件目标与职责
         - 固定 instruction_candidates[0] 为原始种子指令；结合摘要、抽样 demos 与 6 类 TIPS
           生成其余 N_instruct - 1 条多样化候选指令
  │
  ▼
STEP 3 : BAYESIAN OPTIMIZATION TRIALS（CategoricalTPE + MIPROv2PromptComposer）
         - 迭代 num_trials 轮（受 loop.max_attempts 约束），每轮由内置多变量离散 TPE 提议组合
         - 确定性将 (instruction, demos) 经分隔标记块合成写入 Prompt 文件并经 ResourceGuard 校验
         - minibatch=true ：在随机 Train minibatch 评估并更新 TPE；每隔 minibatch_full_eval_steps 轮
           及末轮，挑选未全量验证且 minibatch 均值最高的组合执行完整 Validation 评估并回灌 TPE
         - minibatch=false：每轮直接执行完整 Validation 评估（同内容快照自动缓存复用）
  │
  ▼
FINAL  : 从所有已完成完整 Validation 评估的快照（含 baseline）中选出主指标最优版本交付
```

- **适用场景**：系统提示词与 Few-Shot 示例的联合自动优化（问答、数学推理、多跳检索、指令遵循），也可将 `max_bootstrapped_demos: 0` 与 `max_labeled_demos: 0` 设为零切换为纯指令 **Zero-shot MIPROv2**，作为与 `GEPA`、`OPRO`、`EvoPrompt`、`TextGrad` 做横向对照的核心 D1 标杆算法。
- **关键配置参数**：
  - 预设与候选空间：`auto`（`null` | `light` | `medium` | `heavy`）、`num_candidates`（默认 `6`）、`num_instruct_candidates`、`num_fewshot_candidates`、`num_trials`；
  - Demo 构造：`max_bootstrapped_demos`（默认 `4`）、`max_labeled_demos`（默认 `4`）、`bootstrap_pool_size`、`metric_threshold`、`demo_section_header`（默认 `## Examples`）；
  - 提议器开关：`data_aware_proposer`、`program_aware_proposer`、`fewshot_aware_proposer`、`tip_aware_proposer`、`view_data_batch_size`（默认 `10`）、`max_summary_batches`（默认 `10`）；
  - 贝叶斯搜索与评估：`minibatch`（默认 `true`）、`minibatch_size`（默认 `35`）、`minibatch_full_eval_steps`（默认 `5`）、`n_startup_trials`（默认 `10`）、`tpe_gamma`（默认 `0.25`）、`tpe_prior_weight`（默认 `1.0`）、`tpe_multivariate`（默认 `true`）。
- **成本与调用量估算**（记训练集评估规模 $N_{\text{train}}$、验证集规模 $N_{\text{val}}$、可编辑 Prompt 文件数 $V$、候选指令数 $N_I$、实际 TPE 试验轮数 $T = \min(\text{num\_trials}, \text{max\_attempts})$、批大小 $B = \min(\text{minibatch\_size}, N_{\text{train}})$、周期步长 $S = \text{minibatch\_full\_eval\_steps}$）：
  - **Worker 模型调用次数**（集中在 Step 2，Step 3 零 Worker 调用）：
    - 约 $\min(\lceil N_{\text{train}} / B_{\text{view}} \rceil, \text{max\_summary\_batches}) + 1$（数据集摘要，若开启）$+ 1$（程序摘要，若开启）$+ V \times (N_I - 1)$（指令提议）。
  - **Target 任务评估次数**：
    - `minibatch=true`：约 $N_{\text{val}}$（Baseline）$+ N_{\text{train}}$（Step 1 Bootstrap）$+ T \times B$（Train Minibatch 试验）$+ \lceil T / S \rceil \times N_{\text{val}}$（周期性完整 Validation 确认）；
    - `minibatch=false`：约 $N_{\text{val}} + N_{\text{train}} + T_{\text{unique}} \times N_{\text{val}}$（同内容快照自动复用已完成的 Validation 报告）。
    - （`repetitions > 1` 按倍放大；最终 Sealed Test 审计另计。）

### 演进对象（RSI 重点）

- **演进对象**：可编辑的 UTF-8 提示词文件（默认 `prompts/system.md`），通过显式分隔标记块 `<!-- MIPRO_DEMOS_START --> ... <!-- MIPRO_DEMOS_END -->` 将优化后的「指令正文 + Few-Shot 示例集」幂等合成写入文件（空示例集时仅保留纯净指令文本）。不修改评估器、数据集或编排器逻辑本身。
- **CO-RSI 角色映射**：
  - `Scope`：`recipe.yaml` 顶层声明 `scope_limit: {editable: [prompt], readonly: []}`，在 Agent Experiment 模式下仅编辑 `prompt` 类受管资源；
  - `Target`：冻结被测 Agent Harness，在 Step 1（Train Bootstrap）、Step 3（Train Minibatch / 完整 Validation）中加载各候选快照的提示词执行任务；
  - `Worker`：`miprov2_proposer`（Diagnose）通过受管文本模型生成数据集摘要、程序摘要与候选指令；`miprov2_composer`（Optimize）为纯确定性零 LLM 算子，仅负责校验路径并合成写入 Prompt 文件。

---

## 使用

### 接入方式与对照配置

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope.editable: [prompt]` 与 `orchestrator.use: miprov2`，参见 SearchQA 对照示例 [liteagent-searchqa-miprov2.yaml](../../../examples/searchqa/variants/liteagent-searchqa-miprov2.yaml)。
- **Direct Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: miprov2`、`diagnose: miprov2_proposer`、`optimize: miprov2_composer` 与 `filter: resource_guard`。

### 前置约束

1. **数据切分约束**：
   - `Train` 与 `Validation` 均须非空：`Train` 用于 Step 1 Demo Bootstrap、Step 2 数据集摘要与 Step 3 Minibatch 评估；`Validation` 仅在 Baseline、周期性全量确认（或 `minibatch=false` 试验）及最终选版时消费完整报告的汇总标量指标，绝不向模型暴露逐题验证轨迹；
   - `Test` 严格密封，仅在运行结束并通过 `--audit-final` 时执行一次。
2. **Worker 能力要求**：
   - 仅 Step 2 需要支持 OpenAI 兼容文本对话的受管模型 Worker（无需外部 Coding Agent CLI 或连续会话驱动），Step 3 的组合合成与 TPE 搜索完全在本地确定性执行，无 `optuna` 第三方依赖。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法在 Agent Experiment 模式下**仅支持优化 `prompt` 组件**（默认 `prompts/system.md`，`readonly` 为空），Target 必须从当前被评估快照加载对应提示词文件；
   - 若任务本身为单文件多阶段 Prompt，可将多个可编辑 `prompt` 文件加入 `scope.editable`，TPE 将自动扩展为联合搜索空间。

### 常用命令与终态判定

```sh
# 1. 静态配置与组件自检（不发模型请求）
corsi doctor --config examples/searchqa/variants/liteagent-searchqa-miprov2.yaml --components

# 2. 启动 MIPROv2 演进并在结束后执行 Sealed Test 审计
corsi run --config examples/searchqa/variants/liteagent-searchqa-miprov2.yaml --output local_runs/searchqa/miprov2 --audit-final

# 3. 中断后断点续跑（复用 Step 1-2 候选池、已提交试验、TPE 观测与完整 Validation 评估）
corsi run --resume --output local_runs/searchqa/miprov2 --audit-final

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/miprov2 --format json
```

- **终态判定**：正常结束时 `reason` 为 `max_trials`、`attempt_limit` 或 `deadline`，`selected_version` 非空，`selected_evaluation` 指向所选快照的完整 Validation 报告。若某轮候选组合被 `Filter` 拒绝，对应 attempt 终态为 `rejected_filter` 且不影响后续试验；若所有新组合均未超过基线，将安全回落交付 `root` 与 `baseline` 评估报告。

---

## 与原论文/官方仓库未完全对齐项

基于 `stanfordnlp/dspy` commit `2c90703aae625a5513fa5b9ca78b4c6fe75c7d58` 逐项核对：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 进程内多 Predictor DSPy 程序图与中间模块追踪 | 针对 `dspy.Module.predictors()` 逐 Predictor 拦截中间输入/输出 trace，并联合优化多节点 `(signature.instructions, demos)` | 黑盒 Target 不暴露内部 Predictor 图；按 `Scope` 声明的可编辑 Prompt 文件维度（单文件为标准情形，多文件自然扩展为多变量 TPE）联合优化 `(instruction, demos)` | 底座 Target 为沙箱隔离黑盒，且快照按受管文件管理 | 对单 Prompt Agent 任务完全等价；对多阶段串联程序仅能按独立 Prompt 文件粒度优化，无法捕获中间隐式 Predictor trace | **底座能力补齐**（`GAP-010`）：在 Target 与评估协议中引入结构化多节点中间变量依赖图追踪 |
| 阶段 1/2 控制面提议与确定性合成借用 `Diagnose`/`Optimize` 阶段 | 原版直接在优化器循环中调用 `prompt_model` 并在内存中修改 `program.predictors()` 对象 | 通过受管控制尝试（`attempt-0, control=True`）路由 `MIPROv2Proposer` 完成数据集摘要与指令提议，再由确定性 `MIPROv2PromptComposer` 写入隔离工作区并通过 `ResourceGuard` 校验 | 内核仅向 `Diagnose`/`Optimize` 注入受管模型与工作区提交原语，且所有调用挂靠在 `Attempt` 账本下 | 不影响算法搜索语义与计量准确性，仅在日志中呈现为一条控制尝试 + 若干试验尝试 | **底座能力补齐**（`GAP-008`）：在内核编排运行时提供独立于候选 `Attempt` 账本的控制面模型调用与确定性快照合成原语 |
| Minibatch 评估切分（`valset` vs `Train` 子集） | 原版在 `compile(student, trainset)` 未显式传 `valset` 时将 `trainset` 拆为 20% `trainset` + 80% `valset`，Step 3 minibatch 与周期性全量评估均在 `valset` 上运行 | CO-RSI 强制 `Validation` 仅允许完整报告且严防过拟合 Validation：`minibatch=true` 时在 **Train 随机子集**执行 minibatch 评估驱动 TPE，每隔 `minibatch_full_eval_steps` 轮及末轮对未验证的均值最高组合执行**完整 Validation** 确认与最终选版；`minibatch=false` 时每轮执行完整 Validation | 严守 CO-RSI `S-05` 评估隔离边界与 `commit_candidate_decision` 完整验证契约 | 避免对 Validation 集过拟合；若 Train 规模较小可适当调小 `minibatch_size` 或直接设置 `minibatch: false` | **刻意不对齐（隔离契约）**：保持 `Validation` 完整可比评估红线不变 |
| Labeled Few-Shot Demos 与独立 Teacher 模型 | `LabeledFewShot` 直接读取 `trainset` 中的真值输出字段；Step 1 支持指定更强的 `teacher` / `teacher_settings` 生成示范轨迹 | CO-RSI 私有真值标签存放在 Benchmark 私有目录中，不对算子暴露；默认由 Step 1 在 `Train` 上以同一受管 Target 产出通过阈值的 **Bootstrapped Demos**（仅当 Benchmark 在 Train `public_feedback` 显式公开参考答案字段时额外构造 Labeled Demos） | 严守 `S-05` 私有评分材料隔离及与 Baseline 的公平模型计量对比 | 对已有较好初始通过率的任务影响甚微；若初始模型在 Train 上几乎零分且无公开参考答案，算法将平滑退化为依赖 Step 2 指令优化 | **刻意不对齐（隔离契约）**：维持公平计量与私有答案隔离 |
| HotPotQA / GSM8K / Iris 等 DSPy 论文内置数据集脚本 | 论文脚本在 DSPy 仓库中直接拉取并切分特定数据集 | 使用 CO-RSI 已有 Benchmark（`searchqa`、`hotpotqa`、`aime` 等）解耦验证，不将数据集耦合进算法包 | Benchmark 接入由 `adapters/benchmarks/` 与 `corsi-adapter` 独立治理 | 不影响算法本体能力 | **Benchmark 补齐**：按 `corsi-adapter` 规范独立接入所需数据集适配器 |

---

## 合理适配说明

1. **零外部依赖的确定性离散多变量 TPE（`tpe.py`）**：
   - 当前项目依赖树不含 `optuna`；本实现在 `corsi/algorithm/miprov2/tpe.py` 洁净室实现了与 `optuna.samplers.TPESampler(multivariate=True)` 语义一致的离散多变量/独立 Parzen 密度估计器（支持 `n_startup_trials`、`tpe_gamma`、`tpe_prior_weight`、`tpe_multivariate` 及 `maximize`/`minimize` 双向优化），在组合总数 $\le 256$ 时精确枚举期望提升比 $\log l(\mathbf{x}) - \log g(\mathbf{x})$，并原生支持 `to_dict()` / `from_dict()` JSON 检查点序列化，确保 `--resume` 与固定 `loop.run_seed` 下的严格可复现性。
2. **基于内容签名的快照去重与完整 Validation 复用**：
   - 当不同组合（例如 bootstrap 池较小时产生的等价空示例集或重复候选）渲染出完全一致的 Prompt 内容时，编排器通过 `content_snapshots` 映射直接复用已有快照与完整 Validation 报告，避免触发 `ResourceGuard` 重复文本拒绝或浪费额外 Target 评估预算。
3. **运行种子与检查点统一**：
   - 编排器声明 `RETIRES_ORCHESTRATOR_SEED = True`，统一从 `loop.run_seed` 派生各阶段随机种子（`config.seed` 仅保留作旧归档恢复兼容）；
   - 通过 `MIPROv2Checkpoint`（`corsi/algorithm/miprov2/checkpoint.py`）持久化候选池、TPE 观测历史、`minibatch_scores`、`full_val_evals` 与 `eval_ids`，支持 `--resume` 断点无损续跑（跳过已完成的 Step 1-2 Worker 调用与已提交轮次），并在评分条件变化时拒绝不兼容的检查点导入。
