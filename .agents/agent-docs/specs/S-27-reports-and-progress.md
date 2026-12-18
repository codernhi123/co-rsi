---
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
title: 运行报告、发布与进度契约
type: S
id: S-27-reports-and-progress
modules:
- run-views
files:
- src/corsi/views/reporting.py
- src/corsi/views/publication.py
- src/corsi/views/progress.py
- src/corsi/views/comparison.py
- src/corsi/run/terminal_progress.py
---

# 运行报告、发布与进度契约

由 CLI 报告条款迁入，保留原署名；运行视图解释已提交事实，显式刷新只写派生产物。

## 只读报告

`report --output DIR` 展示准备／运行状态、停止原因、版本、尝试、评估引用与指标，以及累计用量。未结束的尝试和失败记录一并保留。已登记但没有正式报告的手动评估显示为 `pending`，不据此推断进程存活。失败计分、覆盖率和提醒分别展示，不为缺失数据推算分数。

读取期间只呈现已提交事实。若末尾存在无法解析的尾行，返回完整前缀并标明不完整及位置；中间损坏或完整记录不符合契约时失败。报告不执行修复。输出 JSON 为对象，终端摘要包含上述结果的可读表示。

运行摘要读取所需的运行身份、预算、终态和评估字段。已提交的调用输入与完整逐题轨迹继续通过归档引用访问，摘要构造仅保留计数、结果与失败标签。

评估视图分别显示开始时间和已提交终态的观测时间。运行概览以已知的最新事件时间显示更新时间。旧记录缺少终态观测时间时沿用已有的事件时间，概览更新时间仍单调递增。最终 Test 的 CLI JSON 同时返回原始用量 `usage` 和 `usage_context`，后者根据已提交评分契约区分确定性评分与实际模型用量缺失。

初始 Validation 的设施接续保留原评估与原运行终态。接续绑定提交后，运行状态沿用接续终态，待其提交期间显示运行尚未结束。接续评估完整且来源引用与评估身份匹配时，报告以 `effective_initial_validation` 指向接续评估，同时保留两条评估的指标、实评覆盖率与失败计分。

## 实验报告与比较

`report --refresh --output DIR` 刷新单实验派生阅读文件，`report --index --output DIR` 刷新总目录、批次或直接实验目录的导航与比较页。两者只读取已提交事实，不调用模型或执行评分，不修改 `input/`、`run/`，也不改变候选选择。普通 `report --output DIR` 仅读取归档。显式 `report --output DIR --compare BASELINE` 复用相同配对校验，双方归档只读。

summarize 返回 `directory`、`readme`、`summary`、`status`、`reason`、`final_complete`、`metrics`、`usage` 和 `report_error`。index 返回 `directory`、`readme`、`experiments`、`comparisons`、`unreadable` 和 `model_calls=0`；输入为单实验目录时还保留 summarize 字段。机器 JSON 保持兼容，首页和明细路径由返回结果提供。

所选快照的冻结 Test 或最终 Test 审计已提交、至少有一题完成评分且其余题均为已结算的单题执行失败时，阅读页、CLI 摘要和评估 CSV 可展示归档中的全计划分母成绩，并标明失败计分和实际覆盖。取消、未开始、评分故障、共享设施故障或证据不完整时仍按缺失成绩处理。此时 `metrics` 可以有值，`final_complete` 仍为 `false`。退出状态、归档完整性和正式比较仍按各自的完成条件判定。

index 中的错误实验须在导航明示，并使命令返回 1。

实验目录、首页、资源差异、CSV 及配对规则由[运行视图设计](../designs/D-20261109-run-views/design.md)维护。页面从 Archive 派生，不能作为第二份运行事实或 Worker 反馈。

AHE 与其他算法共用候选树、尝试、评估和选中版本字段。刷新时，阅读页和 `reports/evolution.json` 的 `evidence` 依据已提交产物附加 Train 候选改动的预测命中与未声明退化（`train_attribution`）、Validation 排名与不完整评估（`validation_ranking`），以及已有的逐题行为和提示词观测（`train_observations`、`prompt_observations`）。缺少某类证据时省略对应明细。

SWE-bench 源码 AHE 的 `trace_attribution` 按候选改动路径展示经过校验的 Train 轨迹引用、预期行为和已记录的 DSH 源码依据。报告使用同题同重复编号的父本与候选 Train 观测，分别标明符合预期、未见预期变化和证据不足。候选清单缺少轨迹引用时省略行为对照，已记录的 DSH 源码引用仍可单独展示。行为对照用于核对预测，双轨迹或 DSH 源码的独立贡献需要同条件对照实验。

