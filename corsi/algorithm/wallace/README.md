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
2. **无状态消化算子与 Archive 证据存储（`operators/diagnose/wallace_digester.py`、`digester/`）**
   - `wallace_digester`（`DiagnoseOperator`，`train_only_context = True`）保持完全无状态，不再维护跨进程 `proposer.db` SQLite WAL sidecar 文件。每批消化在临时 `:memory:` `TaskDatabase` 中完成，将成功生成的精确引用 digest 与摘要写入受管 Archive 产物 `wallace-digests`（不写入失败 fallback 污染缓存）。
   - 编排器按上游 Wallace 混合消化策略（`draw_digests` 优先级 0 优先于落位候选 `digest_candidate` 优先级 1）通过 `wallace_digest_batch` 内联传参统一调度批次，全局受 `digester_concurrency` 约束。
   - 直接消费 `operator_feedback(runtime.evaluation_report(eval_id))` 中的 Train `item["calls"]`（含 `LiteAgent` 完整对话 `messages`、`runtime_event` 工具调用与退出码、`model_patch` 等），经确定性清洗（`cleaner.py`）、可选通用 `LogRules`（默认 `[]`）和带失败报告保护的 `assemble.py` 生成精确引用 digest 与摘要。
3. **原生代理 Proposer（`operators/optimize/wallace_proposer.py`、`proposer/`）**
   - 从受管 Archive 汇总 `wallace-digests` 产物，在当前调用内构建临时 `:memory:` `TaskDatabase` 并切换为严格只读模式（`set_read_only()`），基于 openjiuwen `ReActAgent` 与 Co-RSI 受管计量 `ctx.llm` / `ctx.models`（`BoundOpenJiuwenModel`）驱动多轮编辑。
   - 内置 6 个 Rail：`FinalTurnRail`、`ResearchCapRail`、`CompactionRail`、`BudgetAbortRail`、`WallaceAnomalyRail`、`AgentLogRail`。
   - 5 个受检编辑工具（`write_draft`、`edit_draft`、`commit_draft`、`remove_harness_item`、`read_harness_item`，4 个写工具均标 `parallel_safe=False`）+ 布局感知 `lookup_api` + `task_tool`。
   - `ResearchSubagent`（`task_researcher`）通过只读内存 SQLite `query_research_database` 和 Co-RSI `ctx.state`（`StateView.view()`）检索历史证据与父本/祖先 Harness。
   - 编辑前 `NoteWriter.hypothesis` 与编辑后 `NoteWriter.explanation` 经 `wallace-notes`、`wallace-edits`、`wallace-record` 阶段产物持久化；与上游一致保持 `FINAL_CHECKS = False`（禁用修补轮并拒绝 `max_repair_rounds` / `repair_max_iterations`）。
4. **静态安全校验筛选（`operators/filter/wallace_package_guard.py`、`checks.py`）**
   - 在正式评测前检查 LiteAgent 包布局、`SKILL.md` frontmatter、AST 安全禁令（含全部非内置 `.py` 与可执行文件头检测）、Rail 运行时契约及 LiteAgent 工具与 Rail Schema。

### 目标布局（LiteAgent）

本实现面向 CO-RSI 内置 `LiteAgent` 目标包格式：

| 配置文件 | Prompt Surface | Skill Surface | Tool Surface | Rail Surface |
| --- | --- | --- | --- | --- |
| `agent.yaml` | `prompts/sections/*.md` + `prompts/sections.json` -> 按 `(priority, name)` 编译至 `prompts/system.md`（基础 `system` 优先级 `10`，新段默认 `30`） | 仅 `skills/<name>/SKILL.md`（`[A-Za-z0-9_-]+`，无辅助文件与 pinned 技能） | `tools/<mod>.py`（静态字面量 `TOOLS` + `async def <name>(args, invocation)`） | `rails/<mod>.py`（无参 `class Rail(AgentRail)`） |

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

参见默认配方 [recipe.yaml](recipe.yaml) 与 SearchQA 对比实验 [liteagent-searchqa-wallace.yaml](../../../examples/searchqa/variants/liteagent-searchqa-wallace.yaml)。

### 前置约束

1. **数据切分约束**：
   - `train` 切分必须非空；`val` 切分可选（非空时自动执行收尾 top-$K$ 留出选版）。
   - 主指标必须为 `direction: maximize` 的二值评分（`0` 或 `1`）。
   - `evaluation.repetitions` 必须固定为 `1`（由 Wallace RSI 自行按任务调度多 episode）。
2. **Worker 能力要求**：
   - `wallace_digester` 与 `wallace_agent_proposer` 均依赖受管 `ctx.llm`（推荐使用支持多轮工具调用、推理字段与 `max_tokens: null` 不截断输出的 `AgentCoreClient`）。为对齐上游 Wallace 的高推理、无输出上限策略（D11），请在 Wallace 的 Worker 模型配置中显式设置 `max_tokens: null` 与 `reasoning: {effort: high}`（Co-RSI 保留全局客户端默认值以免影响无需推理的其它算法）。可选在 `worker.models` 中声明具名模型 `research`（供 `ResearchSubagent`）和 `digester`（供 `wallace_digester`），未声明时默认复用主 Worker 模型 `ctx.llm`；`ResearchSubagent` 通过 `OperatorContext.state`（`StateView`）按需读取历史节点 Harness。
