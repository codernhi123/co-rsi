---
title: Jiuwen逐题冷启动的镜像运行缓存与历史Broker状态隔离
author: longyongliu
author_email: longyongliu@huawei.com
type: N
id: N-20261124-jiuwen-image-import-cache
modules:
- harness-integration
files:
- corsi/substrate/container/runtime/Dockerfile
status: frozen
sources:
- id: B_20261124_1533_jiuwen-image-import-cache
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: c494bb5d35a827ec36e31c9b3132b7a536ec0d73
---

# 冷启动缓存与历史 Broker 状态的隔离

历史 OPRO 每题约 32 秒，而 HTTP 累计约 2.4 秒。剩余时间不能全部归因于 Broker：固定响应原生执行仍需约 18.9～20.3 秒，完整环境校验约 4 秒；Broker 还反复扫描 3961 条、约 376MB 的历史状态，单次只读测量约 0.516 秒。测量定位了多个成本来源，没有证明某一项独自解释全部开销。

## 两种缓存有不同边界

| 对象 | 决定 | 原因与限制 |
| --- | --- | --- |
| Python 运行缓存 | 构建时生成 checked-hash 缓存，放在独立 `/opt/corsi-python-cache`，保留运行 `-B` | 首版放进上游源码被未跟踪文件校验拒绝；部署缓存不能污染锁定源码，也不能代替环境验证 |
| Broker 历史状态 | 确认旧执行清理后，新部署使用独立状态卷，原状态及 runs 卷保留 | 避免每题扫描全部旧历史；没有改变扫描算法，新卷增长后仍有线性成本 |

构建缓存排除上游 tests/examples/docs/.git，保留运行代码，避免无关示例的语法错误阻塞部署。逐题隔离、依赖锁、提示词、评分及计量保持原有边界；没有改成常驻 Agent。

## 迁移与证据边界

部署身份改变后使用新运行目录，同时核对控制端和 Task 实际镜像。构建完成不代表已经冻结的进程升级；旧卷和已提交结果不能删除或重写。当前交付规则见 [Harness 设计](../designs/D-20261125-harness-integration/design.md)。

旧记录首批每组五题约 25.6 秒，相比原先约 32 秒减少约 20%；这不是局部导入耗时改善比例，也不是长期性能保证。短时 Broker CPU 降低不能外推长期上限。旧现场材料未随仓保存，本次未重测，不保留排队进度、预算和卷操作流水作为当前运行指南。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `B_20261124_1533_jiuwen-image-import-cache` | longyongliu | longyongliu@huawei.com |