配对核验入口为 [verify_experiment_pair.py](../../../src/corsi/reports/verify_experiment_pair.py)，其输出不改变公共 CLI 的返回契约。

自动对比按同批次、同benchmark分组，基线必须唯一，分别与同组各演进实验配对；复用experiment_comparison的配对输入检查，核验配置、成员、Task配置、初始资源及归档初始快照。要求正常终态、一次所选版本完整Test、可比执行模式（允许独立零演进基线对完整演进）和账本中唯一且一致的实际Task模型身份；否则只显示不可比原因，不计算差值。通过后显示主指标百分点差值，明确为单次观察，不声称稳定收益。迁移不自动算常规演进收益，保留显式source-run核验工具。批次刷新对每个实验只读取一次公开运行报告，阅读页和比较使用同一已提交前缀；不以派生JSON替代Archive，也不改变summarize/index的CLI返回字段。

显式比较支持当前格式的 Recipe 归档及其接续分支。比较结果呈现已提交的来源运行、检查点和 Optimize 接续关系，并从已评分的 Task 轨迹读出实际镜像和模型。计算差值前，从已提交的 `recipe:identity` 核对冻结的 Target 绑定及执行配置，包括模型调用额度、输出上限和时限。候选工作区由根快照核对。源码构建身份一致时，宿主的源码环境目录仅用于定位该构建。镜像、模型、Target 执行配置或评分条件无法确认一致时，比较返回未通过。

## 报告发布与完成标记

报告刷新按一次已提交归档读取边界重建页面与结果，读取或发布失败时可显式重试刷新，运行记录保持只读。尾部不完整时仅展示已提交前缀；无法读取时返回 `report_error` 并标明暂无可信最终成绩。历史实验的 `reports/summary.md` 链接由刷新保留并指向当前实验首页。人工维护的 README 保留，生成内容写到受管理的 `EXPERIMENT.md`。

直接 Recipe 运行及接续分支可用 `report --refresh` 生成或更新成绩页、`reports/test-items.csv` 与 `reports/changes.md`。逐题成绩来自选中版本已提交的 Test。候选差异按各自归档父本计算。刷新保留原运行格式，接续仍按直接 Recipe 入口运行。

Experiment 的 run/evaluate 在 `RunSession` 关闭且最终派生报告发布之后，才写 `logs/last-command.json` 的 `completed`。发布抛错时该阶段标记 `failed`。阶段标记表示命令阶段结束；调用方仍核对退出码、`report_error` 和需要时的 `final_complete` 来判断是否有可用最终成绩。失败或取消后的报告刷新尽力完成，不能替代原失败。 [发布顺序回归](../../../tests/system_tests/run/experiments/test_experiment_output.py) · [相关设计](../designs/D-20261109-run-views/design.md)

## 运行进度

`run`、`evaluate` 和恢复命令通过只读运行视图获取正式事件、观察事件和实际评测计划。终端在 stderr 显示阶段及评测进度，TTY 就地更新，管道逐行追加。一题的全部计划采样均产生有效评分后计入已评题数。有效零分属于有效评分。有效采样、失败与未处理另计，正式报告沿用同一口径。历史多采样报告缺少逐项身份时，显示可核实的有效采样及失败数。阶段与评测可附带已知轮次、版本、划分及正式提交的成绩和裁决理由。观察缺失时从连续的持久计划与明细重建进度，已提交的报告通过产物引用校验给出正式数量。只读查询不创建文件、不修复归档，也不触发任何模型调用。

RSI Lab 使用共享结构化视图，并在现有详情中呈现已评题数、重复采样数和失败数。阶段卡片保留其算子调用计数。旧运行缺少评测证据时仍可显示原有字段。公开报告保留原命令、旧 `corsi.reports` 及 `corsi.substrate.reporting` 导入。显式 `report --refresh` 和 `report --index` 继续发布派生产物。

默认串行 Train 进度沿已完成的逻辑 Rollout 计数。外部首轮引用、缓存复用和设施恢复通过各自的已提交关联核对。同一 Rollout 的失败报告与恢复报告只占一个计划批次，未完成的批次保留其状态。终端在运行结束行前同步等待读取已提交评估终态，并输出成绩、覆盖率和失败数。进度写入 stderr，CLI 的 JSON 输出保留在 stdout。
