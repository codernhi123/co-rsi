# 冻结迁移候选与跨条件评测

本指南说明如何使用 `corsi prepare` / `corsi evaluate` 的 `--from-run` 与 `--resources` 将源运行中已演进的冻结资源迁移到新任务或新环境中评测，以及如何对已有运行内的历史快照执行按需补评与基线对比。

## 适用场景与前置条件

- **适用**：检验已演进的提示词、技能或指定资源类别在新数据集、新模型或新运行时上的泛化表现，而不继续修改候选；或对已有运行的历史快照补充 `val` / `test` 评估。
- **不适用**：希望从历史检查点继续**演进**并修改配置时，使用[从检查点分叉与覆盖配置](branch-from-checkpoint.md)。
- **前置条件**：源运行目录 `<source-dir>` 已包含正式提交的选中快照；目标实验配置文件将演进设为纯评测模式（`loop.max_attempts: 0` 与 `orchestrator.use: evaluation`）。

## 操作步骤

### 1. 准备目标纯评测配置

在目标配置 `eval-transfer.yaml` 中指定新的 `evaluation.benchmark`（或目标运行环境），并确保不执行任何优化轮次：

```yaml
loop:
  max_attempts: 0
orchestrator:
  use: evaluation
```

`--from-run` 必须与 `--config` 同时使用，且不能与 `--resume` 或 `--snapshot` 组合。

### 2. 仅准备冻结迁移输入（可选预检）

先用 `corsi prepare` 提取指定资源类别并冻结目标目录，不发起模型或评分调用：

```sh
corsi prepare \
  --config eval-transfer.yaml \
  --output ./runs/transfer-eval \
  --from-run ./runs/source-evolution \
  --resources prompts,skills
```

`--resources` 支持逗号分隔或重复传入（例如 `--resources prompts --resources skills`）。单独传 `--resources` 而不传 `--from-run` 会报错拒绝；省略 `--resources` 时按默认迁移逻辑提取源运行演化资源。

### 3. 执行冻结迁移评测

使用独立输出目录运行评测（若已运行 `prepare`，直接替换或另建新目录执行 `evaluate`）：

```sh
corsi evaluate \
  --config eval-transfer.yaml \
  --output ./runs/transfer-eval \
  --from-run ./runs/source-evolution \
  --resources prompts,skills
```

### 4. 对已有运行内的历史快照按需补评

如需评测某个已经记录在 `<run-dir>` 内的历史快照，省略 `--config` 与 `--resume`，显式传入 `--snapshot`、`--split` 与唯一 `--evaluation-id`：

```sh
corsi evaluate \
  --output ./runs/source-evolution \
  --snapshot <SNAPSHOT_ID> \
  --split val \
  --evaluation-id check-val-1
```

`baseline`、`test-audit`、`sealed-audit` 以及以 `attempt-` 开头的 ID 为系统保留名称；复用同一 `--evaluation-id` 会继续或复用原记录，独立复测请更换新 ID。`--split test` 仅允许对已结束演进且符合终态资格的快照执行。手动补评沿用原运行预算与截止时间。

## 验证成功

1. 运行 `corsi report --output ./runs/transfer-eval --format json`，确认迁移来源、目标任务集合与完整度符合预期。
2. 如在**同一目标条件**下另跑了未迁移基线 `./runs/transfer-baseline`，执行同条件对比：

```sh
corsi report --output ./runs/transfer-eval --compare ./runs/transfer-baseline
```

框架会严格核对完成度、任务与初始快照、评分协议与运行时以及实际答题模型；任一条件不匹配都会拒绝输出改进结论。

### 历史迁移配方和数据

历史配方覆盖 SearchQA → MRQA NQ、SearchQA → MRQA TriviaQA 和 HotpotQA → MuSiQue。固定包依次为三个目标提供 75、75、30 道 Test。抽样配方从 FlashRSI 发布题池按各配方的切分参数取样。恢复既有运行时使用创建该运行的 Co-RSI 版本与冻结输入。 [历史配方与路线表](https://gitcode.com/Agent_RSI/CO-RSI/tree/9084a0fa153125acc68f0e8dcc5f3f30c872bed1/experiments/transfer) · [发布题池的版本、校验值与切分记录](https://gitcode.com/Agent_RSI/CO-RSI/blob/9084a0fa153125acc68f0e8dcc5f3f30c872bed1/src/corsi/adapters/benchmarks/context_qa/assets/sources.json) · [对比条件与预算说明](../../../../examples/searchqa_harness/README.md#对比条件与预算说明)

## 相关参考

- [命令行参考](../../reference/cli.md)
- [查看、恢复和比较已有运行](manage-runs.md)
- [从检查点分叉与覆盖配置](branch-from-checkpoint.md)
- [评估、版本比较、复评边界与双轨计量](../../explanation/evaluation-and-comparison.md)
