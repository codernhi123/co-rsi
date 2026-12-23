# 独立评测基线与冻结候选

在无需执行多轮候选搜索时，可使用 `corsi evaluate` 直接评测初始基线，或搭配 `--from-run` 对历史演进选出的冻结候选开展独立/迁移复评。

## 适用场景与非目标

- 适用：单次基线评分，或把已有运行选出的冻结资源放到新配置/数据划分下复评。
- 不适用：带指定组件筛选、跨题池迁移与旧历史配方对照的完整契约见[冻结迁移候选与跨条件评测](transfer-candidates.md)。

## 前置条件

- 已准备好目标配方与所需运行时环境（例如 Docker、模型凭据与目标数据集缓存）。

## 操作步骤

### 1. 评测初始版本基线（以 AIME 为例）

```sh
corsi example fetch aime --dest ./aime-demo
corsi evaluate --config aime-demo/recipe.yaml --output ./runs/aime-baseline
corsi report --output ./runs/aime-baseline
```

### 2. 复用历史演进选出的冻结候选（`--from-run`）

将已完成的某次运行（如 `./runs/searchqa-gepa`）选出的最优提示词/资源注入目标配置后运行评测：

```sh
corsi evaluate --config target-recipe.yaml --from-run ./runs/searchqa-gepa --output ./runs/searchqa-transfer
corsi report --output ./runs/searchqa-transfer
```

`evaluate --from-run` 仅从源运行选中候选的不可变快照提取演进产物并写入新运行目录，不改写源归档。

## 验证成功

```sh
corsi report --output ./runs/searchqa-transfer --compare ./runs/aime-baseline
```

确认报告退出码为 `0`、`final_complete: true`，并可在源演进与迁移复评之间对照相同评测协议下的得分与用量。

## 常见问题排查

| 现象 | 原因 | 处理方式 |
| --- | --- | --- |
| `--from-run` 提示源运行未完成选版 | 源目录未选中正式候选或未写入选中快照 | 先对源目录执行 `corsi report` 检查 `selected_version` 与归档完整度 |

## 相关参考

- [冻结迁移候选与跨条件评测](transfer-candidates.md) · [查看、恢复和比较已有运行](manage-runs.md)
- [评估、版本比较、复评边界与双轨计量](../../explanation/evaluation-and-comparison.md)
