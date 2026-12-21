# 配置搜索策略（RRSI 与并行演化树）

本指南说明如何在 Co-RSI 中按实验目标选择并配置 `default`、`rrsi`（质量-成本权衡）与 `tree_exploration`（多父本六步并行演化树）三类搜索编排器。

## 适用场景与选型

| 策略 | 适用场景 | 拓扑特征 |
| --- | --- | --- |
| `default` | 首次基线与单链迭代 | 每轮单父本、单候选顺序推进 |
| `rrsi` | 可重复测量质量且每个候选有同单位正数成本（如 Target Token） | 每轮固定父本、串行评估多候选，噪声带内权衡降本 |
| `tree_exploration` | 多父本并行探索与互补方向分工 | 批量选父本 → 联合诊断 → 并行实现 → 统一正式测评提交 |

- **前置条件**：已完成 [源码安装](../setup/install.md#从源码安装)，准备好可运行的 Target、Benchmark、Worker、模型凭据与满足 `Scope` 约束的初始快照。
- **不适用**：首次体验基础演进请先完成 [第一次评测并演进一个 Agent](../../tutorial/01-first-evolution.md)；其他 17 个内置算法参数见[内置编排器与算法目录](../../reference/orchestrator-catalog.md)。

## 操作步骤

### 1. 配置 RRSI 质量-成本权衡策略

先用现有 SearchQA 配方预检并启动（在 `.env` 配置 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 与 `MODEL_NAME`）：

```sh
uv run corsi agent plan --config examples/searchqa_harness/variants/liteagent-rrsi.yaml
uv run corsi run --config examples/searchqa_harness/variants/liteagent-rrsi.yaml --output ./runs/searchqa-rrsi --audit-final
```

每轮固定一个父版本，按 Train 诊断 → 同父本提出多候选 → 核验与 Validation 质量/成本评测 → 选出最高归一化分合格候选（同分取序号最早者）的顺序推进。当分数变化落在噪声带内时，成本下降可使略低分候选成为下一轮父版本，因此 `selected_version` 的 Validation 分数可能略低于历史最高分 `best_version`。

质量下限为历史最高分 `S_star` 减去噪声带 `delta`（默认重复基座评估自动标定，也可显式配置固定值）。裁决规则如下：

```text
ΔS = S_candidate - S_incumbent
ΔC = (C_candidate - C_incumbent) / C_incumbent
质量下限：S_candidate >= S_star - delta

ΔS > delta：ΔC <= beta0 + beta1 * ΔS
其余候选：w_s * ΔS - w_c * ΔC + w_n * novelty > 0
```

复制现有配方后再修改 `orchestrator.config` 参数，并通过 `corsi agent plan` 预检：

| 设置项 | 默认值 / 条件 | 改变后的行为 |
| --- | --- | --- |
| `candidates_per_round`、`loop.max_attempts` | 默认 2；示例尝试上限 4（正整数倍） | 控制每轮候选数和计划轮数 |
| `min_edits`、`max_edits` | 默认 1、4（正整数，下限 <= 上限） | 限定单候选编辑预算的衰减范围 |
| `noise_band`、`noise_note` | 默认 `null`、空；显式非负值必填说明 | 替代自动基座波动标定 |
| `calibration_repeats`、`calibration_z` | 默认 3、2（自动标定至少 2 份） | 控制基座评估份数与标准差倍率 |
| `score_min`、`score_max` | 默认 0、1（有限且上界更大） | 按主指标方向归一化，越界拒绝测量 |
| `cost_metric` | 默认 `tokens`（须有单位且方向 `minimize`） | 选择用于比较的 Target 成本 |
| `beta0`、`beta1` | 默认 0.10、40 | 超过噪声带时允许成本增长的基数与斜率 |
| `w_s`、`w_c`、`w_n` | 默认 100、15、0 | 噪声带内对质量、降本与新颖性的权重 |
| `components`、`structural_components` | 默认 `prompt: [prompts/**]`；结构组件为空 | 与 Scope 求交约束可编辑单元及新颖性奖励 |
| `stall_window`、`prune_window` | 默认 3、4 轮 | 停滞判定窗口与无正收益组件剪枝建议窗口 |
| `exploration_slots` | 默认 1（0 到每轮候选数之间） | 停滞且有未探索组件时预留的探索名额 |
| `feedback_scope` | 必填 `val_aggregates` | 仅向 Worker 暴露 Validation 汇总、组件收益与编辑记录 |

### 2. 配置 `tree_exploration` 六步并行演化树

`tree_exploration` 按 **Select → Rollout → Diagnose → Optimize → Filter → Gate** 组织多父本并行探索：

1. **Select**：`batch_function_selector` 批量选父本（也可改用 `agent_tree_selector`），父本充足时禁止重复；不足时先覆盖全部再以不同分支槽位探索。
2. **Rollout**：收集各父本的公开 Train 反馈。任一父本无法提供反馈时本轮不降级。
3. **Diagnose**：`artifact_joint_agent_diagnoser` 一次性读取 `joint-context/manifest.json` 与 `joint-context/parents/<slot>/` 下经 Scope 过滤的只读父本文件，在 `.diagnosis/REPORT.md` 交付严格 `joint-diagnosis-v1` JSON。校验失败允许一次完整返修，第二次仍失败才结束本轮。
4. **Optimize**：默认四个独立 Agent 并行实现，经受信验证服务约束交付。
5. **Filter**：检查文件、结构和任务约束。
6. **Gate**：所有分支交付与初筛结束后统一正式测评并逐个裁决，由 `evolution-round:<round>:commit` 原子提交新版本池与选中版本。

```json
{
  "format": "joint-diagnosis-v1",
  "comparison": "比较全部父本的现有机制、瓶颈、分数趋势与探索历史，说明互补分工",
  "directions": [
    {
      "branch_slot": 0,
      "parent_snapshot_id": "父本真实快照 ID",
      "direction": "具体优化机制与实施方向",
      "rationale": "为什么此父本适合此方向，以及与其他分支的互补关系",
      "verification_plan": "编译、完整公开正确性及针对性验证计划"
    }
  ]
}
```

编排配置示例：

```yaml
orchestrator:
  use: tree_exploration
  config:
    parents_per_round: 4
    optimization_workers: 4
    evaluation_workers: 1
  operators:
    select:
      use: batch_function_selector
      config:
        count: 4
        function:
          module: library.common.operators.select.quality_exploration
          name: select_parents
        parameters:
          quality_weight: 0.4
          gain_weight: 0.2
          exploration_weight: 0.25
          stagnation_weight: 0.15
          recent_window: 5
          min_relative_gain: 0.0
    # rollout、diagnose、optimize、filter、gate 绑定任务所需通用算子。
loop:
  max_attempts: 2
  scheduling:
    quotas:
      search:
        frontier: 4
      compute:
        slots: 4
```

自定义批量父本函数需实现 `function(versions, history, *, count, ctx, **parameters) -> ParentSelection`，只读取公开受管证据且无外部副作用。内置 `select_parents` 优先级为 `(wq*Q + wg*G + we*E - ws*S) / (wq+wg+we+ws)`（依次对应归一化质量 `Q`、近期正相对收益 `G`、探索奖励 `1/sqrt(1+n+k)` 与停滞惩罚 `s/(1+s)`）。

### 3. CANNBench 并行分卡适配

新建 CANN 并行实验时显式指定 `--optimization-flow tree_exploration`（默认 `--exploration-workers 4 --evaluation-workers 4`），并在 grading YAML 的 `eval` 下配置允许卡池（省略或设 `auto` 使用全部健康卡）：

```yaml
device_selection:
  policy: least_busy
  devices: [0, 1, 2, 3, 4, 5, 6, 7]
  query_timeout: 10
```

分配计划归档冻结，恢复不重新分卡；查询失败或无可用健康卡时直接失败，不伪造空闲度。

### 4. 中断恢复

```sh
uv run corsi run --resume --output ./runs/searchqa-rrsi --audit-final
```

两种编排均使用稳定调用键，恢复时复用已完成阶段、评估与提交记录。详见[运行身份、调度、租约与恢复](../../explanation/execution-and-recovery.md)。

## 验证成功

- **RRSI**：执行 `uv run corsi report --output ./runs/searchqa-rrsi --format json`，核对顶层 `selected_version` 与 `search.{incumbent_id, incumbent_measurement, best_version, best_score, algorithm, completed_rounds, trajectory, calibration}`。
- **并行演化树**：`PreparedRun.evolution_tree()`、`OrchestrationRuntime.evolution_tree()`、历史查询 `{"kind":"tree"}` 和 `read_report(...)["evolution_tree"]` 返回同一棵由归档重建的 `CandidateTree` 投影（`committed_only=False` 可查看进行中的分支）；`parent-priorities` 与 `parent-selection` 记录初始排名、四项分数和逐槽位分配。

## 相关参考

- [内置编排器与算法目录](../../reference/orchestrator-catalog.md)
- [评估、版本比较、复评边界与双轨计量](../../explanation/evaluation-and-comparison.md)
- [配置调度与预算](scheduling-and-budget.md)
- [开发 Co-RSI](../develop-corsi.md)
- [RRSI 论文 v3](https://arxiv.org/abs/2609.24972v3) 与 [上游实现](https://github.com/google-research/rrsi)
