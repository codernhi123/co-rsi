# HyperAgents (DGM-H)

本目录实现论文 *HyperAgents*（[arXiv:2603.19461](https://arxiv.org/abs/2603.19461)，官方仓库 [facebookresearch/Hyperagents](https://github.com/facebookresearch/Hyperagents)）中的 **DGM-Hyperagents (DGM-H)** 在 CO-RSI 中的受管演进版本。

## 使用

### 前置约束

1. **数据切分约束**：`train` 与 `val` 切分均须非空（Meta Agent 反思与 Archive 摘要严守仅 `train` 公开反馈；`val` 仅用于汇总标量分采样与终态选优，`test` 严格密封）。
2. **Worker 能力要求**：默认路径（`hyperagents_meta_reflect` + `direct_llm_patch`）仅需受管文本模型 Worker；如需代码级自指 Worker，在 `worker` 配置 `source: candidate_snapshot` 并绑定 `native_agent`。
3. **Target 与 Scope 边界（接入数据集测试必读）**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法属于**多组件 Harness（Task + Meta 共演化）算法**，支持通过 `scope.modules`（必填非空，允许受控子树通配符）优化 `prompt`、`skill`、`tool`、`code` 或 `config` 组件；
   - **特别注意**：`Scope` / `scope.modules` 必须同时覆盖待优化的 Task Agent 资产与 `meta_agent_paths`（默认 `prompts/meta_agent.md`），否则 Meta Agent 策略文件无法参与自修改；
   - 若可编辑路径超出 `prompts/` 与 `skills/`，按平台安全策略必须启用 `target.runtime.trusted_model_gateway: true`。

### 接入方式

1. **单文件实验配置（推荐）**：在实验 YAML 中配置 `target.kind: agent`、`scope`（`editable` / `modules`）与 `orchestrator.use: hyperagents`，基础任务与数据设置参见 [examples/searchqa/recipe.yaml](../../../examples/searchqa/recipe.yaml) 与 [recipe.yaml](recipe.yaml)。
2. **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，按需覆盖 `orchestrator.config` 与 `orchestrator.operators`（默认绑定 `hyperagents_meta_reflect` + `direct_llm_patch` + `resource_guard`；如需代码级自指 Worker，在 `worker` 配置 `source: candidate_snapshot` 并绑定 `native_agent`）。

准备好 Python 环境、数据与模型环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`，可在项目根目录 `.env` 或环境中配置）后，执行自检并启动运行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
corsi doctor --config my-hyperagents-recipe.yaml --components
corsi run --config my-hyperagents-recipe.yaml --output local_runs/searchqa/hyperagents --audit-final
```

若运行中断，可通过原输出目录续跑（自动复用已提交的 generation 与调用记录，不重复扣费）：

```sh
corsi run --resume --output local_runs/searchqa/hyperagents --audit-final
```

结束后查看结构化报告：

```sh
corsi report --output local_runs/searchqa/hyperagents --format json
```

运行成功时，报告中的 `selected_version` 非空，其对应的 Validation 评估 `complete: true`；启用 `--audit-final` 时，还应确认最终 Test 评估完整。尝试记录中的 `no_change`、`rejected_filter` 或 `rejected_gate` 表示该代提案未被采用，属于正常演进淘汰而非运行失败；运行结束不保证分数一定提升。

可在 [examples/searchqa/recipe.yaml](../../../examples/searchqa/recipe.yaml) 基础上覆盖 `orchestrator.use: hyperagents` 并配置 `small` 或 `standard` 划分（如 Train 32 / Validation 16 / Test 32、10 代、两级分层 Train 评估 `8 → 32`），与 `dgm` 保持相同任务、切分与模型做对照。

## 核心机制

1. **元认知自修改（Metacognitive Self-Modification）**：候选快照同时受管 **Task Agent 资产**（如 `prompts/system.md`）与 **Meta Agent 资产**（由 `meta_agent_paths` 指定，默认 `prompts/meta_agent.md`，可扩展包含持久记忆文件如 `prompts/meta_memory.md`）。每代反思时，`hyperagents_meta_reflect` 从当前选中父本快照中动态读取该父本演化出的 Meta Agent 策略与记忆（初始快照未包含时回退到官方极简指令 `Modify any part of the codebase at '{repo_path}'.`），结合整个 Archive 的仅 Train 评估摘要、祖先补丁链与 `iterations_left`，共同演进 Task Agent 与 Meta Agent 自身。
2. **动态前沿中点父本采样**：默认 `parent_selection: score_child_prop`、`parent_score_split: val`（严格对齐官方 `select_parent` 在有 `val` 切分时消费 Validation **汇总标量分**，同时 Meta Agent 反思与 Archive 摘要严守仅 Train 公开反馈、不暴露任何 Val 逐题信息或 Test 数据；亦支持配置 `parent_score_split: train` 节省每代 Val 评估开销）。动态计算当前有效 Archive 中 Top-\(k\)（默认 \(k=3\)）得分均值作为中点 \(\alpha_{\text{mid}}\)，按 \(s_i = \frac{1}{1 + e^{-\lambda(\alpha_i - \alpha_{\text{mid}})}}\)（默认 \(\lambda = 10\)）与后代惩罚相乘采样父本；`child_penalty_mode` 默认 `exp_cubic`（严格对齐官方 `utils/gl_utils.py` 的 \(\exp(-(n_i / 8)^3)\)），亦支持 `inverse`（对齐论文 Appendix A.2 的 \(\frac{1}{1 + n_i}\)）。另支持 `score_prop`、`best`、`random`、`latest`。
3. **两级分层 Train 评估与得分折算**：默认先在 `staged_eval_samples` 题上评估；超过 `staged_eval_threshold` 后触发剩余 Train 全量评估（`run_full_eval = true`）。未触发全量评估的节点仍可入库作为垫脚石，但在父本选择与排名时自动按 `staged_eval_frac` 折算得分（严格对齐官方 `get_saved_score`）。
4. **消融基线与迁移开关**：支持官方 `run_baseline: no_selfimprove`（固定使用 `root` 的初始 Meta Agent 策略，并在校验层拒绝任何修改 `meta_agent_paths` 的候选）与 `run_baseline: no_archive`（强制 `parent_selection: latest` 且 Meta Agent 上下文仅保留直接父本而非全量 Archive），以及 `reset_task_agent` / `reset_meta_agent` 首代迁移消融开关。
5. **代码级自指 Worker、沙箱父本选择与二阶集成评估**：
   - `worker.source: candidate_snapshot`（可选 `worker_entry`，如 `meta_agent.py`）：配合 `native_agent`（推荐启用 `allow_create_delete: true`），在 Optimize 阶段由内核透明装载当前父本快照源码作为容器化动态 Worker 并归因 `worker_snapshot_id`；候选执行失败自动将父本标为 `valid_parent=false` 后继续搜索。
   - `edit_select_parent: true`：通过隔离纯函数沙箱原语 `runtime.run_sandbox_hook` 执行当前有效快照演化出的 `select_next_parent.py`（断网、无模型网关、JSON→JSON、Journal 可重放），并在异常或越权返回值时安全回退到内置 `choose_parent`。
   - `optimize_option: ensemble | both`：通过二阶多快照评估原语 `runtime.evaluate_ensemble` 直接复用归档内既有的一阶预测输出，在隔离沙箱运行演化出的 `ensemble.py` 后复用 Benchmark 评分器出分，零额外 Target 调用且与一阶 Validation 报告同口径比较选优。

## 与原论文 / 官方仓库未完全对齐项

官方仓库中的容器编排、Git 补丁应用、模型客户端、绘图脚本与领域评测代码（`utils/docker_utils.py`、`agent/llm*.py`、`domains/`、`analysis/`）均由 CO-RSI 底座与 Benchmark/Target 适配器承接。

在演进算法核心部分，原论文主流程所需的动态候选 Worker 装载、沙箱纯函数父本选择与二阶多快照集成评估能力均已由 CO-RSI 底座补齐；仅以下外部领域 Benchmark 保留合法豁免：

| 未对齐的内容 | 豁免类别与原因 | 如果要对齐需要做的事情 |
| --- | --- | --- |
| **1. 原论文评测 Benchmark（Polyglot、Paper Review、Genesis、IMO Grading）** | **独立数据集接入**：原论文在 Polyglot、Paper Review、Genesis 机器人奖励设计与 IMO 证明评分上评测；CO-RSI 已内置 `searchqa`、`swebench`、`aime`、`hotpotqa` 等通用 Benchmark，尚未内置上述 4 个领域。 | **Benchmark 补齐**：若需复现原论文特定领域实验，按 `corsi-adapter` 单独接入对应 `corsi/adapters/benchmark/<domain>/` 并完成离线与真实验收。 |

## 与原实现的其他合理适配说明

除上表外，以下属于向 CO-RSI 工程契约对齐的合理适配，不属于能力缺失：

1. **终态完整 Validation 选优与评估复用**：当 `parent_score_split: val`（默认，严格对齐官方）时，每代有效候选已执行完整 Validation 评估，终态选优直接复用已有 Validation 报告不重复扣费；当选择 `parent_score_split: train` 时，演进期仅基于 Train 分层评估推进 Archive，结束后在完整 `val` 上对 `root` 与 Train 折算得分排名前 `max_val_candidates` 的有效归档候选做正式选优（`finish_selected(..., selected_evaluation=...)`）。两种模式下，Meta Agent 诊断与 Archive 摘要均严守仅 Train 公开反馈。
2. **显式随机种子与受管断点续跑**：官方使用全局 `random` 与 `archive.jsonl` 追加文件；本实现按代数派生确定性 `random.Random(seed + gen * 997)`，并通过 CO-RSI 稳定调用键与 `commit_round` 持久化实现无重复扣费的 `--resume` 恢复。
3. **双后代惩罚公式兼容**：官方源码 `utils/gl_utils.py` 使用 `exp(-(n / 8)^3)`，而论文 Appendix A.2 写为 `1 / (1 + n)`；本实现通过 `child_penalty_mode` 同时支持两者，并默认对齐官方源码 `exp_cubic`。

## 关键配置项

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `loop.max_attempts` | `10`（模板推荐） | 最大演化代数（统一通过 `loop.max_attempts` 控制） |
| `parent_selection` | `score_child_prop` | 父本采样方式：`score_child_prop` / `score_prop` / `best` / `random` / `latest` |
| `parent_score_split` | `val` | 父本采样使用的汇总标量分切分：`val`（对齐官方 `select_parent`）或 `train`（仅终态跑 Val） |
| `child_penalty_mode` | `exp_cubic` | 后代惩罚公式：`exp_cubic`（官方代码 `exp(-(n/8)^3)`）或 `inverse`（论文 `1/(1+n)`） |
| `top_k_midpoint` | `3` | 动态前沿中点选取的 Top-\(k\) 归档数 |
| `sigmoid_scale` | `10.0` | Sigmoid 分数权重陡峭系数 \(\lambda\) |
| `skip_staged_eval` | `false` | 是否跳过小样本分层评估直接跑全量 Train |
| `staged_eval_samples` | `10` | 第一阶段小样本评估题数 |
| `staged_eval_threshold` | `0.0` | 触发全量 Train 评估的分数阈值（配合 `staged_eval_strict_gt` 控制 `>` 或 `>=`） |
| `run_baseline` | `null` | 消融基线：`null`（完整 DGM-H）/ `no_selfimprove` / `no_archive` |
| `meta_agent_paths` | `["prompts/meta_agent.md"]` | 快照中归属 Meta Agent 的可演化策略/记忆文件路径列表 |
| `reset_task_agent` / `reset_meta_agent` | `false` / `false` | 首代迁移消融开关 |
| `max_val_candidates` | `5` | 最终完整 Validation 选优的候选上限 |
| `edit_select_parent` | `false` | 是否通过沙箱纯函数执行归档中最新演化出的 `select_next_parent.py` |
| `select_parent_entrypoint` | `"select_next_parent.py"` | 沙箱父本选择脚本路径 |
| `sandbox_hook_timeout` | `10.0` | 沙箱纯函数（父本选择 / 集成聚合）的单次超时秒数 |
| `optimize_option` | `"only_agent"` | 候选评估模式：`only_agent` / `ensemble` / `both` |
| `ensemble_entrypoint` | `"ensemble.py"` | 跨快照集成聚合脚本路径 |
| `ensemble_max_members` | `5` | 每次二阶集成评估聚合的归档历史成员上限 |
