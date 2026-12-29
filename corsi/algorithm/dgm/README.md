# Darwin Gödel Machine (DGM)

本目录实现论文 *Darwin Gödel Machine: Open-Ended Evolution of Self-Improving Agents*（[arXiv:2505.22954](https://arxiv.org/abs/2505.22954)，官方仓库 [jennyzzt/dgm](https://github.com/jennyzzt/dgm)）在 CO-RSI 中的受管演进版本。

## 使用

### 前置约束

1. **数据切分约束**：`train` 与 `val` 切分均须非空（搜索期分层评估仅使用 `train`，结束时在完整 `val` 上选优，`test` 严格密封）。
2. **Worker 能力要求**：默认路径（`dgm_reflection` + `direct_llm_patch`）仅需受管文本模型 Worker；开启代码级自指 Worker 时需配置 `worker.source: candidate_snapshot` 并绑定 `native_agent`；并发 `selfimprove_workers > 1` 时需确保 `loop.scheduling` 满足配额。
3. **Target 与 Scope 边界（接入数据集测试必读）**：
   - 当接入具体数据集或新 Benchmark 进行测试时，注意该算法属于**多组件 Harness 演进算法**，支持通过 `scope.modules`（必填非空，允许受控子树通配符）灵活指定可优化的 `prompt`、`skill`、`tool`、`code` 或 `config` 组件（默认 `direct_llm_patch` 仅编辑 `Scope` 中开放的文件）；
   - 一旦可编辑路径超出 `prompts/` 与 `skills/`（如编辑工具脚本、运行源码或 `agent.yaml`），按平台安全策略必须启用 `target.runtime.trusted_model_gateway: true`。

### 接入方式

1. **单文件实验配置（推荐）**：在实验 YAML 中配置 `target.kind: agent`、`scope`（`editable` / `modules`）与 `orchestrator.use: dgm`，基础 SearchQA 示例参见 [examples/searchqa/recipe.yaml](../../../examples/searchqa/recipe.yaml) 与 [recipe.yaml](recipe.yaml)。
2. **Recipe 组合**：将 [recipe.yaml](recipe.yaml) 合入完整 Recipe，按需覆盖 `orchestrator.config` 与 `orchestrator.operators`（默认绑定 `dgm_reflection` + `direct_llm_patch` + `resource_guard`，其中 `direct_llm_patch` 需提供 `objective`；如需开启自指 Worker，在 `worker` 中配置 `source: candidate_snapshot` 并绑定 `native_agent`）。

准备好 Python 环境、数据与模型环境变量（`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`MODEL_NAME`、`WORKER_MODEL_NAME`，可在项目根目录 `.env` 或环境中配置）后，执行自检并启动运行（默认零镜像 ACP 运行；如需容器隔离可构建可选 `corsi-liteagent:latest`）：

```sh
corsi doctor --config my-dgm-recipe.yaml --components
corsi run --config my-dgm-recipe.yaml --output local_runs/searchqa/dgm --audit-final
```

若运行中断，可通过原输出目录续跑（自动复用已提交的 generation 与调用记录，不重复扣费）：

```sh
corsi run --resume --output local_runs/searchqa/dgm --audit-final
```

结束后查看结构化报告：

```sh
corsi report --output local_runs/searchqa/dgm --format json
```

运行成功时，报告中的 `selected_version` 非空，其对应的 Validation 评估 `complete: true`；启用 `--audit-final` 时，还应确认最终 Test 评估完整。尝试记录中的 `no_change`、`rejected_filter` 或 `rejected_gate` 表示该分支提案未被采用，属于正常演进淘汰而非运行失败；运行结束不保证分数一定提升。

可在 [examples/searchqa/recipe.yaml](../../../examples/searchqa/recipe.yaml) 基础上配置 `orchestrator.use: dgm` 与 `standard` 划分（Train 32 / Validation 16 / Test 32、5 代、每代 2 分支并发、分层 Train 评估 `8 → 16 → 32`），在统一预算和切分下与其他演进方法对照。

## 核心机制

1. **开放式 Archive 演化**：从初始快照出发维护候选树，记录每个节点的得分与后代数（`children_count`），默认 `update_archive: keep_all` 保留垫脚石（可选 `keep_better` 按 `initial_score - eval_noise` 过滤）。
2. **分数 × 后代数加权父本选择**：默认 `choose_method: score_child_prop`，按 \(p_i \propto \frac{1}{1 + e^{-10(\alpha_i - 0.5)}} \cdot \frac{1}{1 + n_i}\) 采样每代 `selfimprove_size` 个父本；另支持 `score_prop`、`best`（按分数降序）、`random` 与消融基线 `no_darwin`。
3. **保真提示词 + 祖先补丁链诊断**：`prompt_templates.py` 保真移植原版常规失败诊断、`solve_empty_patches`、`solve_stochasticity`、`solve_contextlength` 以及可选改后对比诊断（`post_improve_diagnose`）模板；`dgm_reflection` 将父本当前可见工作区文件与从 `root` 到该父本的祖先统一 diff 一并送入诊断，并严守 Val/Test 反馈隔离。
4. **同代多分支并发与三级分层评估**：按 `selfimprove_workers` 通过 `runtime.submit_compute` / `runtime.submit_edit` / `runtime.submit_evaluation` 与 `wait_any` 并行推进同代分支，按 `small` → `medium` → `full` 分层评估 Train，搜索结束后在完整 Validation 上比较 `root` 与 Train 排名前 `max_val_candidates` 的归档候选并提交正式选版。
5. **配合底座动态自指 Worker 与单分支容错**：当在 `worker`（或 Recipe 的 `worker.client.config`）配置 `source: candidate_snapshot`（与可选 `worker_entry`）并搭配 `native_agent`（推荐启用 `allow_create_delete: true`）时，内核自动将当前父本快照打包装载为容器化只读 Worker（`/opt/candidate-worker.tar.gz`，与可写 `/workspace` 隔离）并按 `worker_snapshot_id` 独立归因计量；若分支因自身语法或运行错误崩溃，仅将该父本标记 `valid_parent=false` 后跳过，不中断其余分支与后续代数搜索。

## 与原论文 / 官方仓库未完全对齐项

官方仓库中预跑日志缓存（`initial/`、`initial_polyglot/`）、评测与容器基础设施（`swe_bench/`、`polyglot/`、`utils/docker_utils.py`、`llm*.py`）及初始被演化 Agent 种子（`coding_agent.py`、`tools/`）均由 CO-RSI 底座、Benchmark 适配器与 Target/Harness 承接。

在演进算法核心部分，以下仅保留 3 类合法豁免项，其余均已严格对齐：

| 未对齐的内容 | 豁免类别与原因 | 如果要对齐需要做的事情 |
| --- | --- | --- |
| **1. 私有测试补丁与答案补丁可见性（SWE-bench `test_patch` / `answer_patch`）** | **破坏公平对比与隔离契约**：官方 `diagnose_prompt` 与 `diagnose_improvement_system_message` 拼入了私有 `test_patch` / `answer_patch`，违反 CO-RSI 的 Train/Val/Test 反馈隔离契约，刻意剔除。 | **刻意不对齐（隔离契约）**：保持不注入私有测试/答案补丁；若需更细粒度失败反馈，应通过 Benchmark 的 `TaskScore.public_feedback` 发布合规的公开执行摘要。 |
| **2. 提示词中的 DGM 硬编码架构摘要与 Polyglot 变体**（`coding_agent_summary`、`*_polyglot`） | **泛化适配 / 独立数据集**：原版 `coding_agent_summary` 写死了 DGM 自身的 `coding_agent.py` / `AgenticSystem.forward()` / `tools/` 结构，不适用于 CO-RSI 下的通用 Target（如 LiteAgent / JiuwenSwarm / Codex）；原版元目标带 `{md_log}` 仅属 Polyglot 变体，当前主线对齐原版 SWE 模式。 | **按需扩展（可选配置 / Benchmark 补齐）**：如需针对特定源码 Target 注入架构说明，可在 `DGMDiagnose` 增加可选 `agent_summary` 配置项；若后续接入 Polyglot Benchmark，再同步开启 Polyglot 提示词变体。 |
| **3. Polyglot Benchmark** | **独立数据集接入**：官方论文在 SWE-bench 与 Polyglot 上评测；CO-RSI 已内置 `swebench`，但尚未接入 `polyglot`。 | **Benchmark 补齐**：若需复现 Polyglot 实验，按 `corsi-adapter` 接入 `corsi/adapters/benchmark/polyglot/` 并完成离线与真实验收。 |

## 与原实现的其他合理适配说明

除上表外，以下属于向 CO-RSI 工程契约对齐或修正原仓库缺陷的合理变化，不属于能力缺失：

1. **修正 `choose_method: best` 排序方向**：官方 `DGM_outer.py` 中 `sorted(candidates, key=lambda x: candidates[x]['accuracy_score'])` 漏写了 `reverse=True`（实际选了最低分）；本实现按方法语义修正为**降序选取最高分**。
2. **Train 分层搜索 + 完整 Validation 正式选版**：官方直接在单一基准子集上迭代并按该分数排名；为满足 CO-RSI 公平对比与防过拟合契约，本实现将 `small` → `medium` → `full` 分层评估限定在 `train` 切分，搜索结束后在完整 `val` 上对 `root` 与 Train 排名前 `max_val_candidates` 的归档候选做正式选优（`finish_selected(..., selected_evaluation=...)`）。
3. **显式随机种子与受管恢复**：官方直接使用全局 `random` 与追加式 `dgm_metadata.jsonl`；本实现按代数派生确定性 `random.Random(seed + gen * 997)`，并通过 CO-RSI 的稳定调用键与 `commit_round` 持久化实现无重复扣费的 `--resume` 恢复。
4. **基础设施承接**：原仓库的 Docker 管理、Git 补丁应用、模型客户端、日志与报告已统一由 CO-RSI 底座（`corsi/substrate/`）和 Benchmark/Target 适配器承接，算法包保持与具体 Harness 和 Benchmark 解耦。

## 关键配置项

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `loop.max_attempts` | `10`（模板推荐） | 最大演化代数（统一通过 `loop.max_attempts` 控制） |
| `selfimprove_size` | `2` | 每代采样的父本/分支数 |
| `selfimprove_workers` | `2` | 同代多分支并发 Worker 数（需 `loop.scheduling` 满足配额） |
| `choose_method` | `score_child_prop` | 父本采样方式：`score_child_prop` / `score_prop` / `best` / `random` / `no_darwin` |
| `update_archive` | `keep_all` | 归档准入：`keep_all` / `keep_better` |
| `eval_noise` | `0.1` | `keep_better` 容忍噪声幅度 |
| `small_eval_size` / `medium_eval_size` | `10` / `50` | 分层 Train 评估规模 |
| `test_more_threshold` / `full_eval_min_threshold` | `0.4` / `0.4` | 触发扩评的分数阈值 |
| `post_improve_diagnose` | `false` | 是否在候选编译有效后执行父子对比诊断（产出 `impact` / `improvements` / `regressions` / `score`） |
| `max_val_candidates` | `5` | 最终完整 Validation 选优的候选上限 |
