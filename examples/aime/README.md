# AIME 内置数学推理演进案例

本案例使用固定版本的 **AIME** 数学竞赛题目验证数学推理 Agent 的评测与自演进闭环，默认采用 **LiteAgent + GEPA Preset** 与 `standard` 数据配置（按 `seed: 42` 切分）。

## 快速开始

```sh
corsi example fetch aime --dest ./aime
corsi plan --config ./aime/recipe.yaml
corsi evaluate --config ./aime/recipe.yaml --output runs/aime-baseline
corsi run --config ./aime/recipe.yaml --output runs/aime-evolution --audit-final
corsi evaluate --from-run runs/aime-evolution --output runs/aime-recheck
```

评分器要求模型在 `\\boxed{...}` 内给出 `0–999` 整数（无方框时读取最后一个非空行），与参考整数严格一致得 1 分。

## 切换 Harness 与算法

- 修改 `target.backend`（如 `liteagent` → `jiuwenswarm`）即可在同一题目集上切换 Agent Harness；
- 修改 `orchestrator.preset`（如 `gepa`、`ace`、`ahe`、`opro`、`rrsi`、`skillopt`）即可切换演进算法，并通过 `corsi plan` 预先检查最终 Scope 与参数来源。
