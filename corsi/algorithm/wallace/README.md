# Wallace RSI on Co-RSI

Native Co-RSI implementation of the **Wallace RSI** harness-evolution algorithm.

## 算法简介与演进对象

### 核心原理与演进流程

Wallace RSI 在固定底座 Agent 之上，以树搜索与受管编辑代理联合演进可插拔 Harness 包（`prompt_section`、`skill`、`tool`、`rail`）：

1. **搜索策略、自适应分诊与检查点（`orchestrator.py`、`checkpoint.py`、`tree.py`、`measurement.py`、`sampling.py`、`selection.py`）**
   - 对 live 节点执行加权随机采样（WRS）与指数衰减 focus-task 采样。
   - 按 `task_episodes` 从上而下折半至 `first_checkpoint * task_episodes` 的自适应分诊阶梯，`gain_gap` 与 `pass_threshold` 由 `strictness` 与 `task_episodes` 派生；当早期 episode 通过率与父本差异在 `triage_tolerance * sqrt((1/n + 1/n_B) / 2)` 内时复用父本计数，节省非 focus 任务的重复评测。
   - 沿 `placed_under` 祖先链向上攀升放置（climb-up placement）及 Blank-root 门禁（`blank_root_net_passes`、可选 `blank_root_loss_budget`），输出 live 分支根或 dead 教训节点；每个落位节点立即提交 `commit_candidate_decision` 并通过 `WallaceCheckpoint` 归档检查点。
   - 跨父本归一化内容哈希去重，以及攀升后的真实祖先差异重算（`lineage.py`）。
   - 收尾阶段（含 `BudgetExhausted` 优雅收尾）在 Co-RSI `val` 切分上执行 top-$K$（`held_out_top_k`）留出选版（`selection.py`）。
2. **独立消化算子与研究数据库（`operators/diagnose/wallace_digester.py`、`digester/`）**
   - `wallace_digester`（`DiagnoseOperator`，`train_only_context = True`）是 `proposer.db`（5 表 `STRICT` SQLite WAL 数据库）的**唯一写入者**，使用单调 upsert 更新 `Nodes` / `Changes` / `Counts`，不覆盖或抹除并发数据，也不将失败 fallback 写入数据库污染缓存。
   - 编排器按上游 Wallace 混合消化策略（`draw_digests` 优先级 0 优先于落位候选 `digest_candidate` 优先级 1）统一调度批次，全局受 `digester_concurrency` 约束。
   - 直接消费 `operator_feedback(runtime.evaluation_report(eval_id))` 中的 Train `item["calls"]`（含 `LiteAgent` 完整对话 `messages`、`runtime_event` 工具调用与退出码、`model_patch` 等），经确定性清洗（`cleaner.py`）、`LogRules`（默认一般规则 `[]`，按需启用 `swebench`）和带失败报告保护的 `assemble.py` 生成精确引用 digest 与摘要。
3. **原生代理 Proposer（`operators/optimize/wallace_proposer.py`、`proposer/`）**
   - 以严格只读模式（`?mode=ro`）打开 `proposer.db`，基于 openjiuwen `ReActAgent` 与 Co-RSI 受管计量 `ctx.model`（`BoundOpenJiuwenModel`）驱动多轮编辑。
   - 内置 5 个 Rail：`FinalTurnRail`、`ResearchCapRail`、`CompactionRail`、`WallaceAnomalyRail`、`AgentLogRail`。
   - 5 个受检编辑工具（`write_draft`、`edit_draft`、`commit_draft`、`remove_harness_item`、`read_harness_item`，4 个写工具均标 `parallel_safe=False`）+ 布局感知 `lookup_api` + `task_tool`。
   - `ResearchSubagent`（`task_researcher`）通过只读 SQLite `query_research_database`（`proposer.db`）和 Co-RSI `HistoryService`（`snapshot_view`）检索历史证据与父本/祖先 Harness。
   - 编辑前 `NoteWriter.hypothesis` 与编辑后 `NoteWriter.explanation` 经 `wallace-notes`、`wallace-edits`、`wallace-record` 阶段产物持久化；与上游一致保持 `FINAL_CHECKS = False`（禁用修补轮并拒绝 `max_repair_rounds` / `repair_max_iterations`）。
4. **静态安全校验筛选（`operators/filter/wallace_package_guard.py`、`checks.py`）**
   - 在正式评测前检查包布局、`SKILL.md` frontmatter、AST 安全禁令（含全部非内置 `.py` 与可执行文件头检测）、Rail 运行时契约及 DeepAgent / LiteAgent 工具与 Rail Schema。

