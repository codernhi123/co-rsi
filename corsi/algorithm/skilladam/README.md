# SkillAdam · SearchQA

## 算法简介与演进对象

本 Recipe 基于 SkillAdam 的 SearchQA 同批 Gate 协议。参考源码固定为 `b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1`，对照 `skilladam/core/feedback_loop.py`、`edit_budget.py`、`momentum.py` 和 SearchQA Gate。 [论文](https://arxiv.org/abs/2609.08944) · [参考源码](https://github.com/ruc-datalab/SkillAdam/tree/b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1)

每轮先在 Train 批次上评测当前 Skill。受管 Worker 根据公开轨迹和问题记录生成 unified diff，只能修改 Scope 内已有的 `skills/**/SKILL.md`。补丁应用成功后，Target 使用候选快照在同批题上评测。EM 至少提升 0.04 或 F1 至少提升 0.025 时可准入，同时 EM 和 F1 的降幅必须分别严格小于 0.04 和 0.05。选版采用最后接受的版本。

按任务和重复序号配对 `variance_metric`（SearchQA 预设为 EM），取差值的样本方差（单题为零），以 EMA 更新下一轮 hunk 上限。成功应用但未通过准入的补丁也更新 EMA。坏补丁耗尽重试后记录失败并保留当前 Skill，EMA 不变。每轮的问题记录、当前版本和 EMA 写入同一个检查点。

训练题次上限为 `2 × batch_size × 实际轮数`，坏补丁轮只执行父本评测。另有一次根版本 Validation 和按需一次最终 Test。每轮最多 `patch_attempts` 次补丁请求加一次问题记录更新。上限按逻辑调用计，实际模型请求还受 Target 的工具轮数和后端重试约束。

## 使用

本次接入支持通过 `corsi run --recipe` 运行，Experiment v3 原生策略未纳入本次范围。

把 [配方片段](recipe.yaml) 的 `orchestrator` 合入完整 SearchQA Recipe，通过 `orchestrator.use: skilladam` 使用。准备一份 UTF-8 初始 Skill，Scope 的可编辑路径限定为 `skills/`。Target 需要从候选快照加载 Skill，Worker 需要受管模型能力。Train 至少有一个完整批次，Validation 保留根评测，启用最终审计时提供独立 Test。每题评测一次，SearchQA 提供 `correct` 与 `f1`。

`variance_metric` 指定方差使用的逐题指标。`gate` 为指标到 `min_gain`（至少达到的提升）和 `max_drop`（严格小于的允许降幅）的映射，至少一个指标达到提升阈值且所有指标满足降幅限制才准入。提升方向随 Benchmark 指标定义决定。修改预设时需要提供对应指标，根评测完成后进入 Train 前核对所需指标。

编排器依赖 `SkillProposal` 记录 `skilladam-patch` 及 `IssueTracker` 返回 JSON 记忆摘要，装配时检验对应的实现绑定。Scope 中须有且仅有一个可编辑的 `skills/**/SKILL.md`，可同时保留只读 Skill。

在 Linux 或 WSL2 的仓库根目录执行以下命令。创建新的 fixture 目录可重复运行。测试使用本地 SearchQA 数据与确定性 Target、Worker，评分走 SearchQA 适配器。

```sh
mkdir -p .cache
uv run --no-sync python -m tests.fixtures.skilladam_searchqa_smoke .cache/skilladam-smoke
uv run --no-sync corsi doctor --recipe .cache/skilladam-smoke/recipe.yaml --components
uv run --no-sync corsi run --recipe .cache/skilladam-smoke/recipe.yaml --output .cache/skilladam-smoke/run --offline
uv run --no-sync corsi run --resume --output .cache/skilladam-smoke/run --offline --audit-final
uv run --no-sync corsi report --output .cache/skilladam-smoke/run --format json
```

`--rounds 3` 生成三批各两题的用例，依次触发接受、拒绝和坏补丁重试。运行正常结束时原因是 `stream_finished` 或 `early_stop_consecutive_failures`。查看候选的 Train 证据和 `selected_search`，开启审计后再检查完整评测与有效 Test 题数。

## 与原论文 / 官方仓库未完全对齐项

| 未对齐内容 | 原论文 / 官方仓库行为 | CO-RSI 现状 | 原因 | 对算法效果的影响 | 如果要对齐需要做的事情 |
| --- | --- | --- | --- | --- | --- |
| 同批 Gate 落点 | 论文配置使用同一批样本生成反馈并比较父子 Skill | 同批比较全部放在受管 Train，独立 Validation 只评根版本，Test 独立审计 | 遵守三分隔离契约 | 同批准入机制可验证，正式 Validation 不参与调参 | **刻意不对齐（隔离契约）**。讨论协议时区分论文同批 Gate 和 CO-RSI 正式 Validation |
| 评测集和归一化 | 冻结的论文切分，冠词先于标点处理 | 用 CO-RSI SearchQA 的切分和评分，部分含连字符或 Unicode 标点的结果可能不同 | 复用既有 SearchQA Benchmark | 可能改变 EM/F1 的临界裁决 | **Benchmark 补齐**。核实数据来源后增加与原版逐例对照的 SearchQA 协议 |
| Stage0、轨迹与补丁 | Stage0 依赖采样轨迹，原回路有专用提示词和补丁回退 | 调用者提供固定初始 Skill，模型使用公开证据更新结构化问题记录，补丁需要精确匹配 | 首版聚焦 SearchQA Recipe 和受管编辑闭环 | 初始化、提示词和补丁适用率会影响结果 | 分别对齐 Stage0 和上游的提示词及补丁协议后再做效果对照 |

## 合理适配说明

按数据清单顺序取完整 Train 批次，轮数同时受 Recipe 与数据规模限制。框架保存受管评测、候选、模型调用和轮次状态。支持同一运行的断点续跑；跨运行分支请选择 candidate 检查点，轮次检查点包含原运行的候选决策，不能直接导入。记忆更新时预算耗尽会保留本轮已提交的晋级候选。
