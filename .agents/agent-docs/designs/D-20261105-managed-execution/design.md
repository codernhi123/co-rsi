---
id: D-20261105-managed-execution
type: D
title: 受管执行、资源租约与结束确认设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- managed-execution
files:
- corsi/substrate/execution/supervisor.py
- corsi/substrate/process/process_scope.py
- corsi/substrate/process/supervision.py
- corsi/substrate/execution/driver.py
- corsi/substrate/leasing/sqlite_ledger.py
- corsi/substrate/leasing/lease_manager.py
- corsi/substrate/leasing/probe_spi.py
- corsi/adapters/shared/resource_probes/ascend_npu.py
- corsi/adapters/shared/resource_probes/nvidia_gpu.py
- corsi/substrate/sandbox/broker.py
- corsi/adapters/target/cannbench/client.py
sources:
- id: F_20261114_1737_stage-timeouts-retries
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 97e0ee77eb77753c11faf4200ec5a09a990513b3
- id: B_20261119_1951_evaluation-deadline-broker-recovery
  author: longyongliu
  author_email: longyongliu@huawei.com
  git_blob: f50feac860d0b935a0a10cc7151511d864ed7a01
---

# 受管执行、资源租约与结束确认设计

受管执行管理物理调用的启动、阶段约束、产物回传、独占资源租约与物理清场证明。核心原则是**控制面与真实密钥永留宿主机、远端生命周期脱离长连接会话、释放任意资源前必须通过 `VerifyingRelease` 实测清场、探针异常严格 Fail-Closed**。

## 1. 代码布局与三层资源选择分工

```text
corsi/substrate/execution/               # 域 A：ExecutionDriver SPI 与 P2 预留元信息注入
└── driver.py                                # ExecutionDriver / ExecutionHandle 纯 SPI 细腰（环境清洗统一归 policy_guard.ExecEnvPolicy）

corsi/substrate/leasing/                 # 域 A：硬件无关通用资源租约与 SQLite Fencing 账本
├── sqlite_ledger.py                         # 单文件 WAL 账本、BEGIN IMMEDIATE、lease_generation、DLQ 与事件流
├── probe_spi.py                             # ResourceProbe / ResourceLeaseManager SPI、wild PID 分类辅助
└── lease_manager.py                         # SqliteResourceLeaseManager（affinity_group、VerifyingRelease、Quarantined）

corsi/adapters/shared/resource_probes/   # 共享硬件探针适配层（具体设备命令仅驻留于此）
├── ascend_npu.py                            # AscendNpuProbe（npu-smi info 卡表与进程表解析，Fail-Closed）
└── nvidia_gpu.py                            # NvidiaGpuProbe（nvidia-smi CSV 与计算进程解析，Fail-Closed）

corsi/substrate/process/                 # 受管进程监督与范围观测底层
├── process_scope.py                         # 归属登记、关闭接纳、平台观测与两次空观测证明
└── supervision.py                           # 原生 Agent 异步子进程监督

corsi/kernel/execution/                  # 内核执行调度衔接
├── supervisor.py                            # 请求身份、ProcessExecutor 及收尾证据
└── worker_events.py                         # 受管 Worker 的事件交接

corsi/adapters/target/cannbench/client.py         # CANNBench 适配器本地自包含 detached_ssh 执行与断联恢复
```

| 责任层级 | 所属位置 | 核心职责与禁区 |
| --- | --- | --- |
| 通用调度与租约底座（域 A） | `corsi/substrate/leasing/` | 管理 `domain`/`resource_id`/`affinity_group`/`lease_generation`、野生进程避让和 `Draining -> VerifyingRelease -> Quarantined` 状态机；**严禁硬编码任何硬件命令**。 |
| 共享硬件探针适配 | `corsi/adapters/shared/resource_probes/` | 实现 `ResourceProbe` SPI，把 `npu-smi`/`nvidia-smi` 输出解析成标准 `ResourceSnapshot`（区分 `adopted`/`foreign`），探针失败一律抛 `ProbeError`（Fail-Closed）。 |
| Benchmark 领域选卡策略 | `corsi/adapters/benchmark/cannbench/` | 声明 `ResourceRequest`、配置 `devices`/`query_timeout` 与亲和组 `affinity_group`，通过 `leased_device_config` 上下文领卡与核验释放；不自建无锁选卡状态。 |
| 沙箱容器运行时（域 B） | `corsi/substrate/sandbox/broker.py` | **无状态容器/网络/网关创建与销毁核验封装**；调度态与 Fencing 账本由 `SqliteLedger` + `Coordinator` 持有，避免双台账冲突。 |