### 双布局设计说明（为什么同时保留 `DeepAgent` 与 `LiteAgent`）

本实现同时保留两套目标布局，并在检测到包布局后自动切换 Proposer 提示词、工具 Schema、示例文件与 `lookup_api`：

- **`liteagent` 布局（Co-RSI 当前实机默认目标）**：适配 Co-RSI 内置 `LiteAgent`（`agent.yaml`、`prompts/system.md`、`read_skill` 仅读取 `skills/<name>/SKILL.md` 且技能名需满足 `[A-Za-z0-9_-]+`、`TOOLS` + `async def <name>(args, invocation)`、`class Rail(AgentRail)` 经 `ctx.config["context"].state["_jev_skip_tool_result"]` 跳过工具调用）。
- **`deepagent` 布局（与上游 Wallace 保持完整对等）**：保留上游 Wallace 的 `DeepAgent` 插件包格式（`manifest.json`、`prompt_sections/*.md`、多文件 `skills/<name>/`、`Tool` / `AgentRail` 子类），确保后续切回 `DeepAgent` 或 Co-RSI 接入 `DeepAgent` Target 适配器时，Proposer 提示词、编辑工具、相对路径多文件技能与检查逻辑可以无缝切回上游完整行为，无需重写。

| 布局 | 配置文件 | Prompt Surface | Skill Surface | Tool Surface | Rail Surface |
| --- | --- | --- | --- | --- | --- |
| **DeepAgent** | `manifest.json` | `prompt_sections/*.md` | `skills/<name>/SKILL.md`（及辅助文件） | `tools/<Class>.py` | `rails/<Class>.py` |
| **LiteAgent** | `agent.yaml` | `prompts/sections/*.md` + `prompts/sections.json` -> 按 `(priority, name)` 编译至 `prompts/system.md`（基础 `system` 优先级 `10`，新段默认 `30`） | 仅 `skills/<name>/SKILL.md`（`[A-Za-z0-9_-]+`，无辅助文件与 pinned 技能） | `tools/<mod>.py`（静态字面量 `TOOLS` + `async def <name>(args, invocation)`） | `rails/<mod>.py`（无参 `class Rail(AgentRail)`） |

### 成本与调用量估算

设训练集题数为 $N_{\text{train}}$、每题评测次数为 $E = \text{task\_episodes}$、最大尝试数为 $A = \text{max\_attempts}$、留出验证题数为 $N_{\text{val}}$、选版候选数为 $K = \text{held\_out\_top\_k}$、留出重复数为 $E_{\text{val}} = \text{held\_out\_episodes}$：

- **Target 推理评测次数**：
  - 种子基线：$N_{\text{train}} \times E$；
  - 每个通过 Filter 的候选（受自适应分诊节省）：约 $N_{\text{focus}} \times E + (N_{\text{train}} - N_{\text{focus}}) \times 1 \sim E$，最坏 $A \times N_{\text{train}} \times E$；
  - 收尾留出选版：$\min(K, N_{\text{live}}) \times N_{\text{val}} \times E_{\text{val}}$；
  - 另计最终 Test 审计（由外层 Experiment 单独执行）。
- **Worker 模型调用次数**：
  - `wallace_digester`（按需分批消化新节点/新题目的失败与最多 2 条通过 episode）；
  - 每次 `wallace_agent_proposer` 尝试包含 `NoteWriter.hypothesis`（1 次）、`ReActAgent` 主循环（$\le \text{max\_iterations}$ 轮，默认 `60`）+ `ResearchSubagent`（$\le \text{max\_research\_calls} \times \text{research\_max\_iterations}$）+ `NoteWriter.explanation`（1 次）。

## 使用

参见默认配方 [recipe.yaml](recipe.yaml) 与 SearchQA 对比实验 [liteagent-searchqa-wallace.yaml](../../../examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-wallace.yaml)。

### 前置约束

1. **数据切分约束**：
   - `train` 切分必须非空；`val` 切分可选（非空时自动执行收尾 top-$K$ 留出选版）。
   - 主指标必须为 `direction: maximize` 的二值评分（`0` 或 `1`）。
   - `evaluation.repetitions` 必须固定为 `1`（由 Wallace RSI 自行按任务调度多 episode）。
