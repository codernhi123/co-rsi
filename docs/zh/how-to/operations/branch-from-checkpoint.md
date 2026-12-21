# 从检查点分叉与覆盖配置

本指南说明如何从已有运行的正式历史中创建独立新运行，并按需覆盖允许的 Recipe 参数；原运行目录字节保持不变。

## 适用场景与非目标

- 适用：从历史候选节点或已提交轮末检查点分叉实验、调整 `candidate_count` 等允许参数做对照探索。
- 不适用：轮内中断恢复仍使用原目录 `corsi run --resume --output ./run-a`，详见[查看、恢复和比较已有运行](manage-runs.md)。

## 前置条件

- 源运行目录包含已提交的正式归档（`archive.jsonl`），轮末检查点需带有 `checkpoint_committed` 事件。
- 分支输出目录必须不存在，且不能位于源运行目录之内。

## 操作步骤

### 1. 列出可选候选与轮末检查点

```sh
corsi checkpoint list --source ./run-a
```

输出区分两类起点：

- **轮末检查点（`checkpoint_id`，如 `round:3`）**：携带该轮已提交算法状态与依赖快照，新运行从**下一轮（第 4 轮）**继续。
- **候选节点（`node_id` + `snapshot_id`）**：从单个候选快照重新开启新运行，从**第 1 轮**开始。

始终同时传入列表中的 `source_run_id`，防止源运行继续推进时选错目标。

### 2. 预览分支计划

```sh
corsi checkpoint preview \
  --source ./run-a \
  --source-run-id RUN_ID \
  --checkpoint-id round:3
```

改从单个候选节点分叉时，将 `--checkpoint-id round:3` 替换为 `--node-id NODE_ID --snapshot-id SNAPSHOT_ID`。预览不创建目录，返回起始轮次、继承评测、待重评快照、将被重建的 Worker 会话与逻辑字节估算。

### 3. 创建分支并继续运行

```sh
corsi checkpoint create \
  --source ./run-a \
  --source-run-id RUN_ID \
  --checkpoint-id round:3 \
  --output ./run-b

corsi run --resume --output ./run-b
```

如需覆盖允许的 Recipe 参数（如将 `orchestrator.config.candidate_count` 改为 `8`），向 `preview` 和 `create` 传入同一个 `--override overrides.yaml`。新运行的 `max_attempts` 仍按完整运行的绝对轮序计算。

## 算法兼容与重评边界

- **跨方法互读**：只有 `default` 与 `multi_candidate` 的轮末清单可以互读；其余方法只读取同名清单（按算法 ID + 状态版本校验，不依赖 Python 类路径）。
- **清单版本**：当前写入 `schema_version` 2（算法状态单独保存在 `checkpoints/round-N.state.json`），兼容读取 schema 1。
- **条件变化**：ACE 要求模式一致；OPRO 要求 Scope 一致；SkillOpt 要求编排器配置一致；ACE、AHE、OPRO、RRSI、SkillOpt、DGM、HyperAgents、Meta-Harness、Evo-Harness、Arbor 与 `tree_exploration` 在评测条件变化时拒绝轮末分支。
- **会话与权重**：分支重建 Worker 会话目录并更换 `scope_id`；模型权重留在 `BlobStore`，经 `model/checkpoint_ref.json` 复用。

## 验证成功

```sh
corsi report --output ./run-b --format json
```

满足以下条件表示成功：

- `create` 与 `report` 退出码均为 `0`，源目录 `./run-a` 文件未发生改动。
- 报告记录分支来源、起始轮次与所选检查点/节点身份。

## 常见问题排查

| 现象 | 原因 | 处理方式 |
| --- | --- | --- |
| 报错 `IncompatibleCheckpoint` | 算法 ID、状态版本或评测条件与源清单不兼容 | 改选单个候选节点（`--node-id`）从第 1 轮开启新运行 |
| 拒绝创建目标目录 | `--output` 已存在或嵌套在 `--source` 之内 | 指定一个全新的独立输出目录路径 |
| 提示 `source_run_id` 不匹配 | 源目录已切换或与列表查询结果不一致 | 重新执行 `checkpoint list` 并传入最新 `source_run_id` |

## 相关参考

- [实验装配、检查点与热修复 Python API](../../reference/api/experiment-checkpoint-hotfix.md)
- [命令行参考](../../reference/cli.md)
