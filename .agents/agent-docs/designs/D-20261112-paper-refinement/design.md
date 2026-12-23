---
title: 论文文档优化场景落地方案
author: sun_yuqi
author_email: sunyuqi4@huawei.com
type: D
id: D-20261112-paper-refinement
modules:
- paper-refinement
files:
- examples/paper_refinement/src/task.py
- examples/paper_refinement/src/checks.py
- examples/paper_refinement/src/gate.py
- corsi/adapters/benchmark/paper/pairwise_evaluator.py
sources:
- id: D-20261112-2041-paper-artifact-refinement
  author: sun_yuqi
  author_email: sunyuqi4@huawei.com
  git_blob: 7c004c010622b74d415056bfe0e5cdc0db9e0d4c
- id: F_20261117_1642_paper-artifact-refinement
  author: sun_yuqi
  author_email: sunyuqi4@huawei.com
  git_blob: fa85c9459ac355b67697b7f2a2e197cdb2a50917
- id: B_20261118_0938_paper-terminology-integration
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: f56aa0067fb49783e1a7774491c8816259de35ca
---


# 论文文档优化场景落地方案

论文文档优化以冻结证据为约束，对已有 LaTeX 论文提出局部修改。确定性检查核对文件、编译和证据一致性。Judge 比较父稿和候选。Gate 根据报告判定候选是否满足晋升条件，框架提交正式接受结果。 [官方案例](../../../../examples/paper_refinement/README.md) · [案例配方](../../../../examples/paper_refinement/recipe.yaml)

[论文优化与裁决规约](../../specs/S-23-paper-refinement.md) · [L1/L2 原因码](../../specs/S-23-paper-refinement.md#3-裁决表)

## 代码入口

从仓库根目录定位本模块实现：

```text
.
├── examples/paper_refinement/src/task.py
├── examples/paper_refinement/src/checks.py
├── examples/paper_refinement/src/gate.py
└── corsi/adapters/benchmark/paper/pairwise_evaluator.py
```

## 论文输入与候选

case-0 的 main.tex、sections/*.tex、refs.bib 和 evidence/ 进入根快照。正文可改，参考文献和证据可见且只读。Target 从版本快照读取论文，Benchmark 准备章节 Train 任务及论文级 Gate 任务。修改以有范围的局部 patch 交付，底座保存实际 Diff 和完整候选。

## 六阶段论文迭代

| 阶段 | 案例中的执行 |
| --- | --- |
| Select | greedy_best 从已接受版本取父稿。 |
| Rollout | 取章节任务，取得 L0 告警和章节质量反馈。 |
| Diagnose | PaperReviewDiagnoser 将弱项与证据关联到具体文件和可验收的修改建议，坏格式输出按配置重采样。 |
| Optimize | PaperSectionMutator 给定位章节生成局部修改，限制操作和改动量，图像及样式文件不展开到诊断提示。 |
| Filter | PaperIntegrityGuard 对真实候选作 L0 检查，核验路径、编译、引用、数字和结构。 |
| Gate | PaperPairedGate 依据 L1 父子分数与 L2 比较裁决。归档保存候选、拒绝原因及接受终态。 |

[候选执行](../../../../corsi/adapters/target/paper.py) · [案例配方](../../../../examples/paper_refinement/recipe.yaml)

## 双量表、双向盲评与准入

**L1 双量表筛选。** Judge 用 General 和 Experiment Rigor 评估各版论文。默认正式评分每份量表采样 5 次，汇总维度分数及离散标记，两份量表各占综合分的一半。Train 使用章节级单次 General 反馈。裁判条件进入缓存身份，可用 `CORSI_JUDGE_MODEL` 等环境配置独立裁判。Gate 用同条件的父子报告核对有效性、候选离散度和综合分门槛。评分无效时记录 `abstain:l1_invalid`，候选离散或综合分未达门槛时分别记录 `reject:dispersion`、`reject:composite`。这些情况均跳过 L2。

**L2 双向盲评裁决。** 配置成对端口且 L1 通过后，Judge 对父稿和候选去标识、交换呈现顺序做两次比较，再映射回版本。双向盲评判断裁判更偏好哪一稿。候选胜出时接受，父稿胜出时记录 `reject:parent_win`，平局按 `accept_tie` 决定。双向比较发生位置冲突或输出无效时，分别记录 `abstain:position_conflict`、`abstain:invalid`。弃权表示裁判无法可靠选择，也会阻止晋升。评分与比较的缓存及用量归评估维护，Gate 消费裁判报告并记录裁决。 [Benchmark](../../../../corsi/adapters/benchmark/paper/benchmark.py) · [成对评估](../../../../corsi/adapters/benchmark/paper/pairwise_evaluator.py) · [裁决](../../../../corsi/adapters/benchmark/paper/judge/decision.py) · [评估设计](../D-20261105-evaluation/design.md)

验收以 case-0 为输入，检查越权或编译失败候选在 L0 停止，L1 未通过时跳过 L2，并核对双向冲突、无效比较和父稿胜出的归档原因各自准确。交付从归档读取 selected_version 和初始、候选快照，可按版本对比文件；产品模板如何生成与启动由 RSI Lab 主设计维护。 [集成测试](../../../../tests/system_tests/examples/paper_refinement/test_paper_recipe.py) · [产品入口](../D-20261123-rsi-lab/design.md)

## 候选差异与 PDF 来源

论文预览以归档快照 ID 定位某一版源文件。快照自带 `parent_id`，逐文件的 TeX 差异比较这两个快照中的同一路径。父稿缺失时仍可读取候选文件；页面只在能确定父稿时提供逐行差异。被拒绝的候选也可比较。

PDF 以实际参与编译的源文件树、编译镜像摘要和主文件定位构建。这样同一快照可以复用完整性检查生成的构建，也可在缓存缺失时独立编译。不同候选即使共用一个输出目录，预览仍用各自的快照求构建键。PDF、页面图片和失败诊断是从构建派生的结果，论文晋升仍由正式裁决和接受记录决定。 [论文预览产物规约](../../specs/S-23-paper-refinement.md#5-候选差异与构建产物) · [产品查看入口](../D-20261123-rsi-lab/design.md)


## 行为契约与经验

- [论文优化与裁决规约](../../specs/S-23-paper-refinement.md)

## 来源与署名

以下为迁移前的文档标识与原署名。源文件正文可在 Git 基线 `4eff5b388bec85faad22ac7a0c592ba98893db25` 追溯；也可用 `git show <sources.git_blob>` 读取对应原文；本页描述当前机制，历史验收不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261112-2041-paper-artifact-refinement` | sun_yuqi | sunyuqi4@huawei.com |
| `F_20261117_1642_paper-artifact-refinement` | sun_yuqi | sunyuqi4@huawei.com |
| `B_20261118_0938_paper-terminology-integration` | zhangzhongteng | zhangzhongteng1@huawei.com |
