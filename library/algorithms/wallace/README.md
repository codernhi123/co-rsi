# Wallace RSI on Co-RSI

Native Co-RSI implementation of the **Wallace RSI** harness-evolution algorithm.

## 算法简介与演进对象

### 来源与参考版本

- **参考代码仓库**：[openJiuwen-ai/agent-core](https://github.com/openJiuwen-ai/agent-core)
- **参考版本**：分支 `feat/agent-proposer`（commit `943fcdf4dff49067aa3caa1c2a778ba2b96d9408`）
- **核心参考文件**（位于 `openjiuwen/rsi/harness_rsi/wallace_harness/` 下）：
  - `tree_engine.py` 与 `ingredient/{tree,wrs,episodes,placement,held_out,busy,config,evidence}.py`（树结构、加权随机采样、指数衰减 focus-task 采样、自适应 2 的幂次分诊、攀升/Blank-root 放置与留出选版）
  - `agent_proposer.py`、`proposer_core/{react,edit_tools,surfaces,apply_changes,static_checks,lineage,search_tree,notes,hypothesis,explanation,repair,final_turn,research_cap,compaction,agent_log,api_reference,prompt}.py` 与 `proposer_core/system_prompts/{agent_prompt,hypothesis_prompt,explanation_prompt}.py`（ReAct 编辑代理、5 个 Rail、5 个编辑工具、静态校验与假设/解释记录）
  - `subagent_core/{research,task_tool,config,system_prompt}.py`（只读研究子代理 `task_researcher` 与 `task_tool`）
  - `digester_core/{cleaner,raw_evidence,assemble,digesters,database,system_prompt}.py` 与 `benchmarks/swebench.py`（确定性日志清洗、`DigesterSwarm` 与 5 表 `STRICT` SQLite WAL 数据库）

### 核心原理与演进流程

Wallace RSI 在固定底座 Agent 之上，以树搜索与受管编辑代理联合演进可插拔 Harness 包（`prompt_section`、`skill`、`tool`、`rail`）：

1. **搜索策略与自适应分诊（`orchestrator.py`、`tree.py`、`measurement.py`、`sampling.py`、`selection.py`）**
   - 对 live 节点执行加权随机采样（WRS）与指数衰减 focus-task 采样。
   - 自适应 2 的幂次分诊（`1 -> 2 -> 4 -> ...`），当早期 episode 通过率与父本差异在 `triage_tolerance` 内时复用父本计数，节省非 focus 任务的重复评测。
   - 沿 `placed_under` 祖先链向上攀升放置（climb-up placement）及 Blank-root 门禁（`blank_root_net_passes`、可选 `blank_root_loss_budget`），输出 live 分支根或 dead 教训节点。
   - 跨父本归一化内容哈希去重，以及攀升后的真实祖先差异重算（`lineage.py`）。
   - 收尾阶段在 Co-RSI `val` 切分上执行 top-$K$ 留出选版（`selection.py`）。
2. **原生代理 Proposer（`operators/optimize/wallace_proposer.py`、`proposer/`）**
   - 基于 openjiuwen `ReActAgent` 与 Co-RSI 受管计量 `ctx.model`（`BoundOpenJiuwenModel`）驱动多轮编辑。
   - 内置 5 个 Rail：`FinalTurnRail`、`ResearchCapRail`、`CompactionRail`、`WallaceAnomalyRail`、`AgentLogRail`。
   - 5 个受检编辑工具（`write_draft`、`edit_draft`、`commit_draft`、`remove_harness_item`、`read_harness_item`）+ `lookup_api` + `task_tool`。
   - `ResearchSubagent`（`task_researcher`）通过只读 SQLite `query_research_database`（`proposer.db`）和 Co-RSI `HistoryService`（`snapshot_view`）检索历史证据与父本/祖先 Harness。
   - 编辑前 `NoteWriter.hypothesis` 与编辑后 `NoteWriter.explanation` 经 `wallace-notes`、`wallace-edits`、`wallace-record` 阶段产物持久化。
3. **消化器与研究数据库（`digester/`）**
   - 确定性轨迹与测试日志清洗（`cleaner.py`）、SWE-bench/测试输出 `LogRules`、Co-RSI 轨迹适配（`trace_adapter.py`）。
   - 带行号切段装配（`assemble.py`）、`DigesterSwarm`（每题 1 条失败 + 最多 2 条通过 digest）与 5 表 `STRICT` SQLite WAL 数据库（`proposer.db`）。
4. **静态安全校验筛选（`operators/filter/wallace_package_guard.py`、`checks.py`）**
   - 在正式评测前检查包布局、`SKILL.md` frontmatter、AST 安全禁令、Rail 运行时契约及 DeepAgent / LiteAgent 工具与 Rail Schema。

### 演进对象与 Scope 映射

| 布局 | 配置文件 | Prompt Surface | Skill Surface | Tool Surface | Rail Surface |
| --- | --- | --- | --- | --- | --- |
| **DeepAgent** | `manifest.json` | `prompt_sections/*.md` | `skills/<name>/SKILL.md`（及辅助文件） | `tools/<Class>.py` | `rails/<Class>.py` |
| **LiteAgent** | `agent.yaml` | `prompts/sections/*.md` + `prompts/sections.json` -> 按 `(priority, name)` 编译至 `prompts/system.md` | `skills/<name>/SKILL.md`（及辅助文件） | `tools/<mod>.py`（`TOOLS` + `async def <name>(args, invocation)`） | `rails/<mod>.py`（`class Rail(AgentRail)`） |

### 成本与调用量估算

设训练集题数为 $N_{\text{train}}$、每题评测次数为 $E = \text{task\_episodes}$、最大尝试数为 $A = \text{max\_attempts}$、留出验证题数为 $N_{\text{val}}$、选版候选数为 $K = \text{top\_k}$、留出重复数为 $E_{\text{val}} = \text{held\_out\_episodes}$：

- **Target 推理评测次数**：
  - 种子基线：$N_{\text{train}} \times E$；
  - 每个通过 Filter 的候选（受自适应分诊节省）：约 $N_{\text{focus}} \times E + (N_{\text{train}} - N_{\text{focus}}) \times 1 \sim E$，最坏 $A \times N_{\text{train}} \times E$；
  - 收尾留出选版：$\min(K, N_{\text{live}}) \times N_{\text{val}} \times E_{\text{val}}$；
  - 另计最终 Test 审计（由外层 Experiment 单独执行）。
- **Worker 模型调用次数**：
  - 每次尝试包含 `DigesterSwarm`（仅对未缓存的新节点/新题目执行）、`NoteWriter.hypothesis`（1 次）、`ReActAgent` 主循环（$\le \text{max\_iterations}$ 轮）+ `ResearchSubagent`（$\le \text{max\_research\_calls} \times \text{research\_max\_iterations}$）+ 可选静态修复轮 + `NoteWriter.explanation`（1 次）。

## 使用

### 接入方式

- **内置方法 / Experiment 配置**：在 Experiment YAML 中设置 `orchestrator.use: wallace`（自动绑定内置编排器 `wallace`、`wallace_agent_proposer` 与 `wallace_package_guard`），参见 LiteAgent SearchQA 对照实验配置 [liteagent-searchqa-wallace.yaml](../../../examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-wallace.yaml)。
- **直接 Recipe 组合**：以默认配方片段 [recipe.yaml](recipe.yaml) 为基线，合并 `target`、`scope`、`worker` 与 `evaluation`（完整 Recipe 不含 `scope_limit`）。

### 前置约束

1. **数据切分约束**：
   - `train` 切分必须非空；`val` 切分可选（非空时自动执行收尾 top-$K$ 留出选版）。
   - 主指标必须为 `direction: maximize` 的二值评分（`0` 或 `1`）。
   - `evaluation.repetitions` 必须固定为 `1`（由 Wallace RSI 自行按任务调度多 episode）。
2. **Worker 能力要求**：
   - `wallace_agent_proposer` 依赖受管 `ctx.model`（推荐使用支持多轮工具调用、推理字段与流式输出的 `AgentCoreClient`）及 `history_enabled: true`。
3. **Target 与 Scope 边界**：
   - `Scope` 需允许编辑对应布局的 `prompts/**`、`skills/**`、`tools/**`、`rails/**` 及 `agent.yaml`（LiteAgent）或 `manifest.json`（DeepAgent）；内置只读/禁止访问文件（如 LiteAgent 的 `runtime/**`、`tools/{files,shell,web}.py`、`rails/{skills,subagents,jev_gate}.py`）保留在 `no_access`。
   - 并发调度：`loop.scheduling.quotas.search.frontier` 与 `compute.slots` 需 $\ge \min(\text{proposal\_concurrency}, \text{window\_size})$。

### 成功与淘汰判定

- **静态预筛（Filter）**：候选取自 `WallaceAgentProposer` 的原子提交；空改动以 `status="failed"`、`reason="no_candidate_change"` 结束；重复内容哈希或未通过 `WallacePackageGuard` 安全/Schema 校验的候选以 `rejected_filter` 淘汰。
- **树放置与淘汰（Train）**：候选按 `placed_under` 向上攀升，若无相对祖先的新增通过且未满足 Blank-root 门禁（`blank_root_net_passes` 与可选 `blank_root_loss_budget`），记为 `dead`（不参与后续采样，仅保留研究教训）；通过放置或 Blank-root 门禁的候选记为 `live` 分支根。
- **最终选版（Val）**：搜索结束后（且未因预算/超时提前中止）对 `seed` 与 top-$K$ 个 `live` 节点执行 `val` 留出评测，按加权配对增益选出最优版本（无留出实测数据的候选不可仅凭训练增益胜出）。

### 常用命令

```bash
# 静态配置自检（对照 Experiment 配置）
uv run --no-sync corsi doctor --experiment examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-wallace.yaml --components

# 启动 / 断点续跑 / 查看报告
uv run --no-sync corsi run --config examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-wallace.yaml --output local_runs/wallace_run
uv run --no-sync corsi run --resume --output local_runs/wallace_run
uv run --no-sync corsi report --output local_runs/wallace_run
```

## 与上游未完全对齐项

| 未对齐内容 | 上游 Wallace RSI 行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 通用文本 Benchmark 的 Train 完整轨迹导出 | 所有任务在评估后直接保存完整对话与工具轨迹，供 `DigesterSwarm` 生成逐步 digest | 仅消费 Benchmark 经受管 `public_feedback.execution_artifacts` 公开的脱敏轨迹；当前仓库内置 Benchmark 尚未发布该字段，因此均退化为结果级摘要 | CO-RSI `S-05` / `S-24` 要求 `public_feedback` 显式脱敏且不私自跨 `ScoringContext` 读取归档日志，避免影响共享 Benchmark 默认行为 | 在不发布轨迹的 Benchmark 上，`DigesterSwarm` 与 `ResearchSubagent` 仅看到结果级摘要而非逐步轨迹 | **底座能力补齐**：见 [N-20261212-algorithm-substrate-gaps.md](../../../.agents/agent-docs/notes/N-20261212-algorithm-substrate-gaps.md) `GAP-002`，在受管 Target / `ScoringContext` 侧提供可选的 Train 脱敏轨迹导出 |
| 独立 DeepAgent Target 适配器 | 使用 `create_deep_agent` 直接加载 DeepAgent 插件包运行任务 | 当前分支支持 DeepAgent 布局的完整解析/校验/编辑/离线 E2E，实机 Target 复用 CO-RSI 内置 `LiteAgent`（`LocalTarget`） | `develop` 分支尚未内置独立 DeepAgent Target 适配器 | 实机运行默认使用 LiteAgent 布局（模块化 `prompt_section` 编译至 `prompts/system.md`） | **底座能力补齐**：按 `corsi-adapter` 规范在 `adapters/targets/` 或 `src/corsi/agents/` 接入独立 DeepAgent Target |
| 私有参考答案与 Test 反馈隔离 | 部分本地脚本可在同进程直接访问参考答案与评估目录 | 严守 CO-RSI Train/Val/Test 隔离，仅通过 `HistoryService` 访问受管 Train 反馈与快照视图 | 遵守 `S-05` 三分评估隔离与公平对比契约 | 避免任何数据泄露，保障可复现与公平对比 | **刻意不对齐（隔离契约）**：不向 Optimize 暴露私有答案、Validation 逐题诊断或 Test 数据 |

## 合理适配说明

- **LiteAgent Prompt 分段编译**：CO-RSI `validate_agent()` 规定 `agent.yaml` 的 `prompts` 仅允许 `system` 键，且 LiteAgent 仅读取 `prompts/system.md`。本实现将 Wallace RSI 模块化 `prompt_section` 存于 `prompts/sections/<name>.md` 与 `prompts/sections.json`，每次提交自动按 `(priority, name)` 编译生成 `prompts/system.md`，既保持多段优先级语义，又完全满足 `validate_agent()` 与 `validate_scoped_resources()`。
- **LiteAgent 失败计分兼容**：当 `LocalTarget` 启用 `failure_policy: score` 时，将 `score_source == "failure"` 的完整评测项计为有效失败 verdict（`False`），与 Wallace RSI 的 `inconclusive` 基础设施异常区分开来。
- **无改动终态映射**：当 `WallaceAgentProposer` 未产生候选快照（`snapshot_id is None`）时，向 CO-RSI 内核提交 `status="failed"`、`reason="no_candidate_change"`、`stage="optimize"`，而非依赖父本 `Validation` 报告的 `no_change` 终态（Wallace RSI 在树搜索阶段仅做 Train 评测，将 `val` 评测延后至收尾留出选版）。
- **可恢复调度与计量**：基于 `runtime.search` 持久化搜索决策流，所有模型调用经 `ctx.model` 走 CO-RSI 统一计量，支持中断 `--resume` 与幂等恢复。
