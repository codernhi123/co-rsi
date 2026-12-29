# AutoSaddler

## 算法简介与演进对象

### 来源与参考版本

- **论文**：*AutoSaddler: Automatic Harness Optimization with Durable Updates from Agent Execution Traces*（Sungho Park, Wonjoong Kim, Rongyuan Tan, Jue Zhang, Wook-Shin Han, Pengfei Gao, Chanyoung Park, Yongqiang Yao, Rao Fu, Elsie Nallipogu, Qingwei Lin, Saravan Rajmohan, Dongmei Zhang; POSTECH / KAIST / SUSTech / Microsoft; NeurIPS 2026; [arXiv:2608.23041v1](https://arxiv.org/abs/2608.23041)）
- **参考代码仓库**：[microsoft/AutoSaddler](https://github.com/microsoft/AutoSaddler)（MIT License）
- **参考版本**：`main`（commit `bb0217ae9743e5e1bc3428458fd2d75be3f67894`）
- **核心参考文件**：
  - `src/autosaddler/v2/core/engine.py`（离线小批次演进主循环、Seed 验证评测、Evolution/Diagnosis-Patch/Reflection 三会话生命周期、延迟反思队列与最终排名选版）
  - `src/autosaddler/v2/core/policies.py`（`FixedTaskSelectionPolicy`、`EpochShuffledTaskSelectionPolicy`、`MatchedValidStrictImprovement`、`FullOnAcceptDevelopment`、`MeanDevelopmentRanking`、`BudgetPolicy`）
  - `src/autosaddler/v2/core/domain.py`、`run_state.py`（内容寻址候选记录、`PatchVerdict`、`Lesson` 与事件溯源状态）
  - `src/autosaddler/v2/harness/component_map.py`、`git.py`（全文件/单元级多父本组合 `compose(CompositionPlan)` 与差异摘要）
  - `src/autosaddler/v2/prompting/history.py`（事件派生的规范 EvoDAG 历史视图）
  - `src/autosaddler/v2/prompting/methodology/system/optimizer-invariants.md`、`prompts/{evolve,diagnose,reflect}-method.md`、`skills/{history-analysis,causal-diagnosis,verification-baseline}/SKILL.md`
  - `src/autosaddler/v2/plugins/meta_are/prompt_pack.py`、`verification.py`（Capability → Steering 分阶段补丁调度、Python 语法/JSON/Hook 校验、Steering 范围边界与反作弊检查）

### 算法原理与核心流程

AutoSaddler 将 Agent Harness 演进建模为**基于执行轨迹的离线小批次学习（Offline Mini-Batch Learning over Textual Harness Parameters）**，围绕**深度因果诊断（In-Depth Diagnosis）**、**结构化分阶段干预（Structured Intervention & Phased Patch Scheduling）**与**泛化感知选择（Generalization-Aware Selection via Validation & EvoDAG）**三支柱迭代生成持久、低回归的 Harness 更新：

```text
INIT: 在完整 Validation (D_dev) 上评估初始种子快照 C0 -> 初始化 EvoDAG（accepted = [C0]）
  │
  ▼ (iteration = 0, 1, ..., max_iterations - 1，受 max_rollouts / max_attempts / budget 约束)
0. DRAIN    : 执行上一轮排期的延迟 Reflection 会话，将提炼出的因果/随机性教训写入 EvoDAG
1. SAMPLE   : 按 epoch_shuffled（确定性逐 epoch 洗牌）或 fixed 策略抽取 Train 小批次 B_n（大小 B）
              按 Phased Patch Scheduling 确定当前阶段：iteration + 1 <= k 为 capability，之后为 steering
2. EVOLVE   : Evolution Session 审阅完整 EvoDAG（Dev 汇总分、回归历史、diff 与教训，遵循 Anti-Sunk-Cost 原则），
              选择 base parent，并可选按整文件粒度组合多个已接纳父本的互补改动 -> working_parent
3. MEASURE  : 在 B_n 上评估 working_parent（train_before）；若全员通过则记 no_training_failures 结束本轮
4. DIAGNOSE : Diagnosis-Patch Session 结合 EvoDAG 历史、Train 失败轨迹与 Harness 代码完成根因因果链分析，
   + PATCH    按补丁分类学（Prompt / Tool / Middleware × 9 子类）与当前阶段（Capability / Steering）生成补丁
5. VERIFY   : 静态校验（Python 语法、JSON/hook.json 协议、可选 Steering 禁改代码边界、Anti-Cheating 禁硬编码 Train ID）
              + CO-RSI Filter（如 resource_guard）；不通过记 mutation_rejected
6. ACCEPT   : 在同一 B_n 上复测 child（train_after），执行 MatchedValidStrictImprovement 严格提升准入；
              若 accepted 且 development_policy='full_on_accept'，在完整 Validation 上评估 child 泛化分
7. SCHEDULE : 排期延迟 Reflection（无论接纳或拒绝均执行，对比前后轨迹、区分真修复/真回归/随机波动并关联 Dev 汇总分变化）
  │
  ▼
FINALIZE: 排空剩余延迟 Reflection -> 按 MeanDevelopmentRanking（同分取较晚接纳者）交付 Validation 最优候选
```

- **适用场景**：长程多步工具交互与复杂 Agent Harness 演进任务（同时涵盖提示词规则、技能文档、工具接口/实现、PreToolUse Hook 与 Agent 循环逻辑），特别适合需要兼顾“先补齐工具/循环能力，再精细收敛文本引导”并抑制跨分布回归的场景。
- **成本与调用量估算**（记总迭代轮数为 $T \le \text{max\_iterations}$、小批次大小为 $B = \text{batch\_size}$、训练全通提前跳过轮数为 $T_{\text{skip}}$、通过验证并复测的轮数为 $T_{\text{eval}} \le T - T_{\text{skip}}$、被小批次接纳并触发 Validation 的轮数为 $T_{\text{acc}} \le T_{\text{eval}}$、验证集题数为 $N_{\text{val}}$）：
  - **Target 任务评估次数**：
    - 初始基线：$N_{\text{val}}$；
    - 迭代小批次训练评估：$(T + T_{\text{eval}}) \cdot B$；
    - 接纳候选泛化验证：$T_{\text{acc}} \cdot N_{\text{val}}$；
    - 全程合计约 $(1 + T_{\text{acc}}) \cdot N_{\text{val}} + (T + T_{\text{eval}}) \cdot B$ 次（另计 Sealed Test 审计与 `repetitions > 1` 系数）。
  - **Worker 模型调用次数**：
    - 每轮非跳过迭代：至多 `1` 次 Evolution（多父本时触发）+ `1` 次 Diagnosis-Patch 分析 + `1` 次 Optimize 补丁生成（默认 `autosaddler_editor` 单次调用）+ `1` 次 Reflection；全文件多父本组合（`mode="compose"`）为确定性零模型调用；
    - 全程约 $2(T - T_{\text{skip}}) + T_{\text{eval}} + \max(0, T - 1)$ 次受管文本模型调用（不含 `session_retries` 格式重试开销）。

### 演进对象（RSI 重点）

- **演进对象**：多组件 Agent Harness（对应论文 $\theta = (\theta_{\text{prompt}}, \theta_{\text{tool}}, \theta_{\text{middleware}})$），覆盖 `prompt`、`skill`、`tool`、`plugin`、`code` 与 `config` 全组件空间（例如 `prompts/system.md`、`skills/**`、工具脚本、`hook.json`、`runtime/agent.py` 与 `agent.yaml`）。算法不修改模型权重，也不修改评估器或数据集。
- **CO-RSI 角色映射**：
  - `Scope`：开放多组件边界（`scope_limit: {editable: any, readonly: any}`），由底座 `ScopeGuard` 强制执行编辑边界，并叠加 AutoSaddler 的 `verify_python_syntax`、`verify_json_and_hooks`、`enforce_steering_scope` 与 `anti_cheating` 静态校验；
  - `Target`：冻结任务评估器与运行环境，在 `Train` 小批次提供逐题得分与公开执行轨迹，在 `Validation` 仅输出汇总标量分用于 EvoDAG 泛化判断与最终选版（严守 `S-05` 隔离，绝不暴露 Validation 逐题轨迹或任何 Test 信息）；
  - `Worker`：`diagnose/autosaddler_diagnoser` 承担深度因果诊断（`diagnose_patch`）；只读扩展角色 `evolver/autosaddler_evolver` 承担 Evolution 父本与组合规划（`evolve`）、`reflector/autosaddler_reflector` 承担对比反思（`reflect`）；`optimize/autosaddler_editor` 承担结构化补丁应用（`patch`）及确定性整文件多父本组合（`compose`）。

## 使用

### 接入方式

- **Experiment 单文件配置（推荐）**：设置 `target.kind: agent`、`scope` 与 `orchestrator.use: autosaddler`，参见 SearchQA 基础示例 [examples/searchqa/recipe.yaml](../../../examples/searchqa/recipe.yaml) 与算法模板 [recipe.yaml](recipe.yaml)。
- **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，默认绑定 `orchestrator.use: autosaddler`、`diagnose: autosaddler_diagnoser`、`evolver: autosaddler_evolver`、`reflector: autosaddler_reflector`、`optimize: autosaddler_editor` 与 `filter: resource_guard`。

### 前置约束

1. **数据切分约束**：
   - `Train` 必须非空，用于每轮小批次采样（`epoch_shuffled` / `fixed`）、失败轨迹诊断与同批复测准入；
   - 当 `development_policy: full_on_accept`（默认）时，`Validation` 必须非空，仅向 EvoDAG、Evolution/Reflection 与最终选版暴露**汇总标量指标**（`dev_score`），严禁暴露 Validation 逐题输出/轨迹；当 `development_policy: never` 时允许纯 `Train` 切分运行，不触发 `baseline` 或末尾 `Validation` 评测，直接交付最新已接纳候选；`Test` 严格密封留待 `--audit-final` 最终审计。
2. **Worker 能力要求**：
   - 默认路径（`autosaddler_diagnoser` / `autosaddler_evolver` / `autosaddler_reflector` + `autosaddler_editor`）仅需标准 OpenAI 兼容文本模型 Worker，无需外部 Coding Agent CLI，跨 Linux/Windows 通用；
   - 如需多轮交互式文件编辑，可将 `orchestrator.operators.optimize` 替换为受管 `native_agent` 或 `agentic_mutator`（注意全文件多父本确定性组合依赖 `autosaddler_editor`，替换后建议设置 `enable_composition: false`）。
3. **Target 与 Scope 边界**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法属于**多组件全栈 Harness 演进算法**，适用于同时包含提示词、技能、工具、Hook 或控制循环代码的 Harness；
   - 若仅优化纯文本/Prompt 文件（如仅编辑 `prompts/**`、`skills/**`），可保持 `enforce_steering_scope: false`；若同时编辑可执行 `.py` 代码与声明式提示/Hook，可开启 `enforce_steering_scope: true` 在 Refinement（Steering）阶段强制禁止改动 `.py` 文件；
   - 修改非 `prompts/`、`skills/` 路径（如 `tools/`、`runtime/`、`agent.yaml`、`hook.json`）时，须按平台安全策略启用 `target.runtime.trusted_model_gateway: true`。

### 常用命令

准备好 Python 环境（`.venv`）、数据与模型环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`）后执行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
# 1. 静态组件与配置自检（不发模型请求）
corsi doctor --config examples/searchqa/recipe.yaml --components

# 2. 启动演进并在结束时执行 Sealed Test 最终审计（可在配置中指定 orchestrator.use: autosaddler）
corsi run --config examples/searchqa/recipe.yaml --output local_runs/searchqa/autosaddler --audit-final

# 3. 断点续跑（复用已提交的会话调用、评测结果与计量）
corsi run --resume --output local_runs/searchqa/autosaddler --audit-final

# 4. 查看结构化报告
corsi report --output local_runs/searchqa/autosaddler --format json
```

### 成功与正常淘汰判定

- 正常运行结束时，`reason` 为 `max_iterations`、`max_rollouts`、`attempt_limit`、`budget_exhausted`、`deadline` 或 `evaluation_only`（当 `loop.max_attempts: 0` 时），`selected_version` 非空并指向已接纳候选中 Validation 汇总分最高的快照（同分优先较晚接纳版本；若无候选通过小批次准入则交付 `C0` 基线）。
- 单轮迭代中出现 `no_training_failures`（当前小批次全通）、`mutation_rejected`（静态校验/Filter 未通过或诊断重试耗尽）、或 `declined`（小批次复测未严格优于父本，不触发 Validation 但仍执行 Reflection 提取反面教训），均属于 AutoSaddler 正常演进策略行为，而非运行故障。

### 关键配置参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `max_iterations` | `6` | 最大演进迭代轮数（配合 `loop.max_attempts` 与 `max_rollouts` 共同生效） |
| `max_rollouts` | `null` | 可选总任务评测 rollout 上限（对齐 V2 `BudgetPolicy`，达上限后停止开启新迭代） |
| `task_selection` | `epoch_shuffled` | 小批次采样策略：`epoch_shuffled`（逐 epoch 确定性洗牌不放回）或 `fixed`（固定滑窗循环） |
| `batch_size` | `3` | 每轮训练小批次题数 $B$ |
| `capability_phase_iterations` | `null` | 显式指定 Capability 探索阶段轮数 $k$；为 `null` 时按论文公式 $k = E \cdot \lceil \|\mathcal{D}_{\text{train}}\| / B \rceil$ 自动计算 |
| `capability_phase_epochs` | `1` | 自动计算过渡点 $k$ 时的 Capability 阶段 epoch 数 $E$（论文默认 $E=1$） |
| `acceptance_policy` | `matched_valid_strict_improvement` | 同批复测准入策略：仅在前后均有效评分的匹配题上比较均分，要求严格提升 |
| `development_policy` | `full_on_accept` | 验证集触发策略：`full_on_accept`（小批次接纳后全量评估 Validation）或 `never`（对应论文消融） |
| `ranking_policy` | `mean_development_score` | 最终选版策略：按已接纳候选的 Validation 均值排名，同分取较晚接纳者 |
| `pass_threshold` | `1.0` | 单题判定通过的分数阈值（用于 `no_training_failures` 判定与 `fixed/regressed/still_failing/still_passing` 分类；连续指标如 F1 可设为 `0.8`） |
| `enable_reflection` | `true` | 是否启用延迟 Reflection 会话与 EvoDAG 教训累积 |
| `enable_composition` | `true` | 是否在 Evolution Session 允许全文件多父本组合（`component_sources`） |
| `skip_evolve_when_single_parent` | `true` | 仅存在种子 `C0` 时是否跳过单选项 Evolution LLM 调用（设为 `false` 则每轮均调用） |
| `enforce_steering_scope` | `false` | 是否在 `steering` 阶段静态拒绝修改 `steering_forbidden_extensions`（如 `.py`）文件 |
| `steering_forbidden_extensions` | `[".py"]` | `enforce_steering_scope: true` 时在 `steering` 阶段禁止修改的文件后缀列表 |
| `anti_cheating` | `true` | 是否扫描变更文本文件，拒绝新引入配置中训练题号（长度 $\ge 4$）的硬编码作弊补丁 |
| `verify_python_syntax` / `verify_json_and_hooks` | `true` / `true` | 是否静态校验变更 `.py` 语法编译以及 `.json` / `hook.json`（`PreToolUse` schema）合法性 |
| `session_retries` | `2` | Evolution / Diagnosis-Patch / Reflection 会话 JSON/schema 校验失败时的重试次数 |
| `max_evidence_chars` / `max_trace_chars` / `max_diff_chars` | `24000` / `3000` / `4000` | 传给模型上下文的证据字符总预算、单题轨迹预算与单条 EvoDAG diff 预算 |
| `loop.run_seed` | `42`（示例配方） | 控制 `epoch_shuffled` 小批次洗牌的确定性随机种子（统一配置于 `loop.run_seed`，不再使用 `orchestrator.config.seed`） |

## 与原论文/官方仓库未完全对齐项

基于参考仓库 [microsoft/AutoSaddler（commit `bb0217ae9743e5e1bc3428458fd2d75be3f67894`）](https://github.com/microsoft/AutoSaddler) 与论文 `arXiv:2608.23041v1`，以下项因框架底座边界或独立 Benchmark 归属存在差异：

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 三类优化会话内的多轮交互式文件浏览与命令执行（CA-SDK / Copilot SDK / Codex CLI） | 原实现通过外部 Coding Agent SDK 在隔离工作区挂载 `.autosaddler/history/` 与完整轨迹文件，允许模型按需多轮读文件、grep 长轨迹并运行 `patch-verification` 命令（如 `uv run python -c import_check`）后提交结构化输出与工作区 diff。 | 默认跨平台路径通过确定性编排器将有界 EvoDAG 历史（候选、边 diff、迭代记录与教训）、Train 轨迹与可见代码组装后交给受管 `autosaddler_diagnoser` / `autosaddler_evolver` / `autosaddler_reflector` + `autosaddler_editor` 执行，并由编排器执行静态语法/JSON/Hook/Steering/Anti-Cheating 校验及 CO-RSI `Filter` 与沙箱评估。 | CO-RSI 底座尚缺带会话压缩、受管工具回调与 `--resume` 精确计量的长生命周期 Agentic Coordinator/Editor 协议（见 `GAP-004`），且沙箱边界（`S-28`）不允许编排器在宿主机直接执行不受管 `subprocess` 命令。 | 对中小规模代码库与常规轨迹场景影响有限；对超长多文件轨迹（几十万字符）或需导入运行期依赖才能发现的复杂代码错误，单次有界上下文分析可能不如多轮按需 grep 与本地 import 探测深入。 | **底座能力补齐**：补齐 `GAP-004`（长生命周期受管 Agentic Coordinator/Editor 与容器内受管自检命令协议），在受管沙箱内直接承载 `.autosaddler/history/` 浏览与运行期 `import_check` 验证。 |
| 论文实验基准 GAIA2（Meta-ARE）与 SWE-Bench Pro 适配器 | 论文在 GAIA2（Meta-ARE 默认 ReAct Agent）、SWE-Bench Pro（SWE-agent）和 Terminal-Bench 2.0（Terminus 2）三个基准上验证跨 Universe/跨仓库泛化。 | CO-RSI 已内置 `terminal_bench_2`、`swebench`、`searchqa`、`appworld` 等基准，可直接运行 AutoSaddler；GAIA2（Meta-ARE）与 SWE-Bench Pro 适配器尚未内置。 | 独立 Benchmark 与专用 Harness 适配器归属 `corsi-adapter` 单独管理，不耦合在算法包内。 | 不影响 AutoSaddler 在 CO-RSI 现有基准（如 SearchQA、Terminal-Bench 2.0、SWE-bench）上的演进与横向公平对比；若需完全复现论文表 2/表 3 数值需先接入对应基准。 | **Benchmark 补齐**：按 `corsi-adapter` 规范补齐 GAIA2（Meta-ARE）与 SWE-Bench Pro Benchmark 适配器及数据切分清单。 |

## 合理适配说明

- **默认跨平台零外部 CLI 依赖与严格 `--resume`**：将 AutoSaddler V2 的事件溯源语义映射到 CO-RSI 内核持久化原语（稳定 `key` 受管调用/评测 + `commit_round` 检查点 + `AutoSaddlerCheckpoint`），所有阶段调用、Train/Val 评测与延迟 Reflection 在轮中中断后均可零重复扣费恢复；同时在 `AutoSaddlerEditor` 中内置确定性整文件多父本组合（`mode="compose"`），严格受 CO-RSI `ScopeGuard` 约束并保留 `additional_sources` 谱系引用。
- **Anti-Cheating 短题号误报防护**：V2 `MetaAREVerifier` 对 GAIA2 长场景 ID 执行精确子串匹配；为兼容 CO-RSI 中可能出现极短数字题号（如 `"1"`、`"2"`）的通用基准，静态反作弊检查仅对长度 $\ge 4$ 的 `train_case_ids` 且仅针对候选相对父本**新增出现**的标识符触发拦截，避免对常规提示词编号（如 `"Rule 1."`）造成误杀。
- **单父本跳过冗余 Evolution 调用开关**：当 `accepted_candidate_ids` 仅包含初始种子 `C0`（迭代 0）时，默认 `skip_evolve_when_single_parent: true` 直接以 `C0` 为父本以节省一次无分支决策的模型调用；设为 `false` 可与 V2 保持逐轮执行 Evolution Session 的行为一致。
- **单文件示例默认超参轻量化**：官方 `configs/v2/meta_are_full.yaml` 面向大规模 GAIA2 2-epoch 长跑（`max_iterations: 2000`、`capability_phase_iterations: 25`）；CO-RSI 内置 `recipe.yaml` 与 SearchQA 对照配置采用更轻量的默认轮数（`max_iterations: 6`、`batch_size: 3/4`）与适配连续 F1 指标的 `pass_threshold: 0.8`，长程实验可直接调大配置值。
