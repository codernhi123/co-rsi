---
id: S-30-harness-base
title: RSI Lab Harness 底座选择契约
type: S
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules:
- rsi-lab
files:
- corsi/lab/static/app.js
- corsi/lab/tools/rsi_lab_core.py
- corsi/lab/tools/rsi_lab_dataset_structured.py
- corsi/lab/lab_method_defaults.yaml
updated: 2026-11-27
---


# RSI Lab Harness 底座选择契约

模块机制与相邻边界见[Design](../designs/D-20261123-rsi-lab/design.md)。

底座选择器只在 Harness 优化中显示。它按场景和已展开的 `agent.backend` 筛选任务模板。插件提交所选模板路径，预览、保存和启动复用 Experiment 解析规则。初始资源、跑题 Target 及原生 Worker 均从模板选定的底座装配。评分由 Benchmark 承担。左侧 Agent 后端只影响 `agentic_mutator` 的候选生成配置。

官方示例从 `corsi/application/catalog/catalog.yaml` 读取。公开研究与对照配方从 `examples/swebench/*.yaml` 及 `examples/*/recipe.yaml` 发现。工作区的生成、导入和数据集配置继续从各自入口选择。

研究配方的任务、方法、预算和编辑范围来自同一份已装配配置。沿用配方启动时，Runner 使用所选 YAML。切换方法时，Lab 读取 `corsi/lab/lab_method_defaults.yaml` 的产品默认值，由框架结合当前 Harness 资源、指令文件和模板 Scope 计算编辑范围。产品默认值独立于研究配方。JiuwenSwarm 的受管环境由容器中的 Runner 检查。

结构化数据集生成独立的 `baseline.yaml`，内含选定 Benchmark 和基线执行条件。旧模板标识通过显式映射指向等价入口。用户侧配置支持统一 `target.kind: agent` 写法并可省略 `schema_version`，导入、预览、保存和启动经统一配置入口归一化后使用内部规范格式。选择方法模板时将绑定及配置写入草稿。选用演进方法时，Lab 将尝试轮数写入 `loop.max_attempts`（各方法入口按 `loop.max_attempts` 控制搜索轮数，不再冗余写入 GEPA `orchestrator.config.max_iterations`）。已落盘的旧配置通过 `corsi migrate-experiment` 转换，历史结果与恢复使用原归档。启动新的冻结迁移时，Lab 可只读挂载工作区 `local_runs/` 下的完整源实验，运行目录与源身份报告一起提供给 Runner。