2. **Worker 能力要求**：
   - `wallace_digester` 与 `wallace_agent_proposer` 均依赖受管 `ctx.model`（推荐使用支持多轮工具调用、推理字段与 `max_tokens: null` 不截断输出的 `AgentCoreClient`）。为对齐上游 Wallace 的高推理、无输出上限策略（D11），请在 Wallace 的 Worker 模型配置中显式设置 `max_tokens: null` 与 `reasoning: {effort: high}`（Co-RSI 保留全局客户端默认值以免影响无需推理的其它算法）。可选在 `worker.models` 中声明具名模型 `research`（供 `ResearchSubagent`）和 `digester`（供 `wallace_digester`），未声明时默认复用主 Worker 模型 `ctx.model`；`wallace_agent_proposer` 需要 `history_enabled: true`（仅用于 `snapshot_view` 读取历史节点 Harness）。
3. **Target 与 Scope 边界**：
   - `Scope` 需允许编辑对应布局的 `prompts/**`、`skills/**`、`tools/**`、`rails/**` 及 `agent.yaml`（LiteAgent）或 `manifest.json`（DeepAgent）；内置只读/禁止访问文件（如 LiteAgent 的 `runtime/**`、`sub_agents/**`、`tools/{files,shell,web}.py`、`rails/{skills,subagents,jev_gate}.py`）保留在 `no_access`。
   - 并发调度：`loop.scheduling.quotas.search.frontier` 与 `compute.slots` 需 $\ge \max(\text{proposal\_concurrency}, \text{window\_size})$。

### 常用命令

```bash
# 静态配置自检
uv run --no-sync corsi doctor --experiment examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-wallace.yaml --components

# 启动 / 断点续跑 / 查看报告
uv run --no-sync corsi run --recipe <your-wallace-recipe.yaml> --output local_runs/wallace_run
uv run --no-sync corsi run --resume --output local_runs/wallace_run
uv run --no-sync corsi report --output local_runs/wallace_run
```

## 与上游未完全对齐项

| 未对齐内容 | 上游 Wallace 行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 独立 DeepAgent Target 适配器 | 使用 `create_deep_agent` 直接加载 DeepAgent 插件包运行任务 | 当前分支完整支持 DeepAgent 与 LiteAgent 双布局解析/校验/编辑/提示词切换，实机 Target 复用 CO-RSI 内置 `LiteAgent`（`LocalTarget`） | `develop` 分支尚未内置独立 DeepAgent Target 适配器 | 实机运行默认使用 LiteAgent 布局（`SKILL.md` 单文件技能、模块化 `prompt_section` 编译至 `prompts/system.md`） | 按 `corsi-adapter` 规范接入独立 DeepAgent Target |
| Web 工具（`free_search` / `fetch_webpage`） | 主 Proposer 默认附带网页搜索与抓包工具 | 已按 CO-RSI 隔离策略省略 | CO-RSI 受管 Worker 运行环境不允许自由外网检索 | Proposer 仅依据 `proposer.db`、轨迹 digest 与 `lookup_api` 改进 Harness | 刻意省略（隔离策略） |
| 私有参考答案与 Test 反馈隔离 | 部分本地脚本可在同进程直接访问参考答案与评估目录 | 严守 CO-RSI `S-05` Train/Val/Test 隔离；Benchmark 评分日志与私有参考答案由 CO-RSI Benchmark 适配器管理 | 遵守 `S-05` 三分评估隔离与 Benchmark 归属边界 | 避免任何数据泄露，保障可复现与公平对比 | 刻意不对齐（隔离契约） |

## 合理适配说明

- **LiteAgent Prompt 分段编译与干净 Diff**：CO-RSI `validate_agent()` 规定 `agent.yaml` 的 `prompts` 仅允许 `system` 键，且 LiteAgent 仅读取 `prompts/system.md`。本实现将 Wallace 模块化 `prompt_section` 存于 `prompts/sections/<name>.md` 与 `prompts/sections.json`（初始 `system` 优先级 `10`，新段默认 `30`），每次提交自动按 `(priority, name)` 编译生成 `prompts/system.md`，并在 `unified_snapshot_diff` 中排除生成文件避免谱系与解释 Diff 重复。
- **LiteAgent 失败计分兼容**：当 `LocalTarget` 启用 `failure_policy: score` 时，将 `score_source == "failure"` 的完整评测项计为有效失败 verdict（`False`），与基础设施异常（`inconclusive`）区分开来。
- **无改动终态映射**：当 `WallaceAgentProposer` 未产生候选快照（`snapshot_id is None`）时，向 CO-RSI 内核提交 `failed`（`reason="no_candidate_change"`，避免在尚未运行 Val 评测的 Train 阶段触发 `finish_attempt("no_change")` 的父本 Val 报告校验）。
- **可恢复调度与计量**：基于 `runtime.search` 与 `WallaceCheckpoint` 持久化搜索决策流，所有模型调用经 `ctx.model` 走 CO-RSI 统一计量，支持中断 `--resume` 与幂等恢复。
