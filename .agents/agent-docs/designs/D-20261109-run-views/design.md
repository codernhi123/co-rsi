---
title: CO-RSI 实验目录与阅读层设计
author: longyongliu
author_email: longyongliu@huawei.com
type: D
id: D-20261109-run-views
modules:
- run-views
files:
- src/corsi/views/records.py
- src/corsi/views/publication.py
- src/corsi/views/progress.py
- src/corsi/views/comparison.py
- src/corsi/run/terminal_progress.py
sources:
- id: D-20261109-1053-corsi-readable-experiments
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 27c56b83b83b5d549e182c592adfd8edfc4250c4
- id: D-20261125-1923-corsi-run-views
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 205932481e7a8f6197782ad28b4b17221ec8a589
- id: D-20261111-1538-corsi-readable-artifacts
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 8735cb7bbaebd99ab246faa98f64b016e6ab531b
- id: F_20261125_1939_corsi_run_views
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: eebd8049271a6695f7823bb98108ea78dc18b213
- id: B_20261113_1101_final-report-publication
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 33b004faa67da3372a4613a25dc4d233d5cefe0f
---

# CO-RSI 实验目录与阅读层设计

运行目录保存可独立核对的输入、正式事实和派生阅读页。维护者从实验首页定位结果，再回到归档确认该结果由哪一份配置、候选和评估产生。

