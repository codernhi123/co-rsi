---
title: 任务调度、持久化执行与中断恢复方案
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
type: D
id: D-20261105-kernel-runtime
modules:
- kernel-runtime
files:
- corsi/kernel/runtime.py
- corsi/kernel/scheduling/__init__.py
- corsi/kernel/scheduling/coordinator.py
- corsi/substrate/execution/lifecycle.py
- corsi/kernel/scheduling/quotas.py
- corsi/substrate/execution/retry_policy.py
- corsi/kernel/scheduling/config_mapping.py
- corsi/substrate/execution/config_mapping.py
- corsi/substrate/leasing/sqlite_ledger.py
- corsi/kernel/state/journal.py
- corsi/substrate/execution/supervisor.py
- corsi/kernel/evaluation/managed.py
- corsi/substrate/storage/archive.py
- corsi/substrate/storage/_archive_storage.py
sources:
- id: D-20261105-1420-kernel-runtime
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: b5656130da1a127946cab89ede24215be3d11a0c
- id: D-20261117-1138-durable-concurrency-events
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: b2e61b31f675b6ccf87614cacd438e17c11658fc
- id: F_20261117_1149_durable-concurrency-events
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: b1f86f08703dadde6aed4741e7f362019c2403de
- id: B_20261123_1733_coding-standards-runtime-semantics
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 80e7aa7504d34a0b29517521ee765821de5984cb
---


# 任务调度、持久化执行与中断恢复方案

内核保留单进程协作调度与 `_lend_slots` 让槽防死锁骨架，在保持 L0 串行兼容路径的同时落地**四阶段生命周期、双时钟预算、四维正交配额（三层极简 `loop.scheduling` 配置）、单文件 SQLite WAL 统一账本与 Fencing Token、以及按需启用的 L1-L3 协作流水线与异步 `Search` 能力**。所有历史 `loop.concurrency` 双整数黑盒已统一收敛到 `loop.scheduling`（旧归档仅保留只读兼容）。

