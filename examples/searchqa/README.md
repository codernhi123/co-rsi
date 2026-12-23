# SearchQA 内置 Agent 自演进案例

本案例演示 **SearchQA** 问答任务上的 Agent 自演进完整闭环，默认采用 **LiteAgent + GEPA Preset** 与内置离线微样本（[smoke_data.jsonl](smoke_data.jsonl)，6 Train / 3 Validation / 3 Test），无需预先下载外部数据集即可首次开箱运行。

## 快速开始（15 行极简配置）

[recipe.yaml](recipe.yaml) 采用约 15 行极简声明，由组件与 `orchestrator.preset: gepa` 自动补全运行时、Scope 与编排算子默认值：

```sh
corsi example fetch searchqa --dest ./demo
corsi plan --config demo/recipe.yaml
corsi evaluate --config demo/recipe.yaml --output runs/searchqa-baseline
corsi run --config demo/recipe.yaml --output runs/searchqa-gepa --audit-final
corsi report --output runs/searchqa-gepa
```

在工作目录 `.env` 配置 `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`MODEL_NAME` 与 `WORKER_MODEL_NAME`（未单设时默认沿用 `MODEL_NAME`）。

## 切换算法与 Harness（无需复制 YAML）

- **切换 GA 算法**：修改 `orchestrator.preset` 为 `gepa`、`ace`、`ahe`、`opro`、`rrsi` 或 `skillopt`；框架会在 `corsi plan` 阶段前置校验目标组件是否满足对应 `scope_limit`。
- **切换 Harness**：将 `target.backend` 改为 `jiuwenswarm` 即可切换至 GA 级 `JiuwenSwarm`。
- **切换数据规模**：将 `evaluation.benchmark.profile` 从 `smoke` 改为 `small`（8/4/8）或 `standard`（32/16/32）。

## 对比条件与预算参考

- 历史 SearchQA 抽样对照通常使用 `32/16/32` 规模与 `seed: 42`；默认 Worker 预算为 `32768` 输出 Token / `600s`（`ahe` 编辑阶段可延长至 `1200s`），Target 为 `16384` 输出 Token / `300s` / `10` 轮。
- `skillopt` 只演进 Skill，开启 Train 参考答案反馈；比较不同演进方法时应保留各自的数据 `profile`、种子、编辑范围和 Token 预算后再核对 Test 分数。
- 运行前可通过 `corsi plan --config demo/recipe.yaml` 检查 Harness、Worker 与容器镜像配置。