## 2. 凭据安全红线与受管执行收敛

执行控制与物理生命周期收敛在 `ProcessExecutor`、`ExecutionDriver` SPI 与适配器自包含执行路径中，不再维护多余的通用远端守护进程或重复驱动包装：

1. **凭据留宿主机（单一净化入口）**：子进程环境变量清洗与宿主机密钥剥离统一由 [ExecEnvPolicy](../../../../corsi/substrate/storage/policy_guard.py) 实施，各执行驱动不重复维护脱敏黑名单。
2. **域 A 与域 B 映射契约**：`ExecutionDriver` + `TaskPhase` + `scheduling.sqlite3`（域 A）掌管多后端细腰与唯一持久调度账本；`SandboxBackend` + `ExecutionRecord`/`ExecutionState`（域 B）仅负责无状态沙箱实例内部生命周期，嵌套于域 A 的 `Acquiring -> Running -> Teardown` 中并经后续 `SandboxExecutionDriver` 桥接，不另建第二份持久调度台账。
3. **CANNBench 自包含远端脱离执行**：`corsi/adapters/target/cannbench/client.py` 中的 `dispatch_detached` 仅通过短 SSH 命令在独立 `runner` 目录（与 `project`、`reports` 平级）拉起 `/bin/bash` 与 `start_new_session=True` 脱离会话的 runner，按 `pgid` 终止整个进程组并执行 Fail-Closed 空组验证，仅回传 `stdout.log`/`stderr.log`，`verify_clean == False` 或 `returncode is None` 一律按 `_remote_uncertain` 阻断。
4. **`Coordinator` 与 `ProcessExecutor` 衔接**：`Coordinator` 按四阶段与双时钟驱动 `ExecutionRequest`，`ProcessExecutor` 负责本地受管进程与范围关闭证据。

## 3. 资源租约与收尾核验流程

```mermaid
flowchart TD
    A[ResourceProbe.inspect 实测硬件真值] -->|探针失败/超时| B[Fail-Closed 抛 ProbeError]
    A -->|成功| C[剔除 reserved / quarantined / foreign / adopted]
    C --> D{满足数量与 affinity_group?}
    D -->|物理总量永不可满足| E[立即 InfeasibleRequestError 不入队]
    D -->|暂被其他受管租约占用| F[ResourceBusyError 等 resource_lease_busy]
    D -->|满足| G[BEGIN IMMEDIATE 写 leased, lease_generation += 1]
    G --> H[Running 执行与心跳 renew]
    H --> I[Draining: 阶梯排空进程组]
    I --> J[VerifyingRelease: 轮询 probe.verify_released]
    J -->|进程消失且占用归零| K[SQLite 销账释放租约]
    J -->|超 teardown_timeout 仍残留| L[标 Quarantined 隔离该资源并告警]
```

1. **野生进程只避让不强杀**：`classify_wild_pids` 将非受管 PID 按 UID 分为 `adopted_occupied`（同用户）与 `foreign_occupied`（他用户），租约器严格避让这些设备，绝不向野生进程发送信号；SSH 远端探针通过远端 `ps` 查询 UID，绝不探测本地 `/proc`。
2. **两级清场证据**：本地执行依赖 [process_scope.py](../../../../corsi/substrate/process/process_scope.py) 的两次完整空观测（[独立收尾窗口 N](../../notes/N-20261118-independent-cleanup-windows.md)），容器执行依赖沙箱销毁确认，远端 CANNBench 执行依赖 `/proc` / `libproc` / `ps` 的两次空进程组观测（探针失败一律 `clean=False`）。

## 4. 行为契约、验证与来源署名

- [受管执行规约](../../specs/S-10-managed-execution.md) · [Broker 生命周期](../../specs/S-31-broker-lifecycle.md)
- 覆盖用例：[资源租约单测](../../../../tests/unit_tests/substrate/leasing/test_resource_lease_manager.py) · [SQLite 账本单测](../../../../tests/unit_tests/substrate/leasing/test_sqlite_ledger.py) · [进程监督单测](../../../../tests/unit_tests/kernel/test_execution.py) · [CANNBench 设备租约与脱离执行单测](../../../../tests/unit_tests/adapters/benchmark/cannbench/test_device_selection.py)

本设计主来源作者为 zhangzhongteng（zhangzhongteng1@huawei.com），收尾观测窗口源自 longyongliu（longyongliu@huawei.com），历史 git blob 见 frontmatter `sources`。