[归档事实](../../specs/S-04-version-records.md) · [用量解释](../../specs/S-06-call-metering.md#外部-agent-派发与阅读层解释) · [冻结输入](../../specs/S-11-recipe-assembly.md#5-新建与恢复) · [报告重建与发布](../../specs/S-12-unified-cli.md#312-报告发布与完成标记)

## 代码入口

从仓库根目录定位本模块实现：

```text
.
├── src/corsi/views/records.py
├── src/corsi/views/publication.py
├── src/corsi/views/evolution_details.py
├── src/corsi/views/evolution_evidence.py
├── src/corsi/views/ahe_evidence.py
├── src/corsi/views/swebench_reference.py
├── src/corsi/views/swebench_evidence.py
├── library/domains/swebench/trace.py
├── src/corsi/views/reading.py
├── src/corsi/views/progress.py
├── src/corsi/views/comparison.py
└── src/corsi/run/terminal_progress.py
```

## 工作区、正式归档与派生产物

| 层 | 位置和职责 |
| --- | --- |
| 用户工作区 | RSI Lab 持有生成的配置、作业状态、日志和运行路径。一次作业可包含结构化 Experiment 子目录；直接 Recipe 入口可直接生成归档。 |
| Experiment 输入 | reports/experiment.yaml 与 reports/experiment.json 保存冻结的展开配置和来源，input/ 保存准备后 Recipe、资源与数据计划，reports/input.json 记录 Recipe 摘要。 |
| 正式运行 | run/ 下保存 archive.jsonl、快照和调用产物；直接 Recipe 输出时以其运行根为准。报告和恢复共读同一组事实。 |
| 派生阅读层 | 实验 README、changes.md、reports/report.json、评估与演进摘要、配对与批次报告。读取同一归档可再生成，发布注意保护人工维护页面。 |

[Experiment 运行](../../../../src/corsi/run/experiment_run.py) · [发布](../../../../src/corsi/views/publication.py) · [产品工作区](../D-20261123-rsi-lab/design.md)

## 一次发布怎样确定完成

准备发布后首先可以读到输入和未完成状态。内核运行写尝试、候选和评估；结果汇总读取归档的终止原因、选中版本与 Test 覆盖，匹配选中快照后才提供最终指标。要求最终审计时，运行正常结束且审计完整、报告可读才返回成功。判断最终成绩时检查完整读取、适用的结束原因、评测快照匹配 selected_version，以及 complete 与覆盖条件；失败计分保留分母和实际覆盖。reports/summary.md 是兼容入口。运行阶段先发布最终阅读页，再发布 logs/last-command.json 的阶段 completed 并退出，作业退出与最终审计完成分别据各自事实展示。 [报告读取](../../../../src/corsi/substrate/reporting.py) · [结果发布](../../../../src/corsi/views/publication.py) · [CLI 契约](../../specs/S-12-unified-cli.md)

阅读页可从入选快照和父本重建文件变化；比较报告先核对分割成员、模型和评分条件，然后展示成功、失败和未知用量。SWE-bench 比较与参考读取共用阅读层的归档校验。参考读取和正式评分器从领域模块取得同一评分器版本。SWE-bench 比较从已评分执行的可信轨迹读取模型名与 Task 镜像，并读取本机 Broker 镜像回执。整套方法汇总用量前，报告以已提交的 Recipe 核对 DSH 子归档的运行、评估、快照和逐题评分证据。仅有外部历史引用时，展示冻结身份，DSH 归档用量及合计为空。缺少价格时金额为空。保留阶段日志和归档便于排查，人工页面与生成页按所有权隔离。验收时从一次完成和一次提前停止的归档重建页面，核对缺 Test、旧入口兼容、失败原因和选中快照。

Recipe 接续分支和 Experiment 共用已提交报告读取器。比较时按运行层的冻结 Target 绑定核对实现、执行配置和源码构建身份。分支将派生页面及逐题成绩写入原运行根的阅读入口和 `reports/`，比较从 `branch:import` 展示谱系，从评分使用的实际 Task 轨迹核对镜像。Train 批次按已完成的 Rollout 调用及其已提交的完整 Train 评估计数。常规恢复沿用评估记录的调用关联，同一运行复用已有评估时读取编排提交的引用。SWE-bench 比较另外核验逐题模型与 Task 镜像。概览用最近已知的事件时间表示更新时间，评估条目同时保留开始与终态观测时间。

报告读取器按运行状态与发布所需的键选择运行事实。评估产物逐份提取指标、覆盖与失败摘要，完成后释放原始轨迹，使长运行的多次阶段输入和轨迹无需同时驻留内存。读取 Test 逐题终态时按执行回执确认所有未获评分的题均属于已结算的单题执行失败。共享网关故障或缺乏归因证据时隐藏成绩。发布层据此展示选中版本已提交的失败计分及分母，正式审计完成性继续取原记录。


AHE 与其他算法共用报告中的候选树、尝试、评估和选中版本。刷新阅读页时按归档 Recipe 的编排器、评分器与算子绑定选择证据视图。AHE 视图读取归因产物与 Validation 排名。SWE-bench 领域模块为算子和报告提供同一套逐题官评、写入与补丁解析。SWE-bench 证据视图将候选清单中的改动关联到同题同重复编号的父本与候选 Train 观测。阅读层用同一份明细生成 Markdown 和 `reports/evolution.json` 的 `evidence`。

论文的 TeX 差异以正式快照和父本为输入，PDF 与页面图片是派生文件。实验详情怎样选择候选及显示构建见 [论文候选预览](../D-20261123-rsi-lab/design.md)。


## 进度读取

CLI 与 RSI Lab 在各自消费进程内调用 `corsi.views`，共享结构化数据，分别渲染。过程事件丢失时，从已持久化的 plan、item 和 report 恢复可确认题量。全部有效采样完成评分后才计入已评题数；失败与有效采样分别统计。终端 TTY 原地更新，管道追加，JSON 单独输出到 stdout，详细诊断留在运行日志。读取和缓存不得改写运行事实。

## 行为契约与经验

- [报告、发布与进度契约](../../specs/S-27-reports-and-progress.md)



## 报告发布与完成标记

最终报告在 RunSession 结束后、成功完成标记之前发布。这样下游看到完成时可以读取对应报告，而不必靠额外等待猜测汇总是否结束；发布失败保留失败状态。当前保证见 [S-27](../../specs/S-27-reports-and-progress.md)。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261109-1053-corsi-readable-experiments` | longyongliu | longyongliu@huawei.com |
| `D-20261125-1923-corsi-run-views` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `D-20261111-1538-corsi-readable-artifacts` | longyongliu | longyongliu@huawei.com |
| `F_20261125_1939_corsi_run_views` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261113_1101_final-report-publication` | longyongliu | longyongliu@huawei.com |
