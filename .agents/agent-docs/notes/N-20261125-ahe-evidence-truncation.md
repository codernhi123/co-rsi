---
title: 证据在最终请求前的截断与投影丢失
author: longyongliu
author_email: longyongliu@huawei.com
type: N
id: N-20261125-ahe-evidence-truncation
modules:
- operator-library
files: []
status: frozen
sources:
- id: B_20261125_1436_ahe-evidence-truncation
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: d77680ec9853bfea1e9d527dcf90a0b7008ffd79
- id: B_20261125_1709_method-evidence-budget
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 0bc6b5e40e83697952bf3b76e40f7cab87a00045
- id: B_20261123_1920_worker-diagnosis-references
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: d43669c585a42f897c932839d2f406fda371a18e
- id: B_20261112_1554_rrsi-structured-diagnosis
  author: yumotu
  author_email: 924602224@qq.com
  git_blob: 4981ae3d665b3f5397c2b1c98d9be8b9b873f581
---

# 证据在最终请求前怎样丢失

诊断对象完整、外层 JSON 合法，都不能证明编辑者收到足够的证据。AHE、GEPA、ACE、Component、OPRO 和 RRSI 的历史故障发生在不同交接点，却共同暴露了“只检查中间结果”的盲区。

## 故障链与取舍

| 交接点 | 原故障 | 为什么局部修复不够 |
| --- | --- | --- |
| 报告 → 摘要 | AHE 首条成功轨迹吞掉 30000 字符额度，失败轨迹与总诊断消失；GEPA/ACE 对序列化 JSON 切片 | 增大额度仍不能保证后面的证据可见 |
| 摘要 → 编辑输入 | GEPA 已限长的合法 JSON 又被 `feedback_input` 截到 12000 字符 | 生产者通过 JSON 校验不代表消费者输入通过 |
| 多题 → 共享预算 | Component/OPRO 前题耗尽预算，后题只剩省略标记 | JSON 合法仍可能丢失决定性的题目内容 |
| 诊断 → Worker | RRSI 或原生 Worker 只投递 summary，丢失 findings/plan；日志引用被当作可读文件 | 结构化字段存在于归档不代表实际请求包含它，路径字符串也不代表已交付文件 |

```mermaid
flowchart LR
    A[公开报告与完整证据] --> B[结构内分配预算]
    B --> C[消费者再次投影]
    C --> D[最终 Worker 请求]
    D --> E[核对字段、任务身份、可读引用与省略标记]
```

处理时在结构内限长，给后续题目预留空间，优先保留总诊断及失败证据，并明确省略；不在编码后的 JSON 上切片。完整原证据继续归档。极小预算只能保证合法编码，不能承诺有用信息。归档引用与已暂存输入需要明确区分，不要求 Worker 打开未交付的宿主路径。

## 怎样复核这类问题

从同一任务的生产报告追到最终调用，核对 findings、计划、失败任务和引用是否仍可见；消费者有二次限长时单独检查。相关行为由 [S-08](../specs/S-08-basic-operators.md)定义，[反馈证据测试](../../../tests/unit_tests/orchestration/common/operators/optimize/test_feedback_evidence.py)覆盖消费边界。

历史模型复测曾确认摘要可解析、证据交付及源码修改链路可用，但包含模型失败、未配对的 Test 与成本变化，不能推出稳定提分，也不能证明过去未改源码只有这一种原因。本次精简未重跑这些实验。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `B_20261125_1436_ahe-evidence-truncation` | longyongliu | longyongliu@huawei.com |
| `B_20261125_1709_method-evidence-budget` | longyongliu | longyongliu@huawei.com |
| `B_20261123_1920_worker-diagnosis-references` | longyongliu | longyongliu@huawei.com |
| `B_20261112_1554_rrsi-structured-diagnosis` | yumotu | 924602224@qq.com |
