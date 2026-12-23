---
id: N-20261126-lazy-run-detail
type: N
title: 运行详情为何使用轻量摘要与按需读取
author: guoyork
author_email: yongkang_guo@pku.edu.cn
modules:
- rsi-lab
- run-records
files:
- plugins/rsi-lab/tools/rsi_lab_core.py
- corsi/report/records.py
- tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py
sources:
- id: B_20261126_1033_lazy-run-detail
  author: guoyork
  author_email: yongkang_guo@pku.edu.cn
  git_blob: 6b20ec6e253f8db3683ecaa34635761b5c63845a
- id: B_20261119_1054_task-artifact-archive-replay
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: 620df0029b7a7d833b8bd4b44cd60c875d17a2b6
---

# 运行详情为何使用轻量摘要与按需读取

页面摘要应只读取展示所需的事实；大输入、完整结果和 Agent 日志留到用户展开时读取。仅给整份详情加缓存仍不能解决首次全量同步和解析造成的阻塞。本记录保留原作者 guoyork，当前机制见 [D](../designs/D-20261123-rsi-lab/design.md)，保证见 [S-34](../specs/S-34-result-reading.md)。

## 1. 故障规模与因果

原 B记录的旧运行主归档只有 348123 字节，但 349 个 runtime 文件合计 705955376 字节，最大单文件 139991545 字节。只根据主归档大小判断详情开销，会漏掉其引用的输入与日志。

```mermaid
flowchart LR
    A[轮询或打开详情] --> B[复制全部 runtime]
    B --> C[同步校验与详情再次完整解析]
    C --> D[大启动输入与日志进入首屏读取成本]
    D --> E[延迟及内存放大]
```

因此修复同时处理传输、解析和缓存：摘要只同步依赖，记录投影跳过大输入，原始正文按正式引用分页取回。当前共享投影已位于 [records.py](../../../corsi/report/records.py)，插件读取器负责加载它，不应依旧按历史文件位置维护第二份实现。

## 2. 取舍及必须保留的边界

| 选择 | 收益 | 代价与条件 |
| --- | --- | --- |
| 轻量摘要与正文分开 | 首屏不必加载完整请求、结果和会话日志 | 展开时增加请求；正文必须仍可追溯到原归档 |
| 独立不可变正文缓存 | 周期性替换摘要镜像不会清掉已读正文 | 缓存按摘要命名，仍校验正式引用和文件哈希 |
| 概览过期先读旧快照 | 后台刷新不阻塞已有概览 | 展示生成时间和刷新状态；不能把旧快照误当最新事实 |
| 按运行隔离同步锁 | 不同运行不被一个全局锁串行阻塞 | 同一运行仍需避免镜像竞争发布 |

删除、接管和配置变化需触发相应失效；后台刷新必须检查 generation，避免已经删除的旧结果被异步任务重新发布。缓存是可重建视图，不能改变正式归档、冻结源码或执行身份。

## 3. 历史测量与可复现边界

以下数值沿用原 B 的旧运行测量，不是本次迁移重新测得的性能承诺。

| 条件 | 原记录观察 | 限制 |
| --- | --- | --- |
| 1GB 容器内旧完整 summary | 约 706MB 读取、10.224 秒、峰值 RSS 1028.6MiB | 该旧运行及当时版本的观察 |
| 改后首次摘要同步 | 2406549 字节、1.496 秒 | 不含所有首次详情开销 |
| 改后完整首次详情/再次详情 | 7.706 秒 / 0.525 秒 | 首次包含替换旧大镜像，不能直接与单独 summary 耗时比较 |
| 概览首生成/内存命中/磁盘命中 | 1.1588 / 0.0004 / 0.0191 秒 | 原现场 56 项实验中展示 5 项 |

[当前测试](../../../tests/unit_tests/plugins/rsi_lab/test_rsi_lab.py)可核对 `test_light_detail_skips_inputs_and_caches_unchanged_archive`、`test_call_record_is_lazy_bounded_and_checks_archive_digest`、`test_stale_overview_refreshes_once_and_cannot_restore_deleted_cache` 等行为。它们验证读取量边界、身份和竞态，不替代旧现场的性能重测、浏览器视觉验收或真实 Docker 验收。

原容器缺少摘要辅助能力时仍有首次复制兼容路径；后续若变更归档结构或原生用量来源，应同时核对摘要依赖和缓存失效条件。


## 同一放大机制也发生在小写入上

逐题产物发布曾为每个小文件重新打开整个归档，并校验此前关联的大响应；因此一次小写入的成本随历史增长。复用所属执行的产物发布器，和读取端只解析所需投影，分别处理写入与读取的重复工作，不能只优化其中一端。正式归档的摘要与引用校验仍保留，缓存不制造终态；当前归档职责见 [D](../designs/D-20261105-run-records/design.md)。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `B_20261126_1033_lazy-run-detail` | guoyork | yongkang_guo@pku.edu.cn |
| `B_20261119_1054_task-artifact-archive-replay` | longyongliu | longyongliu@huawei.com |
