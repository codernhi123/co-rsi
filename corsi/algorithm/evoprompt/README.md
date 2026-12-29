# EvoPrompt

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*Connecting Large Language Models with Evolutionary Algorithms Yields Powerful Prompt Optimizers*（Qingyan Guo, Rui Wang, Junliang Guo, Bei Li, Kaitao Song, Xu Tan, Guoqing Liu, Jiang Bian, Yujiu Yang, ICLR 2024, [arXiv:2309.08532v3](https://arxiv.org/abs/2309.08532)）
- **参考代码仓库**：[beeevita/EvoPrompt](https://github.com/beeevita/EvoPrompt)（MIT License）
- **参考版本**：`main` 分支 commit `94caff336555df99acc5c338c7930c40cc550ad9`
- **核心参考文件**：
  - `evoluter.py`（`Evoluter` 初始化、`GAEvoluter` 遗传算法、`DEEvoluter` 差分进化主循环）
  - `evolution.py`（`ga_evo`、`de_evo` 入口）
  - `args.py`（全部算法超参默认值与开关）
  - `utils.py`（`get_final_prompt` 标签抽取与 `k_init_pop` 初始种群筛选）
  - `llm_client.py`（Figure 4 变体改写 `paraphrase` 模板与对话调用）
  - `data/template_de.py`（DE `v1`/`v2`/`v3` 三类一步示范提示词模板）
  - `data/template_ga.py`（GA 交叉+变异一步示范提示词模板）
  - `BBH/evoluter.py`（推理任务进化主循环）

### 算法原理与核心流程

EvoPrompt 将大语言模型的自然语言改写能力与经典进化算法（Evolutionary Algorithms, EA）的全局搜索机制结合，在不依赖模型梯度、参数或逐题失败反思轨迹的前提下，维护大小为 $N$ 的离散提示词种群并按代演化：

- **遗传算法（`evo_mode: ga`）**：每代按适应度（默认轮盘赌 `wheel`，可选 `tour` 锦标赛或 `random` 随机）采样父本对，由 LLM 依次执行交叉（Crossover）与变异（Mutation）生成 $N$ 个子代；默认采用 `topk` 将父代与子代合并去重后保留得分最高的 $N$ 条提示词（可选 `std` 整代替换）。
- **差分进化（`evo_mode: de`，默认）**：对种群中每条基提示词 $p_j$，抽取互斥供体 $(a, b, c)$（默认 `donor_random: false` 时取当前全局最佳 $p_{\text{best}}$ 作为 Prompt 3），由 LLM 识别 $a, b$ 的差异部分并仅对差异部分变异，随后与 Prompt 3 组合并与 $p_j$ 交叉生成试验提示词 $p_j'$；仅当 $p_j'$ 在训练集上严格优于 $p_j$ 时替换该槽位。

```text
Seed (root) [+ 可选 initial_prompts]
  -> Baseline Validation 评估 & Train 评估
  -> 初始种群构造 (k_init_pop + Figure 4 Paraphrase 扩充至 N)
  -> for gen in 1..budget:
       [DE] 逐槽采样供体 (a, b, best/random) -> DE 差异变异交叉 -> Filter -> Train 评估 -> 槽位贪心择优
       [GA] 按 wheel/tour/random 采样父本对   -> GA 交叉变异     -> Filter -> Train 评估 -> topk/std 更新种群
       -> commit_round 持久化种群与注册表
  -> 终局 Validation 选版 (root + 终代种群 Top-K) -> promote 最佳快照
```

- **适用场景**：无梯度黑盒模型或固定 Harness 的离散指令（System Prompt / Task Instruction）自动优化，适合分类、问答、生成、推理等仅凭标量评分即可评价提示词优劣的任务，且支持从低质量初始提示词起步（论文表明 DE 在较弱初始提示词与复杂任务上更具逃离局部最优的能力）。
- **成本与调用量估算**（记种群规模为 $N = \text{popsize}$、进化代数为 $T = \text{budget}$、重复评测次数为 $R = \text{repetitions}$、可选手工额外种子数为 $M = |\text{initial\_prompts}|$、终局验证候选上限为 $K = \text{max\_val\_candidates}$）：
  - **Worker 模型调用次数**（不含重复/空响应重试）：
    - 默认单种子起步（$M = 0$）：初始化 $(N - 1)$ 次 Paraphrase + 演进 $T \times N$ 次 GA/DE，合计 $(T + 1) \cdot N - 1$ 次；
    - 给定 $M \ge N$ 条 `initial_prompts` 且 `initial_mode` 为 `topk`/`bottomk`/`randomk` 时：初始化 $0$ 次，合计 $T \times N$ 次。
  - **Target 评估任务次数**（若未触发重复指令去重提前跳过，最终 Sealed Test 审计另计）：
    - **Train 题次**：最多 $\bigl(1 + M + \text{init\_para} + T \times N\bigr) \times N_{\text{train}} \times R$ 次（单种子起步时 $\text{init\_para} = N - 1$，上限为 $(T + 1) \cdot N \times N_{\text{train}} \times R$）；开启 `deduplicate_population: true` 时重复提示词在 `ResourceGuard` 阶段跳过评测并复用缓存分数；
    - **Validation 题次**：至多 $(1 + \min(K, N_{\text{unique}})) \times N_{\text{val}} \times R$ 次（启动时 1 次 `baseline` + 终局至多 $K$ 个非 root 候选）。

### 演进对象（RSI 重点）

- **演进对象**：单个离散自然语言提示词文件（如 `prompts/system.md`），纯 UTF-8 文本。不修改模型权重、技能目录（`skills/`）、工具或 Harness 源码。
- **CO-RSI 角色映射**：
  - `Scope`：仅开放单个 `prompt` 组件文件可编辑（`scope_limit` 约束 `scope.editable: [prompt]`、`scope.readonly: []`，`scope.modules.instruction` 仅含一个文件如 `prompts/system.md`）；
  - `Target`：冻结模型与 Harness 内核，执行任务时从被评估快照加载更新后的指令文件；
  - `Worker`：纯模型对话调用（`required_capabilities = ("model",)`），通过 `evoprompt_evolver` 执行 Paraphrase / GA / DE 进化提示词生成，无需文件编辑 Agent 工具或 `trusted_model_gateway`。

## 使用

### 接入方式

- **Experiment 单文件配置**：设置 `target.kind: agent`、`scope.editable: [prompt]`、`scope.modules.instruction: [prompts/system.md]` 与 `orchestrator.preset: evoprompt`（例如基于 [searchqa/recipe.yaml](../../examples/searchqa/recipe.yaml) 配置 `orchestrator.preset: evoprompt`）。
- **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，绑定 `orchestrator.use: evoprompt`、`optimize: evoprompt_evolver` 与 `filter: resource_guard`（本算法无反思诊断阶段，不绑定 `diagnose`）。

### 前置约束

1. **数据切分约束**：
   - `Train` 与 `Validation` 均必须非空（`Train` 用作进化适应度评估集，`Validation` 严格留出仅用于 `baseline` 与终局 Top-K 选版）；
   - `Test` 严格密封，仅由框架最终审计入口（`--audit-final`）执行一次。
2. **Worker 能力要求**：
   - 仅需支持文本对话调用的受管模型 Worker（`required_capabilities = ("model",)`），无需容器编辑工具、连续会话或自指 `candidate_snapshot`。
3. **Target 与 Scope 边界**：
   - **当接入 SearchQA、AIME、HotpotQA 等具体数据集或新 Benchmark 测试时，注意 EvoPrompt 仅支持优化单个 `prompt` 指令文件**（`scope.editable: [prompt]`、`scope.readonly: []`，且 `Scope` 只能解析出唯一 1 个可编辑 UTF-8 文件，例如 `prompts/system.md`；配置 `skill`、`code` 或多个可编辑文件会在装配或运行期被直接拒绝）；
   - 纯提示词演进不触碰可执行代码，无需额外开启 `target.runtime.trusted_model_gateway`；
   - 若配置 `max_workers > 1` 开启代内并发，需同步确保 `loop.scheduling.quotas.search.frontier` 与 `loop.scheduling.quotas.compute.slots` 均不小于 `min(popsize, max_workers)`。

### 常用命令

准备模型凭据（`MODEL_NAME`、`WORKER_MODEL_NAME`、`OPENAI_API_KEY`、`OPENAI_BASE_URL`）、数据、Docker 与 Broker 后执行：

```sh
# 1. 静态组件与配置自检（不发模型请求）
corsi doctor --config searchqa-evoprompt.yaml --components

# 2. 启动演进并在结束时执行 Sealed Test 最终审计
corsi run --config searchqa-evoprompt.yaml --output local_runs/searchqa/evoprompt --audit-final

# 3. 断点续跑（复用已提交调用、评测与计量）
corsi run --resume --output local_runs/searchqa/evoprompt

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/evoprompt --format json
```

### 成功与正常淘汰判定

- 运行正常结束时，`reason` 为 `max_generations`（或受预算/时限触发 `budget_exhausted` / `deadline` / `attempt_limit`），`selected_version` 非空且具备完整 Validation 评估 `selected_evaluation`，开启 `--audit-final` 时具备完整 Sealed Test 评估。
- 单次尝试出现 `no_change`（生成文本与基线完全相同或重试后仍为空）、`rejected_filter`（例如 `ResourceGuard` 命中 `duplicate_instruction` 并复用已有 Train 得分）或 `rejected_gate`（DE 未超越槽位原提示词、GA `topk` 落出前 $N$ 或初始化种子被 `initial_mode` 筛除）均属正常进化淘汰，不代表运行失败；若出现 `failed` 尝试，需检查对应阶段日志与模型连通性。

### 关键配置参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `evo_mode` | `de` | 进化算法模式：`de`（差分进化，论文默认）或 `ga`（遗传算法） |
| `popsize` | `10` | 种群规模 $N$（`de` 要求 $\ge 4$，`ga` 要求 $\ge 2$；论文 Table 11 默认 `10`） |
| `budget` | `10` | 进化代数 $T$（论文 Table 11 默认 `10`） |
| `sel_mode` | `wheel` | GA 父本选择策略：`wheel`（轮盘赌，默认）、`tour`（锦标赛）或 `random`（随机） |
| `ga_mode` | `topk` | GA 种群更新策略：`topk`（合并去重取前 $N$，默认）或 `std`（子代直接替换） |
| `template` | `v1` | DE 进化模板消融：`v1`（差异变异+Prompt 3，默认）、`v2`（移除 Prompt 3）、`v3`（全量变异） |
| `donor_random` | `false` | DE 的 Prompt 3 来源：`false` 取当前最优提示词（默认），`true` 随机抽取供体 |
| `demo_domain` | `auto` | 对应原仓库模板键名：`auto`（DE 用 `sim`、GA 用 `cls`，两者均内置文本简化 one-shot 示例）、`sim`（DE 为简化示例 / GA 为 SST-5 分类示例）、`cls`（DE 为 SST-5 分类示例 / GA 为简化示例）、`sum`、`qa` |
| `initial_mode` | `para_topk` | 结合 `initial_prompts` 时的初始化策略：`para_topk` / `para_bottomk` / `para_randomk` / `topk` / `bottomk` / `randomk` |
| `initial_prompts` | `[]` | 可选手工/外部初始提示词列表；为空时自动对 `root` 执行 $N - 1$ 次 Paraphrase 扩充种群 |
| `loop.run_seed` | `42`（示例配方） | 显式运行随机种子（统一配置于 `loop.run_seed`，不再写 `orchestrator.config.seed`），保证父本/供体采样与初始化完全可复现 |
| `max_workers` | `1` | 初始化与代内候选生成/评估的受管并发度；`> 1` 时受 `loop.scheduling` 配额校验 |
| `max_generation_retries` | `2` | Worker 输出为空或无法抽取有效提示词时的最大重试次数 |
| `max_val_candidates` | `3` | 终局参与完整 Validation 选版的终代种群 Top-K 数量（不含始终参与比较的 `root`） |
| `deduplicate_population` | `true` | 是否经 `ResourceGuard` 对历史已评测提示词去重并复用其缓存 Train 得分 |

## 与原论文/官方仓库未完全对齐项

基于参考仓库 [beeevita/EvoPrompt](https://github.com/beeevita/EvoPrompt)（commit `94caff336555df99acc5c338c7930c40cc550ad9`），以下项因 CO-RSI 公平隔离契约或独立 Benchmark 归属存在差异（无底座能力缺口）：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 演进期与终局测试集评估口径（Dev/Test 两分 vs Train/Val/Test 三分） | 原仓库 `evoluter.py` 与 `BBH/evoluter.py` 仅切分 `dev` 与 `test`，演进结束时直接把终代种群前 3 名（BBH 为前 `popsize // 2` 名）送入 `test` 评测并报告最高测试分（`cls` 任务还会每 `write_step` 轮定期跑一次 `test`）。 | CO-RSI 以 `Train` 作为进化适应度集合，演进全程不接触 `Validation` 与 `Test`；演进结束后在留出的 `Validation` 集上比较 `root` 与终代 Top-`max_val_candidates` 选出唯一最佳快照，`Test` 仅由 `--audit-final` 密封评估一次。 | 依据 CO-RSI S-05 三分评估引擎规约，严禁在演进与选版过程中泄露或反复探测 Test 集。 | 避免了原仓库在多候选上直接挑最高 Test 分带来的测试集过拟合偏差；由于仅交付单一 Validation 最优提示词，单次测试分可能略保守于原仓库的 Top-3 Test 最大值。 | **刻意不对齐（隔离契约）**：保持 Train / Validation / Sealed Test 三分隔离，确保与仓库内所有算法公平可比。 |
| 论文 31 个 NLP 数据集与任务专属评测包装器 | 原论文在 7 个文本分类集（SST-2、CR、MR、SST-5、AG's News、TREC、Subj，含 Alpaca-7b logit verbalizer 打分）、2 个生成集（SAMSum ROUGE、ASSET SARI）及 22 个 BBH CoT 任务上提供专属数据读取与打分脚本。 | 算法实现保持 Benchmark 无关，直接消费 CO-RSI 任意已注册 Benchmark（如 `searchqa`、`aime`、`hotpotqa`、`musique`、`nq`、`triviaqa` 等）的公开标量指标，并附带 `SearchQA + LiteAgent` 对照配方。 | 独立数据集与评分协议归属 `corsi-adapter` 单独维护，不与演进算法包耦合。 | 不影响核心 GA/DE 进化算法在 CO-RSI 已有问答/推理基准上的有效性；若需逐表复现论文在 SST-5/Subj/SAMSum/ASSET/BBH 上的原始数值，需先补齐对应 Benchmark。 | **Benchmark 补齐**：按 `corsi-adapter` 规范分别接入对应分类/摘要/简化/BBH Benchmark 适配器与数据清单。 |

## 合理适配说明

- **单初始种子自动种群初始化**：CO-RSI 运行统一从单个 `root` 快照启动；当用户未提供 `initial_prompts` 时，编排器保留 `root` 并自动使用论文 Figure 4 原版 Paraphrase 模板生成 `popsize - 1` 个初始变体构成完整初始种群；用户提供 `initial_prompts` 时则完整支持原仓库全部 6 种 `initial_mode`（`para_topk`/`para_bottomk`/`para_randomk`/`topk`/`bottomk`/`randomk`）。
- **重复提示词零冗余评测**：开启 `deduplicate_population: true` 时，`ResourceGuard` 在进入 Target 评测前拦截已评估过的相同提示词（`duplicate_instruction`），编排器直接回查其缓存 Train 得分继续执行 DE 槽位比较或 GA 种群更新，保持数学语义等价同时节省 Target 推理消耗。
- **指标方向与轮盘赌数值稳健性**：原仓库 `fitness / fitness.sum()` 仅假设非负最大化指标且全零时会触发除零 `NaN`；CO-RSI 实现在正值最大化场景严格保持 $p_i = s_i / \sum_j s_j$，同时对 `minimize` 方向自动反相权重并在全零/全等分数时安全退化为均匀分布。
- **受管并发与轮中断点续跑**：默认 `max_workers: 1` 完整保留原版 DE 同代内动态更新 `cur_best_prompt` 的串行语义；设置 `max_workers > 1` 时通过 `runtime.submit_compute` / `runtime.submit_edit` / `runtime.submit_evaluation` / `runtime.wait_any` 在 `loop.scheduling` 配额内并发执行。所有初始化与每槽位结果均持久化至运行归档，轮中中断后执行 `--resume` 可零重复调用续跑。
- **Worker 采样超参委托统一配置**：论文 Appendix B.3 中进化 LLM 默认使用 `temperature=0.5, top_p=0.95`；在 CO-RSI 中该采样参数统一由实验配置的 `worker` 模型适配器控制，便于与仓内其他算法保持同模型同解码条件公平对照。
- **上游模板版权合规**：原仓库 `data/template_de.py`、`data/template_ga.py` 与 `llm_client.py` 中的全部进化提示词模板按原样存放在 `prompts/*.txt` 并随附上游 Microsoft MIT 许可文件 [prompts/LICENSE](prompts/LICENSE)，Python 编排与算子代码按 CO-RSI 规范洁净室独立编写。
