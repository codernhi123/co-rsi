---
name: corsi-experiment
description: 在 CO-RSI 中准备、运行或恢复 baseline/evolution/transfer 实验；用于用户要求启动实验、选择配置、核对预算或解释报告的场景，提供入口判断、参数核对、终态与失败解释；只读请求直接读取报告。
---

# CO-RSI 实验运行

实现见 `corsi/application/experiment_run.py`，CLI 参数以 `python -m corsi --help` 为准；适配器开发转交 [corsi-adapter](../corsi-adapter/SKILL.md)。

## 入口与授权门禁

- **入口核对**：用 `BENCHMARKS`（`corsi/adapters/benchmark/registry.py`）与 `HARNESSES`（`corsi/harness/registry.py`）确认是否走 Experiment YAML；未注册实现需用户同意后再走 Recipe。
- **停止与硬预算门禁**：缺少模型/预算授权、清理未确认、或声明值与实际生效值不一致时停止真实调用（`--deep` 与 `--probe-model` 仅在明确授权下运行）。缺必要模型价格时 `doctor` 给出 `warn` 并设 `cost_limit_ignored=true`，若要求硬性费用上限必须停止并补齐价格或改用外部硬限额；框架自身 `cost_limit`/`token_limit` 为软预算（在途并发调用可能超额，`null` 表无限额、`0` 表立即触限）。`loop.stage_overrides` 仅支持正数 `timeout`。同一逻辑调用的重试与恢复共享原截止时间。

```sh
python -m corsi doctor --experiment CONFIG --components --format json   # Recipe 用 --recipe
python -m corsi prepare --config CONFIG --output DIR                    # 离线加 --offline --dataset-cache ...
python -m corsi run --output DIR --resume                               # max_attempts=0 仍评估 Validation baseline
python -m corsi evaluate --output DIR --snapshot SNAPSHOT_ID --split train --evaluation-id EVAL_ID
python -m corsi report --output DIR                                     # 只读查看，禁止误加 --refresh
```

## 评估、恢复与报告边界

- **评估区分**：`run` 在 `max_attempts=0` 时仍会执行 Validation baseline，普通进 Gate 的 attempt 会重评 `attempt-N:parent-val`；单题冒烟用显式 `evaluate --snapshot ... --split ... --evaluation-id ...`（避开 `baseline`、`test-audit`、`attempt-` 前缀）；冻结评估/迁移用 `evaluate --config CONFIG --output DIR`。
- **恢复与新建**：仅在原配置与实现不变时对原目录 `--resume`（不重跑准备，不重置累计用量和总时限）；行为配置、数据或价格变化须新建输出目录。`ExecutionUncertain` 或归属未明时保留现场与锁文件，禁止删锁或按历史 PID 强杀。
- **只读报告与完整性**：只读查询直接读已有报告或 `report --output DIR`，禁止运行 `doctor`、`prepare` 或 `report --refresh`。模型答错属有效分；`failure_scored` 计入全部计划项分母不可剔除，须同时报告 `valid`、`failure_scored`、未判分项与覆盖率；区分「模型达输出上限 / 输出捕获截断 / 执行超时」，未知用量/费用单独标未知禁止补零，`requires_usage=True` 下缺完整用量属设施失败。
- **输出上限推荐起点**：用户指定时在模型/API、上下文与 adapter cap 约束内取最小值；未指定且不确定时优先用已核实可用的模型最大输出长度保证稳定运行，运行后再结合截断与推理 Token 调整。

交付时汇报入口选择、配置与实际生效差异、完成数/终态、用量与费用完整性及证据路径。
