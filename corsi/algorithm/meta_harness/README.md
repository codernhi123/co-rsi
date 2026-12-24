# Meta-Harness

本目录实现论文 *Meta-Harness: End-to-End Optimization of Model Harnesses*（[arXiv:2603.28052](https://arxiv.org/abs/2603.28052)，官方仓库 [stanford-iris-lab/meta-harness](https://github.com/stanford-iris-lab/meta-harness)）在 CO-RSI 中的受管演进版本。

## 使用

### 前置约束

1. **数据切分约束**：`train` 与 `val` 切分均须非空（演进期经验文件系统仅收集 `train` 公开反馈与轨迹，结束后在完整 `val` 上选优，`test` 严格密封）。
2. **Worker 能力要求**：默认通用模式（`meta_harness_diagnose` + `direct_llm_patch`）仅需受管文本模型 Worker；原生文件系统模式（`meta_harness_agentic_proposer`）需配置支持的 Coding Agent 后端与隔离环境；并发 `max_workers > 1` 时需确保 `loop.scheduling` 满足配额。
3. **Target 与 Scope 边界（接入数据集测试必读）**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法属于**多组件 Harness 演进算法**，支持通过 `scope.modules`（必填非空，允许受控子树通配符）指定可优化的 `prompt`、`skill`、`tool`、`code` 或 `config` 组件（可仅开放 `prompts/system.md` 做轻量对比，也可开放完整 Harness 源码）；
   - 一旦可编辑路径超出 `prompts/` 与 `skills/`，按平台安全策略必须启用 `target.runtime.trusted_model_gateway: true`。

### 接入方式

1. **单文件实验配置（推荐）**：在实验 YAML 中配置 `target.kind: agent`、`scope`（`editable` / `modules`）与 `orchestrator.use: meta_harness`，基础 SearchQA 示例参见 [examples/searchqa/recipe.yaml](../../../examples/searchqa/recipe.yaml) 与 [recipe.yaml](recipe.yaml)。
2. **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，按需覆盖 `orchestrator.config` 与 `orchestrator.operators`：
   - **默认通用模式**：`meta_harness_diagnose` + `direct_llm_patch` + `resource_guard`（跨平台兼容，仅需 OpenAI 兼容模型服务）。
   - **原生 Coding Agent 文件系统模式（Linux/POSIX 或容器沙箱）**：将 `diagnose` 设为 `raw_passthrough`、`optimize` 设为 `meta_harness_agentic_proposer`，编排器会将完整历史候选的源码、分数与执行轨迹物化到 `state/experience/` 只读目录树，由 Coding Agent（`workswarm` / `codex` / `pi` / `command`）通过 `grep` / `cat` / `Read` 按需查阅并直接修改工作区。

准备好 Python 环境、数据与模型环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`，可在项目根目录 `.env` 或环境中配置）后，执行自检并启动运行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
corsi doctor --config my-meta-harness-recipe.yaml --components
corsi run --config my-meta-harness-recipe.yaml --output local_runs/searchqa/meta_harness --audit-final
```

若运行中断，可通过原输出目录续跑（自动复用已提交的迭代与调用记录，不重复扣费）：

```sh
corsi run --resume --output local_runs/searchqa/meta_harness --audit-final
```

结束后查看结构化报告：

```sh
corsi report --output local_runs/searchqa/meta_harness --format json
```

运行成功时，报告中的 `selected_version` 非空，其对应的 Validation 评估 `complete: true`；启用 `--audit-final` 时，还应确认最终 Test 评估完整。尝试记录中的 `no_change`、`rejected_filter`（含可选冒烟测试淘汰）表示该候选未被采用，属于正常演进淘汰而非运行失败；运行结束不保证分数一定提升。

可在 [examples/searchqa/recipe.yaml](../../../examples/searchqa/recipe.yaml) 基础上配置 `orchestrator.use: meta_harness` 与 `standard` 划分（Train 32 / Validation 16 / Test 32、5 轮、每轮 2 候选并发与 4 题冒烟预筛），与 `dgm`、`hyperagents` 保持相同任务、切分与模型，可直接用于公平对照。

## 核心机制

1. **全历史经验文件系统（Experience Filesystem）**：每评估一个有效候选，编排器将其完整可见源码、汇总与逐题 Train 分数、平均 token/cost 指标与公开执行轨迹存入经验档案，并生成 `evolution_summary.jsonl`、`frontier.json` 与 `reports/` 迭代复盘报告。在 `meta_harness_agentic_proposer` 下直接物化为 `state/experience/` 只读目录树供 Coding Agent 按需检索；在 `meta_harness_diagnose` 下按 `max_evidence_chars` 预算结构化注入并支持论文 Table 3 的三种消融层级（`full` / `scores_plus_summary` / `scores_only`）。
2. **保真提案协议与防退化规则**：`prompt_templates.py` 保真移植官方 `SKILL.md` 中的核心约束，包括反参数微调（Anti-parameter-tuning，要求提出机制级改动并按 A–F 机制轴轮换探索）、反过拟合（Anti-overfitting，禁止硬编码任务/数据集名称）、可证伪假设（Hypothesis-driven）以及每轮复盘报告（Post-eval reports）。
3. **单轮多候选、可选冒烟校验与 Pareto 前沿**：每轮提出 `candidates_per_iteration` 个候选（支持 `max_workers` 并发），依次经过 `filter`（接口/文件校验）、可选 `smoke_eval_size` 快速冒烟防空输出检查、以及全量 Train 搜索集评估；按 `pareto_mode`（默认 `accuracy_cost` 双目标 `(score, avg_cost)` 非支配前沿，或 `single` 单目标）持续维护 Pareto 前沿。
4. **严格反馈隔离与 Held-out Validation 正式选优**：演进全过程仅暴露 `train` 切分的公开分数与执行轨迹，绝不读取 `val` 逐题轨迹或任何 `test` 数据；搜索结束后在完整 `val` 切分上评估 `root` 与最终 Pareto 前沿候选（最多 `max_val_candidates` 个），提交正式选版 `selected_version`。

## 与原论文 / 官方仓库未完全对齐项

官方仓库中的特定模型封装（`claude_wrapper.py`、`anthropic_caching.py`）、Harbor/Docker 评测脚本与数据集加载器均由 CO-RSI 底座、Worker 适配器与 Benchmark 适配器承接。

在演进算法核心部分，仅保留以下属于合法豁免的未对齐项，其余均已严格对齐：

| 未对齐的内容 | 豁免类别与原因 | 如果要对齐需要做的事情 |
| --- | --- | --- |
| **1. 原论文三个独立评测 Benchmark（Text Classification 在线流式 3+9 数据集、IMO-level 500k 语料检索数学、TerminalBench-2 Harbor 89 任务）** | **独立数据集 / Benchmark 接入**：CO-RSI 已内置 `searchqa`、`swebench`、`aime`、`hotpotqa`、`appworld` 等通用 Benchmark，尚未接入上述三个特定领域 Benchmark。 | **Benchmark 补齐**：若需复现原论文特定领域实验，按 `corsi-adapter` 单独接入对应 `corsi/adapters/benchmark/<domain>/` 并完成离线与真实验收。 |

## 与原实现的其他合理适配说明

除上表外，以下属于向 CO-RSI 工程契约对齐的合理适配，不属于能力缺失：

1. **双 Proposer 路径兼容（Agentic 文件系统 + 通用受管 LLM 诊断）**：原仓库仅绑定 Claude Code CLI；本实现同时提供原生文件系统探索的 `meta_harness_agentic_proposer`（支持 `workswarm` / `codex` / `pi` / 自定义 `command` 如 Claude Code）以及跨平台通用的 `meta_harness_diagnose` + `direct_llm_patch`，确保在 Windows 或无外部 Coding Agent CLI 环境下也可与仓库内其他演进方法公平对照。
2. **多候选按 Slot 独立提交与 Scope 隔离**：原仓库在单次 Claude 会话中写入多个文件并输出 `pending_eval.json`；为满足 CO-RSI `CandidateWorkspace` 每次尝试独立快照、独立计量与 Scope 强制校验的契约，本实现将每轮 `k` 个候选映射为 `k` 个可并发调度的 slot（每个 slot 独立经过 Filter、Smoke 与 Train 评估），并在轮末统一更新经验文件系统与 Pareto 前沿。
3. **Train 搜索集与 Held-out Validation 正式选优**：原论文在 TerminalBench-2 上直接于 89 题上搜索并评测；为满足 CO-RSI 公平对比与防过拟合契约，本实现将搜索期所有轨迹反馈限定在 `train` 切分，搜索结束后在完整 `val` 切分上对 `root` 与最终 Pareto 前沿候选做正式选优（`finish_selected(..., selected_evaluation=...)`）。
4. **显式随机种子与受管断点续跑**：原仓库使用非确定性执行与本地追加日志；本实现按迭代派生确定性 `random.Random(seed + iteration * 997)`，并通过 CO-RSI 的稳定调用键与 `commit_round` 持久化实现无重复扣费的 `--resume` 恢复。

## 关键配置项

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `loop.max_attempts` | `10`（模板推荐） | 最大演进迭代轮数（统一通过 `loop.max_attempts` 控制） |
| `candidates_per_iteration` | `2` | 每轮提议的候选数量 \(k\) |
| `max_workers` | `1` | 同轮多候选并发度（需 `loop.scheduling` 满足配额） |
| `parent_selection` | `best_frontier` | 工作区起点选择：`best_frontier` / `pareto_sample` / `latest` / `root`（全部历史均在经验文件系统中可见） |
| `pareto_mode` | `accuracy_cost` | Pareto 前沿模式：`accuracy_cost`（分数 × 成本双目标）或 `single`（单目标最高分） |
| `proposer_info_mode` | `full` | 论文 Table 3 消融开关：`full`（源码+分数+完整轨迹）/ `scores_plus_summary` / `scores_only` |
| `domain_profile` | `general` | 领域上下文标签：`general` / `text_classification` / `terminal_bench` |
| `smoke_eval_size` | `0` | 可选冒烟测试的 Train 子集题数（`0` 表示跳过） |
| `smoke_min_non_empty` | `1` | 冒烟测试要求的最少非空输出题数 |
| `enable_post_eval_reports` | `true` | 是否每轮自动生成 concise post-eval report 存入 `reports/` |
| `anti_parameter_tuning` | `true` | 是否注入反参数微调与机制轴探索约束 |
| `anti_overfitting` | `true` | 是否注入反任务/数据集过拟合约束 |
| `diagnose_max_attempts` | `3` | `MetaHarnessDiagnose` JSON 解析失败时的最大重试次数 |
| `max_evidence_chars` | `30000` | 非 Agentic 模式下注入诊断提示词的上下文字符上限 |
| `max_traces_per_candidate` | `16` | 每个候选在经验文件系统中保留的最差优先执行轨迹条数 |
| `max_val_candidates` | `5` | 最终完整 Validation 选优的候选上限（始终包含 `root`） |
| `val_selection_rule` | `best_score` | Validation 选优规则：`best_score` 或 `pareto_best_score` |
