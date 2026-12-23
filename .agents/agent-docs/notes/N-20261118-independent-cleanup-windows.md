---
id: N-20261118-independent-cleanup-windows
type: N
title: 执行收尾为什么需要独立观测窗口
author: longyongliu
author_email: longyongliu@huawei.com
modules:
- managed-execution
files:
- corsi/substrate/execution/supervisor.py
- corsi/substrate/process/process_scope.py
- tests/unit_tests/kernel/test_cleanup_windows.py
sources:
- id: B_20261118_1646_execution-cleanup-windows
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: f67165c3fbf0908214518d876236477bc597c72e
- id: B_20261117_1543_killpg-exit-race
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 149663ca0d855dd15c2e94dea014402dbc8de9f2
---

# 执行收尾为什么需要独立观测窗口

收尾的前置持久化不能消耗后续进程观测的全部时间。否则“没有发现存活进程”可能只是“根本没有执行观测”，无法成为安全恢复的依据。本记录继承原 B 的作者，当前结束契约见 [S-10](../specs/S-10-managed-execution.md#32-结束事实交接)。

## 1. 故障与原因

原故障记录描述了一次共享收尾期限耗尽后，`observations=0`、`empty_observations=0` 且未生成结束证明的失败。记录没有证实宿主休眠、OOM 或磁盘故障，因此不能把这些猜测写成根因。

```mermaid
flowchart LR
    A[先创建共享截止时间] --> B[关闭接纳或读取登记耗时]
    B --> C[进入观测时期限已过]
    C --> D[零次观测，无法确认结束]
    E[读取登记后再建立观测期限] --> F[仍要求两次完整空观测]
```

修复给关闭接纳、直接子进程等待以及读取登记后的成员观测分别设置有限窗口。登记读取本身未因此变成可硬抢占 I/O，业务请求的 deadline 也没有延长。当前实现是 [supervisor.py 的 `_close_process_scope`](../../../corsi/substrate/execution/supervisor.py)。

## 2. 为什么不能降低结束判据

| 处理 | 后果 |
| --- | --- |
| 保持共享窗口，仅把未观测当作空 | 会在没有证据时允许替代执行，可能重复副作用 |
| 延长业务执行时间 | 改变业务超时条件，且没有解决收尾各阶段相互挤占 |
| 独立收尾窗口并保留原结束判据 | 前置延迟不抹掉观测机会；失败关闭、直接子进程回收和两次完整空观测仍有效 |

旧缺失证明的运行不能靠“现在看不到进程”补造过去的完成事实。当前原记录复查流程由 [S-10 的旧结束记录检查](../specs/S-10-managed-execution.md#42-旧结束记录的重新检查)负责；本记录不授予补写 `finished.json` 或业务结果的权限。

## 3. 可复现依据与历史范围

[test_cleanup_windows.py](../../../tests/unit_tests/kernel/test_cleanup_windows.py)用受控时钟将接纳或登记读取推进 6 秒，检查进入独立观测窗口后仍完成两次空观测；另有共享旧期限导致零观测、单次观测不能确认、接纳关闭失败不发信号的反例。这些测试证明故障机制，不证明特定平台的实际进程隔离强度。

原 B 中的镜像构建、实验排队、补跑进度和本地收据属于当时现场，仍留在原记录，不复制为当前恢复操作。原验证结论未在本次文档迁移中重放。


## 信号竞争不能代替结束观测

另一次取消与快速退出竞争中，`os.killpg` 返回 PermissionError，旧路径立即中止，未生成结束证明。错误返回既不能证明进程仍活着，也不能证明已经退出。持有原执行所有权的清理器仅在完整观测确认无活成员时跳过该次信号，随后仍需回收子进程、关闭准入并取得两次空观测；观测不完整或仍有成员继续拒绝。这个反例与零次观测具有相同教训：是否发过信号、是否耗尽时间，都不能取代结束证据。当前判据仍由 S-10 维护。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `B_20261118_1646_execution-cleanup-windows` | longyongliu | longyongliu@huawei.com |
| `B_20261117_1543_killpg-exit-race` | zhangzhongteng | zhangzhongteng1@huawei.com |