[快照提交](../../specs/S-02-snapshot-management.md) · [已提交事实](../../specs/S-04-version-records.md#73-完整调用终态) · [演进运行与恢复规约](../../specs/S-07-kernel-runtime.md)

## 代码入口

```text
corsi/substrate/scheduling/
├── config_mapping.py                       # 零配置 / parallelism+profile / 专家 quotas 三层映射与 cgroup 推导
├── lifecycle.py                            # Queued/Acquiring/Running(Active/Suspended)/Teardown 与 DualClock
└── retry_policy.py                         # retry_exclude_exceptions 黑名单、CancelToken 与 bounded_drain

corsi/kernel/
├── runtime.py                              # Kernel 装配：持有 SqliteLedger、RunQuotaScope 与 Coordinator
├── scheduling/
│   ├── coordinator.py                      # 单进程协作内核（四阶段+双时钟、四维准入、submit_call/wait_any/cancel）
│   ├── lifecycle.py                        # 内核侧生命周期类型导出
│   ├── quotas.py                           # RunQuotaScope（Search / Model AIMD / Compute cgroup / Exclusive）
│   ├── retry_policy.py                     # 内核侧重试排除与取消令牌导出
│   └── config_mapping.py                   # build_run_quota_scope（将 ResolvedSchedulingConfig 装配为 RunQuotaScope）
├── state/journal.py                        # 阶段结果与版本谱系事实（配合 archive.jsonl）
├── execution/supervisor.py                 # ProcessExecutor 与工作区/模型桥接
└── evaluation/managed.py                   # Target/Benchmark 受管评测桥接
```

## 四阶段生命周期、双时钟与异常治理

1. **四阶段与等待归因**：单次执行经过 `Queued -> Acquiring -> Running(Active | Suspended) -> Teardown(Draining -> VerifyingRelease)` 到达终态（`Completed`/`Failed`/`TimedOut`/`Cancelled`/`Quarantined`）。所有非 `Active` 等待必须标明 `WaitReason`（`frontier_full` / `wave_dependency` / `compute_quota` / `model_rate_limit` / `resource_lease_busy` / `infeasible`），其中 `infeasible` 立即失败不入队。
2. **双时钟与阶段超时**：`wall_deadline` 全程走表兜底总延迟；`working_limit` **仅在 `Running(Active)` 走表**，在 `Queued`、`Acquiring`、`Teardown` 及 `Running(Suspended)`（429 退避、`_lend_slots` 等待子调用）期间暂停；`Acquiring` 与 `Teardown` 另设 `acquire_timeout` 与 `teardown_timeout`。`Coordinator.tick()` 主动检查超时并经 `drain -> verify_clean` 收尾，清场未确认时标记 `Quarantined`。
3. **异常排除与有界取消**：`RetryPolicy` 将编译失败、Scope 越界、`working_limit` 超时、非法输出、`ProbeError`、`InfeasibleRequestError` 列入 `retry_exclude_exceptions`（即使上游标记 `retryable=True` 也禁止重试），仅对 408/425/429/5xx 与网络闪断退避重试。`CancelToken` 支持父子级联唤醒与 `bounded_drain` 有界排空。

## 四维正交配额与三层 `scheduling` 配置

配置面彻底废除旧 `loop.concurrency` 双整数，统一采用 `loop.scheduling` 三层渐进式配置，并按单次 `run_id` 隔离创建 `RunQuotaScope`（无全局共享信号量）：

| 维度 | 职责与隔离 | 调优层级（外部输入） |
| --- | --- | --- |
| `SearchFrontierQuota` | 限制活跃搜索分支与前沿窗口 | **第 1 层零配置**：空 `{}` 自动由 cgroup/宿主机 CPU 与内存安全推导 |
| `ModelEndpointPool` | 按 `(provider, endpoint, role)` 分池 + AIMD（429 减半、成功线性探测），**彻底隔离 Worker 与 Target** | **第 2 层单旋钮**：`parallelism: N`、`profile: conservative \| balanced \| aggressive`、`devices: [...]` |
| `ComputeSandboxPool` | 对齐 cgroup CPU/内存与沙箱槽位；`_lend_slots()` 等待子调用时临时让出计算槽并暂停 `working_limit` | **第 3 层专家覆写**：`quotas: {search, model, compute, exclusive}`、`clock_budget`、`max_staleness` |
| `ExclusiveResourceQuota` | 可选挂载硬件/节点租约池，物理不足秒级 `infeasible` 失败；纯 API/CPU 任务完全绕过 | 诊断接口 `Coordinator.bottleneck_summary()` 直接输出人话瓶颈归因 |

## 单文件 SQLite WAL 账本与 `archive.jsonl` 分工

- **`scheduling.sqlite3`（调度与租约唯一真值）**：使用 `PRAGMA journal_mode=WAL`、`busy_timeout=5000` 与 `BEGIN IMMEDIATE` 消除多进程 `SQLITE_BUSY`。包含 6 张表：`execution_ledger`（执行生命周期与单调 `lease_generation` Fencing Token，迟到写回 `rowcount==0` 立即抛 `StaleFenceError`）、`resource_leases`、`affinity_bindings`、`dead_letters`（DLQ）、`decision_records`（单调 `seq` 决策流）与 `execution_events`（支持 `SqliteLedger.why(execution_id)` 全链路诊断）。
- **`archive.jsonl` / `Journal`（版本与评测正式档案）**：继续负责不可变快照谱系、计量账单、评测报告和 `run-views` 投影；`Search.commit` 与流水线决策同步写入 `decision_records`，保障崩溃重启先清场未终态执行再按 `seq` 100% 确定性重放。

## 协作式 L0–L3 调度与编排能力

L0 串行兼容路径（`call` 与同步 `map`）与按需启用的 L1–L3 流式重叠、连续前沿及推测剪枝能力**全部运行在单线程协作 `Coordinator` 之上**，共享同一套四维配额、双时钟、`_lend_slots` 与 `CancelToken`，不再另起独立线程池或额外流水线包装层。`MultiCandidateOrchestrator` 在 `pipeline: true` 时通过 `submit_call` / `submit_evaluation` / `wait_any` 让先完成改写的候选立即流入 `Filter -> Evaluate -> Gate`，同时其他候选并行推进 `Optimize`；`OrchestrationRuntime.search`（`Search`）配合 `max_staleness` 与 `SqliteLedger.decision_records` 支持可恢复异步前沿探索。

## 行为契约与验证

- [演进运行与恢复规约](../../specs/S-07-kernel-runtime.md) · [编排接口规约](../../specs/S-21-orchestration.md)
- 验证入口：[生命周期与重试](../../../../tests/unit_tests/kernel/scheduling/test_lifecycle_and_retry.py) · [配额与配置映射](../../../../tests/unit_tests/kernel/scheduling/test_quotas_and_config.py) · [流水线原语](../../../../tests/unit_tests/kernel/scheduling/test_pipeline_primitives.py) · [受管并发](../../../../tests/unit_tests/kernel/test_durable_concurrency.py)

本设计主来源作者为 zhangzhongteng（zhangzhongteng1@huawei.com），历史 git blob 见 frontmatter `sources`。
