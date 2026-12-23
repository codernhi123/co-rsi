# Dynamic Cheatsheet（离线累积版）

## 算法简介与演进对象

参考 [Dynamic Cheatsheet: Test-Time Learning with Adaptive Memory](https://arxiv.org/abs/2504.07952) 和[官方实现](https://github.com/suzgunmirac/dynamic-cheatsheet) `5cfe3c37e8e52b1d858d0f3df46e7f17c50991b9` 的 `dynamic_cheatsheet/language_model.py`（`DynamicCheatsheet_Cumulative`）、`dynamic_cheatsheet/utils/extractor.py` 与 `run_benchmark.py`。不更新模型权重，不需要 embedding。

- **Scope**：只编辑 UTF-8 文件 `prompts/cheatsheet.md`。
- **Target**：从当前快照读取速查表并用于生成；公开执行输出应含 `answer` 或 `trace`。冒烟用确定性 Target。LiteAgent 可通过固定 `agent.yaml` 的 `prompts.system: prompts/cheatsheet.md` 读取该文件；这种配置会用该文件作为系统提示，不会自动拼接原系统提示，且未在本轮验收。
- **Worker**：逐题消费公开 Train 题面、模型输出和当前表，不使用标准答案或分数。受管资源检查通过后更新快照；无输出、格式无效或内容不变时保留旧表。下一道 Train 题读取上一次保留的版本。

根版本先跑一次 Val。按冻结的 Train 顺序串行处理至多 `min(Train 题数, max_attempts)` 题，再对最终快照跑 Val；Val 不参与更新或选择中间版本。Test 只审计最终冻结快照。每道 Train 最多一次 Target 执行和一次 Curator 调用（不计平台重试）；Val 最多两遍，Test 可选一遍。使用同一数据切分和固定评测条件比较 baseline、DC 与 ACE；本轮不跑效果对照。

## 使用

将 [Recipe 片段](recipe.yaml) 的 `orchestrator` 合入完整 Recipe。确保 Target 包含该文件、Scope 只允许编辑该文件、Worker 有 `model` 能力、Train/Val 非空且 `repetitions: 1`。`optimize.config` 可设置速查表及公开证据的字符上限（默认 `12000` 和 `24000`）。

在 WSL2 原生 Linux 文件系统的 LF 工作副本中，用项目锁定环境运行。以下路径须尚不存在：

```bash
uv run --no-sync python -m tests.fixtures.dynamic_cheatsheet_searchqa_smoke /tmp/dc-fixture
uv run --no-sync corsi doctor --recipe /tmp/dc-fixture/recipe.yaml --components
uv run --no-sync corsi run --recipe /tmp/dc-fixture/recipe.yaml --output /tmp/dc-run --offline --format json
uv run --no-sync corsi run --resume --output /tmp/dc-run --offline --audit-final --format json
uv run --no-sync corsi report --output /tmp/dc-run --format json
```

## 与原论文/官方仓库未完全对齐项

| 未对齐内容 | 原版 | CO-RSI 现状 | 原因 | 效果影响 | 若要对齐 |
| --- | --- | --- | --- | --- | --- |
| **刻意不对齐（隔离契约）**：更新所在划分 | 测试流上逐题推理和更新 | 只在 Train 累积，冻结后评 Val/Test，禁止写回 | S-05 隔离 | 不衡量部署时在线适应 | 原协议需要独立研究协议，不使用 CO-RSI Test 演进 |
| **刻意不对齐（隔离契约）**：反馈及输出 | Curator 可见完整模型输出；使用上游模板及解析器 | 只取公开任务和执行投影；独立模板、字符限额及完整标签校验，无效输出不重试 | 保持受管反馈边界和可预期的资源上限 | 策略提炼可能不同 | 在隔离契约内比较模板、解析容错和公开上下文 |
| **Benchmark 补齐**：实验设定 | AIME 等任务，另有检索和混合变体 | 只验累积版的小型合成 SearchQA | 小规模接入验收 | 不推断论文成绩或真实任务收益 | 在等预算和固定快照下分别开展真实任务对照 |

## 合理适配说明

这是独立 Recipe，不复用 ACE 的定期策展或同题重试，也不提供 Experiment v3 策略、RSI Lab 变体或跨运行分支验证。没有修改旧配方和归档格式。