3. **Target 与 Scope 边界**：
   - `Scope` 需允许编辑 `prompts/**`、`skills/**`、`tools/**`、`rails/**` 及 `agent.yaml`；内置只读/禁止访问文件（`runtime/**`、`sub_agents/**`、`tools/{files,shell,web}.py`、`rails/{skills,subagents,jev_gate}.py`）保留在 `no_access`。
   - 并发调度：`loop.scheduling.quotas.search.frontier` 与 `compute.slots` 需 $\ge \max(\text{proposal\_concurrency}, \text{window\_size})$。

### 常用命令

```bash
# 静态配置自检
uv run --no-sync corsi doctor --experiment examples/searchqa/variants/liteagent-searchqa-wallace.yaml --components

# 启动 / 断点续跑 / 查看报告
uv run --no-sync corsi run --recipe <your-wallace-recipe.yaml> --output local_runs/wallace_run
uv run --no-sync corsi run --resume --output local_runs/wallace_run
uv run --no-sync corsi report --output local_runs/wallace_run
```

## 与上游未完全对齐项

| 未对齐内容 | 上游 Wallace 行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 独立 DeepAgent Target 适配器 | 使用 `create_deep_agent` 直接加载 DeepAgent 插件包运行任务 | 仅支持 CO-RSI 内置 `LiteAgent`（`LocalTarget`）布局 | `develop` 分支未注册独立 DeepAgent Target 适配器 | 使用 LiteAgent 布局（`SKILL.md` 单文件技能、模块化 `prompt_section` 编译至 `prompts/system.md`） | 若后续接入 DeepAgent Target，按 `corsi-adapter` 规范新增对应适配器与布局支持 |
| Web 工具（`free_search` / `fetch_webpage`） | 主 Proposer 默认附带网页搜索与抓包工具 | 已按 CO-RSI 隔离策略省略 | CO-RSI 受管 Worker 运行环境不允许自由外网检索 | Proposer 仅依据 Archive `wallace-digests` 内存数据库、轨迹 digest 与 `lookup_api` 改进 Harness | 刻意省略（隔离策略） |
| 私有参考答案与 Test 反馈隔离 | 部分本地脚本可在同进程直接访问参考答案与评估目录 | 严守 CO-RSI `S-05` Train/Val/Test 隔离；Benchmark 评分日志与私有参考答案由 CO-RSI Benchmark 适配器管理 | 遵守 `S-05` 三分评估隔离与 Benchmark 归属边界 | 避免任何数据泄露，保障可复现与公平对比 | 刻意不对齐（隔离契约） |
| 异步候选消化时序（`priority=1`） | 落位前同步等待当前候选 focus 题 digest 写入 SQLite | 落位后将候选 focus 题 digest 排入 `priority=1` 异步批次队列（由 `digester_concurrency` 调度） | CO-RSI 无跨进程共享 SQLite WAL，按批次写入 Archive 以保证隔离性与并发吞吐 | 当立即发起下一个源自其它节点的抽样时，可能先在 `search_tree`/`db_sync` 中看到该节点而暂缺其最新 digest | 刻意保留（吞吐/隔离权衡） |
| `training_weight=0` 无留出及无 Val 测量候选排序 | 无 Val 且 `β=0` 时保持 seed；`seed` 有 Val 而候选无 Val 测量时按 `Δtrain` 比较 | 无 Val 且 `β=0` 时回退按 `Δtrain` 排序；`seed` 有 Val 而候选 `n_held==0` 时降权为 `0.0` 并排在有 Val 测量候选之后 | 避免 Train-only 配方静默退化回 seed，并防止全 inconclusive 候选靠训练集得分压过已测 seed | 仅在 `training_weight=0` 或候选全 Val 失测的极端场景生效 | 刻意保留（安全与可用性） |

## 合理适配说明

- **LiteAgent Prompt 分段编译与干净 Diff**：CO-RSI `validate_agent()` 规定 `agent.yaml` 的 `prompts` 仅允许 `system` 键，且 LiteAgent 仅读取 `prompts/system.md`。本实现将 Wallace 模块化 `prompt_section` 存于 `prompts/sections/<name>.md` 与 `prompts/sections.json`（初始 `system` 优先级 `10`，新段默认 `30`），每次提交自动按 `(priority, name)` 编译生成 `prompts/system.md`，并在 `unified_snapshot_diff` 中排除生成文件避免谱系与解释 Diff 重复。
- **LiteAgent 失败计分兼容**：当 `LocalTarget` 启用 `failure_policy: score`（满足 `scored_task_execution_failure` 或 `status == "error"` 且 `require_all_attempted: true`）时，将已正式结算的 `score_source == "failure"` 评测项计为有效失败 verdict（`False`），取消、未启动或未结算错误保持为 `inconclusive`（忽略）。
- **无改动终态映射**：当 `WallaceAgentProposer` 未产生候选快照（`snapshot_id is None`）时，向 CO-RSI 内核提交 `failed`（`reason="no_candidate_change"`，避免在尚未运行 Val 评测的 Train 阶段触发 `finish_attempt("no_change")` 的父本 Val 报告校验）。
- **可恢复调度与计量**：基于 `runtime.work_stream` 与 `WallaceCheckpoint` 持久化搜索决策流，所有模型调用经 `ctx.llm` / `ctx.models` 走 CO-RSI 统一计量，支持中断 `--resume` 与幂等恢复。
