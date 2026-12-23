---
id: S-24-adapter-preparation
type: S
title: Benchmark 接入与准备规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- benchmark-integration
files:
- corsi/contracts/benchmark.py
- corsi/kernel/evaluation/evaluator.py
- corsi/substrate/preparation.py
- corsi/kernel/recipe.py
- corsi/adapters/benchmark/registry.py
- corsi/adapters/benchmark/registration.py
- corsi/adapters/benchmark/split_dataset.py
---


# Benchmark 接入与准备规约

本规约约束 Benchmark 向运行框架提供任务、资源和评分的交接。所属模块见 [D](../designs/D-20261105-benchmark-integration/design.md)。本地问答输入另见 [S-29](S-29-local-qa-inputs.md)，评估计划、恢复和报告规则仍见 [S-05](S-05-evaluation-engine.md)。

## 1. 接入与配置

| 入口 | 输入及保证 | 失败条件 |
| --- | --- | --- |
| Recipe 与 Experiment 注册 | 通过 `use` 及可选 `variant` 选择注册实现，`config` 交给该实现解释 | 未注册名称、缺少或无效 variant、配置冲突报错 |
| Recipe 直接绑定 | `module`、`name`、`config` 定位组件，经组件检查后按规范化配置准备 | 组件不可加载或接口不满足检查时拒绝；不要求先登记 Experiment 名称 |

`resolve_config(config, *, base_dir)` 解释组件配置。适配器声明的输入资源由框架纳入运行准备；数据集自有来源及评分版本随实现维护。协议入口见 [Benchmark](../../../corsi/contracts/benchmark.py)，组件检查见 [recipe.py](../../../corsi/kernel/recipe.py)。

正式实现及其数据、评分资源位于 `corsi/adapters/benchmark/`。`corsi/adapters/benchmark/registry.py` 声明正式名称、variant 与绑定。框架按引用校验并加载所选实现。已冻结的旧模块路径由创建该运行的 CO-RSI 版本解释。

## 2. 准备与运行绑定

`prepare(config, context)` 返回可持久化的 `PreparedBenchmark` 结构。`PreparationContext` 提供运行与执行身份、截止时间及产物写入能力；写入路径使用 `public/` 或 `private/` 命名空间，返回引用供准备结果声明。

| 字段 | 含义 | 消费方 |
| --- | --- | --- |
| `schema_version` | 准备结构版本 `2` | 框架准备流程 |
| `tasks` | 任务 ID、内容身份、split、公开输入 | 评估层及 Target |
| `public_artifacts` | 执行可用资源引用 | Target 运行交接 |
| `private_artifacts` | 答案、判分或来源资料引用 | Benchmark 判分侧 |
| `conditions` | 评分与运行身份、主指标、各指标的方向、聚合与失败分、判分计量及执行条件 | 运行绑定与评估条件校验 |

准备入口只准备运行级任务与资源，不创建 Kernel、不选择算子，也不扩大 Scope。每项的临时环境恢复与清理由评估和受管执行流程负责。

具体类型见 [preparation.py](../../../corsi/substrate/preparation.py)。`create(prepared, context)` 从已保存的准备结果和冻结配置构造同类型的判分实例；实例不能以当前外部数据替换原任务与判分资源。准备提交、中断续接和输入冻结由 [Recipe 规约](S-11-recipe-assembly.md)规定。

| 条款 | 条件 | 保证 | 观察点 |
| --- | --- | --- | --- |
| BI-1 | 将任务交给 Target | 标准答案、隐藏测试及私有判分配置不进入公开输入与可访问的执行资源 | Task 与 Target 资源交接 |
| BI-2 | 恢复已准备运行 | 使用原准备事实，保持任务与评分条件身份 | 保存的 runtime、产物摘要与绑定 |
| BI-3 | 形成评分 | 指标名称、单位、优化方向、聚合和失败分由 Benchmark 声明 | conditions 与评估报告 |
| BI-4 | 返回判分证据 | artifacts 留在判分侧；可选 public_feedback 由适配器显式脱敏，不自动复制日志 | `grade` 返回值与反馈投影 |

## 3. 判分与失败

`grade(task, result, *, timeout)` 消费已关联任务和快照的 `ExecutionResult`，并返回 `TaskScore` 中的 `scores` 和 `artifacts`。评分可发布显式的 `public_feedback` 或提供 `token_usage`。Evaluator 检查指标，再按已声明的 mean、min 或 max 聚合。执行回执身份、计量、评分工件校验及故障分类由 [S-05](S-05-evaluation-engine.md) 规定。

## 4. 验证入口

| 条款/交接 | 测试入口 | 预期观察 |
| --- | --- | --- |
| 注册绑定 | [test_benchmark_binding.py](../../../tests/unit_tests/run/test_benchmark_binding.py) | 同一数据选择下 baseline 与 evolution 保持评分及 Target 条件 |
| BI-1 与参考答案检查 | [test_private_grading.py](../../../tests/unit_tests/adapters/benchmark/harness/test_private_grading.py) | 公开题面不含答案；篡改私有答案和重复内容被拒绝 |
| BI-2 的框架承接 | [test_recipe_preparation.py](../../../tests/system_tests/kernel/test_recipe_preparation.py) | 准备提交中断后保留可复用的完整结果 |

这里列出契约的检查入口，不累计历次运行成绩。
