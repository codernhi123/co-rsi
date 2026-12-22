# MemEvolve（离线适配）

## 算法简介与演进对象

参考论文 [MemEvolve: Meta-Evolution of Agent Memory Systems](https://arxiv.org/abs/2512.18746) 和[官方实现](https://github.com/bingreeky/MemEvolve) `6035d5659d7a092dbfa6a87b1a32a3cee652ba54`，重点参考 `Flash-Searcher-main/MemEvolve/core/auto_evolver.py` 与 `Flash-Searcher-main/EvolveLab/base_memory.py`。本版独立实现离线锦标赛，不执行上游生成的 Provider 源码。

- **Scope**：只允许编辑 `memory/entries.json`（最多 32 条文本）和 `memory/retrieval.json`（排序方式和检索上限）。
- **Target**：从当前快照读取这两个文件，以任务文本检索记忆，返回可评分结果、执行耗时及完整的输入/输出 token 计数。仓库内附可跑的确定性测试 Target；没有内置 LiteAgent Rail。
- **Worker**：仅消费第一批公开 Train 反馈，先提炼记忆条目，再提议新的检索策略。无效或重复快照不进入排名。

父本和候选在同一批 Train 上初赛；决赛使用从该批抽取的旧题与一批新 Train 题。两阶段均按正确率、Target token 和耗时作非支配排序，同一前沿按 `0.60 / 0.25 / 0.15` 加权排序，完全同分保持输入次序。缺失计量或有执行重试的报告不参与排名。全局只选一个晋级快照；未有候选晋级则保留当前父本。根 Validation 仅作基线，不作为候选晋级门禁；Test 只作独立审计。

调用量上界：每轮 Worker 至多 `2N` 次；Target Train 至多 `x + (N+1)x + t(x+y)` 题次（`N` 候选、`x` 批大小、`t` 决赛名额、`y` 旧题数，不计重试）。另计根 Validation 一次全量及可选 Test 一次全量。冒烟配置为 `N=2,x=2,t=2,y=1`，实际 4 次 Worker、14 个 Train 题次、1 个 Val 题次、1 个 Test 题次；夹具计数不是生产花费估算。

## 使用

`loop.max_attempts` 至少等于 `candidates`，以保证能够运行一次完整锦标赛。跨运行分支请选择 candidate 检查点；轮次检查点仅用于同一运行的断点续跑。

使用 Linux 或 WSL2 原生 Linux 文件系统上的 LF 工作副本及项目锁定环境。自定义 Recipe 可合入 [`recipe.yaml`](recipe.yaml) 的 `orchestrator`，使用具备 model 能力的 Worker 和遵守上述契约的 Target。初始条目可以是 `[]`，初始策略例如 `{"ranking":"overlap","limit":2}`。Train 至少有两个完整批次，并与 Val、Test 互斥；`repetitions` 为 1。默认 `batch_size=4,candidates=3,finalists=2,resample=2,rounds=1`；有效轮数还受 Train 题量和 `max_attempts` 限制。本版只接入 Recipe，不提供 Experiment v3 策略或 RSI Lab 对照变体。

以下是在 WSL 仓库根目录生成并运行小型合成 HotpotQA 数据的命令；不需要真实模型、联网或 Docker。使用尚不存在的输出路径。

```bash
uv run --no-sync python -m tests.fixtures.memevolve_hotpotqa_smoke /tmp/memevolve-fixture
uv run --no-sync corsi doctor --recipe /tmp/memevolve-fixture/recipe.yaml --components
uv run --no-sync corsi run --recipe /tmp/memevolve-fixture/recipe.yaml --output /tmp/memevolve-run --offline --format json
uv run --no-sync corsi run --resume --output /tmp/memevolve-run --offline --audit-final --format json
uv run --no-sync corsi report --output /tmp/memevolve-run --format json
```

搜索 JSON 应显示 `stream_finished`、`selected_search.attempt_id=attempt-0`；审计 JSON 应有一条 `graded` Test 记录与 `correct=1`。命令分两步运行，避免尝试额度用完后同进程的审计未启动。测试还在提交轮检查点前注入中断，确认恢复不会重复执行 Worker 或 Train 评估。

## 与原论文/官方仓库未完全对齐项

| 未对齐内容 | 原论文/官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| **底座能力补齐**：在线记忆生命周期 | EvolveLab 运行于任务代理，在线读写经验，外层可演进 Provider 的编码、存储、检索、管理逻辑 | 批后离线生成条目及声明式检索策略，只改两份 JSON；无 Provider 源码运行、验证修复或在线写入 | 快照/隔离与受管评估可复用，未接入跨任务可变记忆生命周期 | 架构搜索空间更小，不能衡量在线适应效果 | 按受管记忆生命周期引入隔离写入、恢复和计量；见 `GAP-009` |
| **刻意不对齐（隔离契约）**：数据和反馈 | 公开实现从当前批轨迹收集演进信息 | 仅传递 CO-RSI 公开 Train 投影；Val/Test 不进入优化，Test 不回写 | 遵守 S-05 | 无法利用被屏蔽的反馈字段 | 保持隔离，独立比较可公开的 Train 字段 |
| **Benchmark 补齐**：真实任务 | 原论文及公开仓库采用 GAIA、WebWalkerQA 等任务 | 只用 HotpotQA 官方适配器评测合成小数据 | 本轮只验接入和恢复 | 无法对照论文成绩 | 独立接入数据与预算匹配的对照实验 |

## 合理适配说明

本版固定启用官方仓库可选的 Pareto 分支，沿用其决赛单胜者结构；不开启其默认准确率/Token 排序，也不复现论文的多父本选择。Prompt、重试、候选供给及默认批量为上述受限离线协议，不宣称与上游逐项等价。只新增命名编排及其正常结束识别，不迁移原有 Recipe 或运行记录；验证范围不包含跨运行分支导入。
