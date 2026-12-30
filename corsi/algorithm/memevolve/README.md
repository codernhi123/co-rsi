# MemEvolve

## 算法简介与演进对象

- **来源与参考版本**：参考论文 [MemEvolve: Meta-Evolution of Agent Memory Systems](https://arxiv.org/abs/2512.18746) 及官方仓库 [bingreeky/MemEvolve](https://github.com/bingreeky/MemEvolve)（commit `6035d5659d7a092dbfa6a87b1a32a3cee652ba54`）。核心参考文件包括 `Flash-Searcher-main/MemEvolve/core/auto_evolver.py`、`Flash-Searcher-main/MemEvolve/core/memory_evolver.py`、`Flash-Searcher-main/MemEvolve/phases/phase_{analyzer,generator,validator}.py`、`Flash-Searcher-main/MemEvolve/prompts/{analysis,generation}_prompt.yaml` 与 `Flash-Searcher-main/EvolveLab/{base_memory,memory_types}.py`。
- **算法原理与核心流程**：MemEvolve 采用「外层记忆架构元演进 + 两阶段多目标锦标赛」闭环。每轮先在 Train 批次 $B_r$（大小 $x$）上评估当前父本收集公开反馈，随后依次执行：
  1. **Phase 1 Analyze（`memevolve_analyzer`）**：逆向阅读当前记忆实现与记忆库，对比失败/成功公开 Train 轨迹，输出覆盖 `PROVIDE` / `TAKE-IN` / `MANAGEMENT` 的 3 段式架构诊断报告（默认按候选 slot 独立视角分析，也可通过 `per_candidate_analysis: false` 共享单次分析）；
  2. **Phase 2 Generate（`memevolve_generator`）**：结合诊断报告、当前代码模板、`creativity_index` 梯度与已探索系统名集合，生成新的记忆架构与批后蒸馏记忆库；
  3. **Phase 3 Static Validate + Repair（`validator.py` + `resource_guard` + 可选 `smoke_eval_size`）**：对生成的 Python Memory Rail 做 AST 语法、`AgentRail` 继承、`Rail()` 无参构造及安全导入校验，失败时触发至多 `max_fix_attempts` 次有界修复；
  4. **Phase 4 Two-Stage Multi-Objective Tournament**：父本与所有合法候选先在 $B_r$ 初赛，按 `selection_mode`（默认 `pareto`：对正确率↑、Target token↓、平均耗时↓做非支配排序并用 `0.60 / 0.25 / 0.15` 打破平局；可选 `accuracy_token` 复现上游默认排序）晋级 Top-$t$ 决赛；决赛在「$y$ 道重抽样旧题 + $x$ 道新 Train 题」上决出唯一胜者（可选 `validate_on_val: true` 在全量 Validation 上追踪并回选最优快照）。
- **演进对象（RSI 重点）**：
  - **LiteAgent `provider_code` 模式（正式内置默认）**：演进 Target Harness 内部的记忆系统代码与配置，对应 `Scope` 可编辑类别 `code` + `config`，具体文件为 `rails/memory.py`（继承 `AgentRail` 的 Python 记忆提供者，覆盖 `init()` `BEGIN` 阶段与 `before_model_call()` `IN` 阶段检索）、`middleware/memory_store.json`（批后蒸馏的结构化记忆库）与 `agent.yaml`（启用 `rails: [memory]`）。核心系统提示词（`prompts/system.md`）保持只读，不修改底层推理循环。
  - **旧版 `declarative` 兼容模式（Direct Recipe）**：当 `evolution_mode: auto` 检测到 `Scope` 仅开放 `memory/entries.json` 与 `memory/retrieval.json` 时，自动回落为声明式记忆条目与检索策略演进，保持向后兼容。
- **成本与调用量估算**：
  - 每轮 Worker 调用上界：
    - `provider_code` 模式：`candidates * (per_candidate_analysis ? 1 : 1/candidates) + candidates * (1 + max_fix_attempts)`；
    - `declarative` 模式：`candidates * (per_candidate_analysis ? 1 : 1/candidates) + 2 * candidates`。
  - 每轮 Target Train 题次上界：`x + candidates * smoke_eval_size + (candidates + 1) * x + finalists * (x + y)`（另计根 Validation 一次全量、开启 `validate_on_val` 时每轮晋级胜者一次全量 Validation，以及可选 Test 一次全量审计）。
  - SearchQA 抽样默认配置（`batch_size=4, candidates=3, finalists=2, resample=2, rounds=3, smoke_eval_size=0`）：每轮至多 15 次 Worker 调用、32 道 Train 题次（含 3 轮最多 96 道 Train 题次 + 最多 4 次 Val 16 题 + 1 次 Test 32 题）。

## 使用

### 接入方式与对照配置

- **Experiment 正式配置**：使用 [LiteAgent SearchQA MemEvolve](../../../examples/searchqa/variants/liteagent-searchqa-memevolve.yaml)（与同目录 LiteAgent SearchQA Baseline 共享 32/16/32 切分与 `seed=42`）。
- **Direct Recipe 组合**：合入 [`recipe.yaml`](recipe.yaml) 的 `orchestrator` 与 `loop` 配置。

### 三类前置约束

1. **数据切分约束**：Train 至少包含 `2 * batch_size` 道题（每轮消耗 `2 * batch_size` 道互斥 Train 题），Validation 至少 1 道题，Test 与 Train/Val 互斥；要求 `evaluation.repetitions == 1`。
2. **Worker 能力要求**：需要具备受管 `model` 能力的 Worker（`memevolve_analyzer` 与 `memevolve_generator` 均严守 `train_only_context = True`）。
3. **Target 与 Scope 边界**：接入具体数据集或新 Benchmark 时，注意 MemEvolve 仅优化记忆系统相关 `code` 与 `config` 组件（`scope_limit: {editable: [code, config], readonly: any}`）：
   - 在 LiteAgent 上必须开放 `rails/memory.py`、`middleware/memory_store.json` 与 `agent.yaml` 为可编辑，并开启 `target.runtime.trusted_model_gateway: true`；建议将 `prompts/system.md` 设为只读供分析参考；
   - 在旧版 `declarative` Recipe 上需精确声明 `memory/entries.json` 与 `memory/retrieval.json` 为可编辑。
   - `loop.max_attempts` 至少等于 `candidates`（建议设为 `rounds * candidates`）。

### 常用命令与终态判定

```bash
# 1. LiteAgent SearchQA 静态契约自检
uv run --no-sync corsi doctor \
  --config examples/searchqa/variants/liteagent-searchqa-memevolve.yaml \
  --components

# 2. 启动正式实验与 Test 审计（需配置模型环境变量与 Docker）
uv run --no-sync corsi run \
  --config examples/searchqa/variants/liteagent-searchqa-memevolve.yaml \
  --output local_runs/searchqa-memevolve \
  --audit-final

# 3. 断点续跑与报告查看
uv run --no-sync corsi run --resume --output local_runs/searchqa-memevolve --audit-final
uv run --no-sync corsi report --output local_runs/searchqa-memevolve --format json

# 4. 离线合成 HotpotQA 冒烟（无需真实模型或 Docker）
uv run --no-sync python -m tests.fixtures.memevolve_hotpotqa_smoke /tmp/memevolve-fixture
uv run --no-sync corsi run --recipe /tmp/memevolve-fixture/recipe.yaml --output /tmp/memevolve-run --offline --format json
```

正常终态为 `reason == "stream_finished"`（或达到 `attempt_limit`）。每轮仅晋级唯一决赛胜者（`status == "promoted"`），若无候选优于父本则保留父本。跨运行分支请从候选检查点创建；轮次检查点仅用于同运行 `--resume`。

## 与原论文/官方仓库未完全对齐项

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| **底座能力补齐**：批内跨任务在线记忆生命周期 | EvolveLab 在同一评估批次内逐题调用 `take_in_memory()` 实时写入持久化目录，后续题立即读取同批前序题写入的新记忆 | 评估批次内按不可变冻结快照逐题隔离执行，记忆库在批后由受管算子蒸馏/整合写入新快照（支持 `clear_storage_per_round`） | CO-RSI 评估引擎要求不可变快照与并发可复现；缺少跨任务受管可变记忆状态契约 | 架构代码已完整演进，但无法在单次评估批内衡量实时在线经验累积增益 | **底座能力补齐**：设计并落地受管在线记忆生命周期与前缀缓存/恢复协议，详见 `GAP-009` |
| **底座能力补齐**：离线本地 SentenceTransformer 嵌入与动态工具记忆包装 | 上游 Provider 可直接加载本地 `all-MiniLM-L6-v2` 向量模型并通过 `ToolWrapper` 注册可调用 API 工具记忆 | LiteAgent 离线受管容器默认不内置本地向量权重；生成合约引导使用纯 Python 检索（BM25/TF-IDF/图/层次）或通过 `agent_ctx.model_call` 走受管网关做 LLM 路由 | 离线容器安全边界禁用外部网络下载与任意 `importlib` 动态加载 | 缺少稠密向量检索的语义召回能力，但纯文本与 LLM 路由完全可用 | **底座能力补齐**：在受管容器镜像中预置只读本地嵌入服务或统一受管嵌入能力（参考 `GAP-001`） |
| **刻意不对齐（隔离契约）**：数据反馈边界 | 上游直接从原始日志目录读取全部任务轨迹与元数据 | 仅向 `Diagnose` / `Optimize` 传递公开 Train 投影，严禁 Val/Test 轨迹进入优化，Test 仅作冻结终审 | 遵守 S-05 三分评估隔离契约 | 无法利用被屏蔽的隐蔽评测字段 | **刻意不对齐（隔离契约）**：保持隔离，在公开 Train 通道内公平比较 |
| **Benchmark 补齐**：GAIA / WebWalkerQA / xBench 原版数据集 | 论文评测 GAIA、WebWalkerQA、xBench、SWE-bench | 仓库内置 SearchQA LiteAgent 正式对照配置与 HotpotQA 离线冒烟夹具 | 独立 Benchmark 接入归属 `corsi-adapter` 管理 | 无法直接与论文原表数字横向对比 | **Benchmark 补齐**：按 `corsi-adapter` 独立接入对应数据集与评分协议 |

## 合理适配说明

- **默认排序策略**：为保持与既有 CO-RSI 离线锦标赛契约一致，默认 `selection_mode: pareto`（三目标 Pareto 前沿 + `0.60 / 0.25 / 0.15` 加权打破平局），同时提供 `selection_mode: accuracy_token` 一键切换为上游 `AutoEvolver` 默认的准确率/Token 排序。
- **LiteAgent Rail 载体映射**：上游 EvolveLab `BaseMemoryProvider` 的 `BEGIN` / `IN` 检索周期洁净室映射为 LiteAgent 原生 `rails/memory.py`（`AgentRail.init` 与 `before_model_call`）+ `middleware/memory_store.json` + `agent.yaml`，并通过 `validator.py` 施加 AST 静态安全校验（禁用 `subprocess`/`socket`/`os`/`eval` 等越权操作）。
- **向后兼容**：保留旧版 `memory/entries.json` + `memory/retrieval.json` 声明式模式与 `MemoryProposal` 类别名，旧 Recipe 无需迁移即可继续运行。
