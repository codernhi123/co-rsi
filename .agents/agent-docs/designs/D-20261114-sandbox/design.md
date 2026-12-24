---
id: D-20261114-sandbox
type: D
title: 沙箱与 Broker 设计
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- sandbox
files:
- corsi/substrate/sandbox/__init__.py
- corsi/harness/transport/acp.py
- corsi/substrate/sandbox/client.py
- corsi/substrate/sandbox/errors.py
- corsi/harness/runtime/protocol.py
- corsi/substrate/sandbox/payload.py
- corsi/substrate/sandbox/backends/__init__.py
- corsi/substrate/sandbox/backends/protocol.py
- corsi/substrate/sandbox/backends/registry.py
- corsi/substrate/sandbox/backends/docker_backend.py
- corsi/substrate/sandbox/backends/bwrap_linux.py
- corsi/substrate/sandbox/backends/seatbelt_darwin.py
- corsi/substrate/sandbox/backends/posix_light.py
- corsi/substrate/sandbox/backends/remote_broker.py
- corsi/substrate/sandbox/control/ledger.py
- corsi/substrate/sandbox/control/mailbox.py
- corsi/substrate/sandbox/control/runner.py
- corsi/substrate/sandbox/control/session.py
- corsi/substrate/sandbox/egress/guard.py
- corsi/substrate/sandbox/egress/metering.py
- corsi/substrate/sandbox/egress/proxy.py
- corsi/substrate/sandbox/egress/transport.py
- corsi/substrate/sandbox/egress/vault.py
- corsi/substrate/sandbox/terminal_session.py
- corsi/substrate/sandbox/service_network.py
- corsi/substrate/telemetry/observation_stream.py
- corsi/application/sandbox_environment.py
sources:
- id: D-20261114-1532-corsi-sandbox
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 82889ef1e531fca877b8ebbb8bf6db149f85dc04
- id: F_20261114_1737_broker-sandbox
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: d0df2b6f1de3cd661a084752de3728d2f366582e
- id: F_20261119_2049_responses-sdk-transport
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: 92ef2ea2d01e4d03195b29a0118477e64e7ad9fa
- id: B_20261116_1431_interrupted-sandbox-usage
  author: zhangzhongteng
  author_email: zhangzhongteng1@huawei.com
  git_blob: a2782849ca56c8af79c34d37313beb7c5686131f
---

# 沙箱与 Broker 设计

沙箱接收一个具有固定执行身份与截止时间的载荷，按显式执行档位完成环境准备与受限执行，交回有界结果、清理证明与模型审计；业务是否成功、是否重试及候选是否晋升仍由调用方决定。例如 Harness 或评估器调用 `execute(request)` 时，请求在当前主链按 `process`、`restricted`（基于共享 `PosixLightSandboxBase` 的 Linux `bwrap + seccomp` 或 macOS Seatbelt；其中 `no-network` 跨平台可用，`egress-gateway` 仅在支持内核级出口强制的后端开放，当前为 macOS Seatbelt，Linux `bwrap` 显式拒绝并交由 `container` 档位承担受控出网）或 `container`（`Broker` 与 `DockerSandboxBackend` 共用 `verify_docker_runtime`/`build_hardened_host_config` 与归档上传、强杀及删除确认原语，支持默认 `runtime="runc"` 与显式 `runtime="runsc"` 防回退）分派；同时 `LiteAgent` shell 工具在启用 `persistent_shell=True` 时经 `PersistentShell` 维持持久工作区与双看门狗。

## 职责与代码组织

本模块维护执行档位分派、容器与轻量沙箱后端协议、Broker 有限控制生命周期、可信产物挂载、反 CVE 出口代理、持久终端会话与索引事件日志。调用方负责业务语义与恢复资格，执行监督器负责本地进程结束证明，计量模块负责把网关审计折算为正式费用账单。

```text
corsi/substrate/sandbox/
├── __init__.py              # process / restricted / container / managed 显式分派入口
├── errors.py                # SandboxError / SandboxUnavailableError（切断控制面对 client 依赖）
├── backends/
│   ├── __init__.py          # resolve_backend / create_backend（委托 BackendRegistry）
│   ├── registry.py          # BackendRegistry 与隔离等级映射
│   ├── protocol.py          # SandboxBackend、SandboxSpec、ExecutionState、cpu_quota_env
│   ├── posix_light.py       # bwrap/seatbelt 共享工作区、tar 交接、pgid 强杀与事件记录基类
│   ├── docker_backend.py    # Docker Engine API 异步后端与共享 runsc/HostConfig/404 原语
│   ├── bwrap_linux.py       # Linux bubblewrap + seccomp 策略与探针（os_light）
│   ├── seatbelt_darwin.py   # macOS /usr/bin/sandbox-exec SBPL 策略与探针（os_light）
│   └── remote_broker.py     # 将远端 Broker 收敛为可选 SandboxBackend
├── control/
│   ├── ledger.py            # SQLite WAL ExecutionLedger 状态机与独立 audit_saved
│   ├── mailbox.py           # 通用有界 HostMailbox（二期容器侧传输通道按需扩展）
│   ├── runner.py            # SandboxRunner 控制面编排与 AgentRuntimeSpec
│   └── session.py           # ManagedSandboxSession ContextVar 共享会话状态
├── egress/
│   ├── guard.py             # 四元组 SecretBinding、IMDS/私网阻断、30x 剥离与复用 log_redaction
│   ├── transport.py         # DNS-pinned HTTPS 与 CONNECT 隧道共享转发内核
│   ├── metering.py          # EgressLease / MeteringReceipt 与 JSON/SSE token 提取
│   ├── proxy.py             # 受控 HTTP(S) 代理服务端（复用 guard/transport）
│   └── vault.py             # 多租户 EgressVaultServer（Lease 隔离、配额与审计）
├── terminal_session.py      # 独立 tmux socket 与硬超时/无输出双看门狗
├── broker.py                # HMAC 执行身份、Docker 资源归属（复用 docker_backend 原语）、产物回收
├── experiment_broker.py     # (位于 corsi/adapters/shared/) Harness 策略、受信产物挂载、流结算与模型角色网关
├── client.py                # BrokerClient HTTP 控制面、sandbox-scopes 登记与对账恢复
├── payload.py               # 全仓唯一权威相对路径、tar 打包与 sanitize_copy_out_tar 清洗原语
├── options.py               # Broker 请求校验与部署配置
├── process.py               # 可信本地进程包装（无文件/网络隔离）
├── local_broker.py          # 本机自动 Broker 服务与凭据准备（仅支持 Linux/macOS/WSL2，拒纯原生 Windows）
├── service.py               # Broker HTTP 控制服务端协议与到期产物清理
├── service_network.py       # 受信附加服务网络路由（集成 egress/guard IMDS/RFC1918 校验）
└── gateways/                # Chat / Responses / Messages 容器内模型网关
```

入口见 [execute](../../../../corsi/substrate/sandbox/__init__.py)、[resolve_backend](../../../../corsi/substrate/sandbox/backends/__init__.py)、[ACP 传输](../../../../corsi/harness/transport/acp.py)、[BrokerClient](../../../../corsi/substrate/sandbox/client.py)（旧版 `corsi/substrate/sandbox/broker.py` 与 `corsi/adapters/shared/experiment_broker.py` 已随统一 ACP 架构退役）。本地进程监督的结束判据归 [S-10](../../specs/S-10-managed-execution.md)。

| 组成部分 | 负责的行为 | 交接对象与内容 | 代码入口 |
| --- | --- | --- | --- |
| 执行入口分派 | 校验基础请求并按 `profile` 显式路由，禁止隐式降级 | 交给 `process.py`、`resolve_backend("os_light")` 或 `BrokerClient` | [__init__.py](../../../../corsi/substrate/sandbox/__init__.py) |
| 隔离后端与协议 | `SandboxBackend` 异步接口、`ExecutionRecord` 状态机与 `copy_out` 清洗 | 向评估/执行层返回 `ExecResult`、纯净 tar 与 `cleanup_confirmed`；实例态嵌套于域 A `ExecutionDriver` / `scheduling.sqlite3` 之下，不维护第二套调度账本 | [protocol.py](../../../../corsi/substrate/sandbox/backends/protocol.py) |
| 容器沙箱（已退役旧 Broker） | 旧版 `broker.py` 已退役；当前经统一 ACP 传输与 `SandboxBackend`（`os_light` / `docker`）调度并核验隔离级别与产物回收 | 向客户端返回资源视图、日志审计与产物；通过 `mcp_relay` 保持零 corsi 依赖 | [sandbox_agent.py](../../../../corsi/adapters/target/sandbox_agent.py) · [acp.py](../../../../corsi/harness/transport/acp.py) |
| 运行时生命周期（已退役旧 Experiment Broker） | 旧版 `experiment_broker.py` 已退役；当前由 `RuntimeProvider` 管理 Harness 进程/容器生命周期，经统一 Target 适配执行 | 承接统一 ACP 请求与沙箱隔离配置 | [runtime/protocol.py](../../../../corsi/harness/runtime/protocol.py) · [agent.py](../../../../corsi/adapters/target/agent.py) |
| 客户端与对账 | `create` 前写 `sandbox-scopes` 回执、有限重发幂等操作及 Worker 退出后对账 | 向执行监督与计量交回结果、`cleanup_confirmed` 与 `audit_saved` | [client.py](../../../../corsi/substrate/sandbox/client.py) |
| 防 CVE 出口代理与守卫 | 校验四元组 `SecretBinding`、阻断 IMDS/私网、剥离跨源重定向凭据并复用 `log_redaction` 反向脱敏 | 在受控出口代理与 `service_network` 路由装配阶段实施防逃逸检查 | [guard.py](../../../../corsi/substrate/sandbox/egress/guard.py) · [proxy.py](../../../../corsi/substrate/sandbox/egress/proxy.py) |
| 持久终端与索引观测 | 独立 tmux 会话跨命令保持 cwd/env、`os.setsid` 进程组强杀；复用 `ObservationStream` SQLite 索引 | 向运行方返回 `ExecResult` 与可重建的 `events.jsonl` | [terminal_session.py](../../../../corsi/substrate/sandbox/terminal_session.py) · [observation_stream.py](../../../../corsi/substrate/telemetry/observation_stream.py) |
| 相邻模块 | Kernel/评估层决定业务阶段与重试；计量模块折算正式费用；Harness 仅提供受信回调；运行入口准备本地 Broker | 消费本模块保留的 `cleanup_confirmed`、审计快照与受限结果 | [S-05](../../specs/S-05-evaluation-engine.md) · [S-06](../../specs/S-06-call-metering.md) |

## 核心模型与事实归属

一次沙箱执行的身份、运行期状态、产物和用量分散在多个主体中，必须区分权威账本与可重建视图：

| 对象 | 身份与作用域 | 写入方 | 读取方 | 权威来源或派生依据 |
| --- | --- | --- | --- | --- |
| `SandboxSpec` | `(run_id, execution_id, role)` 不可变创建规格 | 调用方或 `_execute_restricted` | `SandboxBackend` | 冻结后的隔离级别、`network_mode`、资源上限与 `denied_paths` |
| `ExecutionRecord` | `(run_id, execution_id)` 持久账本状态机 | `Broker` / 后端控制器 | `BrokerClient`、恢复对账器 | `PREFLIGHT_CHECKING` 到 `CLEANUP_CONFIRMED` 的单向状态转移 |
| `runs/<sha256>.json` | `run_id` 级镜像与网关指纹 | `Broker._bind_run_policy` | `Broker.create` | 同 `run_id` 内禁止镜像 ID 或网关公开配置漂移 |
| `sandbox-scopes` 回执 | `sha256(run_id, execution_id)` 本地文件 | `BrokerClient.execute` | `ProcessExecutor` / `reconcile_scopes` | 记录所属 Broker 地址、`cleanup_confirmed` 与 `audit_saved` |
| 模型审计快照 | `corsi-gateway-audit.json` | 容器内网关 stdout + `Broker` | `BrokerClient`、计量模块 | 网关物理请求计数、角色拒绝明细与未知用量标记 |
| `SecretBinding` | `(secret_id, lower_fqdn, (scheme, port), inject_target)` | 受信网关装配层 | `EgressProxyServer` | 精确四元组匹配键，拒绝通配域名与未授权目标 |
| `ObservationStream` | 分段 `events-*.jsonl` 遥测流 | 沙箱后端、出口代理与运行服务 | `read_after` 流式消费者 | 单轨定长轮转追加与 `status.json` 丢弃计数，独立于正式 `archive.jsonl` |

`ExecutionRecord` 在 `backends/protocol.py` 中维护严格的状态迁移边界：`PREFLIGHT_CHECKING` 仅可进入 `FAILED_PREFLIGHT` 或 `PENDING_CREATE`；`PENDING_CREATE` 可进入 `CANCELLED_TOMBSTONE`（提前取消墓碑）、`RUNNING` 或 `DESTROYING`；`RUNNING` 经 `COLLECTING_ARTIFACTS`（可选）进入 `DESTROYING`，且只有确认无残留资源后才能迁移至 `CLEANUP_CONFIRMED` 并置位 `cleanup_confirmed=True`。所有隔离等级按 `ISOLATION_RANK` 严格定序：`os_light(1) < runc(2) < runsc(3) < microvm(4)`。

## 一次完整运行

### 1. 显式档位分派与生命周期交接

调用方在进入 `execute(request)` 时必须显式指定 `profile` 与固定 `deadline`（支持 `process`、`restricted` 与 `container`）。`restricted` 档位经 `resolve_backend("os_light")` 路由至当前平台的轻量后端（Linux 为 `BwrapLinuxBackend`，macOS 为 `SeatbeltDarwinBackend`，纯原生 Windows `win32` 直接抛出 `SandboxUnavailableError`）；`container` 档位经 `BrokerClient` 向服务端发起有限 HTTP 控制操作，并按需校验 `runtime="runc" | "runsc"`。无论哪条路径，都不允许在前置探针失败或运行时缺失时静默回退到更弱档位。

```mermaid
sequenceDiagram
    participant C as 调用方 / BrokerClient
    participant B as Broker 或 os_light 后端
    participant T as 受限工作区 / 容器与网关
    participant K as 执行监督与计量
    C->>C: 保存 sandbox-scopes 身份
    alt profile = restricted (os_light)
        C->>B: resolve_backend("os_light") + preflight("os_light")
        B->>B: 校验平台/bwrap/AppArmor 或 sandbox-exec 写越界探针
        C->>B: create(SandboxSpec) + copy_in(tar) + exec(argv)
        B->>T: cpu_quota_env 注入 + no-network 隔离执行
        C->>B: copy_out(result_paths) -> sanitize_copy_out_tar
        C->>B: destroy(handle_id) -> 确认进程组消亡与目录删除
    else profile = container (Broker)
        C->>B: create 固定请求（runtime="runc" | "runsc"）
        B->>B: 校验 runtime 可用性、镜像/网关许可与创建意图落盘
        B->>T: 创建 internal 网络、只读根网关与受限 Task（注入 cpu_quota_env）
        C->>B: start / wait
        T-->>B: 有界结果、执行产物前缀与网关审计
        C->>B: delete 原执行资源 -> cleanup_confirmed
        C->>B: logs 原执行审计 -> 保存 audit_saved
    end
    C-->>K: 结果、cleanup_confirmed 与审计事实
```

`cleanup_confirmed` 与 `audit_saved` 是两个独立完成点：客户端在异常或超时路径同样尝试销毁与回收；Worker 已确认停止后，监督器仅依据原 `sandbox-scopes` 回执补齐未完成的清理或审计读取，而不重新发起业务执行，也不能因为容器已删就推定模型用量已完成正式结算。

### 2. 轻量与容器隔离的具体机制

`BwrapLinuxBackend` 采用两阶段策略并附带网络模板：阶段 1 通过 `build_bwrap_argv` 执行只读根挂载（`--ro-bind / /`）、工作区可写挂载（`--bind`）、祖先目录锁定后用 `/dev/null` 掩膜 `denied_paths`、启用 `--unshare-user --unshare-pid`（离线模式追加 `--unshare-net`）以及 `--die-with-parent --new-session`；阶段 2 通过纯 Python `compile_seccomp_bpf` 为 `x86_64` / `aarch64` 生成经典 BPF 二进制并通过匿名管道 `--seccomp <fd>` 注入内核（锁定 `PR_SET_NO_NEW_PRIVS=1`、阻断 `socket(AF_UNIX)` 以弥补 Landlock 对 Unix 域套接字的盲区，同时阻断 `io_uring_setup/enter/register`、`ptrace`、`mount`、`umount2`）；`render_nftables_rules` 生成默认 `policy drop` 的出口表，阻断 53 端口 DNS 外泄、`AF_NETLINK`、RFC 1918 私网与云 IMDS `169.254.169.254`，仅放行环回代理端口。`preflight` 还会检查 `/proc/sys/kernel/apparmor_restrict_unprivileged_userns` 是否为 `1` 并执行只读挂载探针。

`SeatbeltDarwinBackend` 使用 `os.path.realpath` 规范化 `/var` 等 macOS 符号链接路径后，由 `build_sbpl_profile` 生成默认拒绝（`(deny default)`）的 SBPL 策略：仅开放系统目录、Python 解释器前缀与工作区读写，显式 `(deny file-write* ...)` 锁定 `denied_paths`，`no-network` 下全面 `(deny network*)`，`egress-gateway` 下仅允许访问环回代理端口。若宿主已处于外层 Seatbelt 沙箱内导致嵌套 `sandbox_apply` 返回 `Operation not permitted`，`preflight` 立即抛出 `SandboxUnavailableError`，绝不退化执行。

Experiment 从自己的目录回执绑定制品存储。数据准备器与本地 Broker 策略使用同一份运行绑定，受管执行器在创建时保存绑定，派发子进程时将它写入子进程环境。并发 Experiment 各自选择工作区目录，进入和退出运行都保留宿主进程原有的环境变量。

在容器与协议层，`cpu_quota_env(cpu_quota_cores)` 统一向 Task 环境注入 8 项并发对齐变量（`GOMAXPROCS`、`MAKEFLAGS`、`CMAKE_BUILD_PARALLEL_LEVEL`、`RAYON_NUM_THREADS`、`OMP_NUM_THREADS`、`UV_CONCURRENCY`、`OPENBLAS_NUM_THREADS`、`MKL_NUM_THREADS`），防止容器误按宿主机核数并发编译导致虚假 OOM。当 `Broker` 启用 `sandbox_hook=True` 或 `runtime="runsc"`（为 `/tmp/task`），以及 `DockerSandboxBackend` 启用 `isolation_level="runsc"`（为 `/tmp/workspace`）时，均统一为容器工作目录自动挂载匿名 Docker 卷并在销毁时通过 `?force=1&v=1` 连带回收，使 `ReadonlyRootfs=True` 下的启动前载荷上传与 gVisor 默认 `--overlay2=root:self` 下的 `copy_in`/`copy_out` 均保持原生 Docker `/archive` 一致语义。`Broker` 除默认 `runtime="runc"` 与显式 `runtime="runsc"` 外，还支持 `ExperimentBroker` 的受信 `task_mounts`（如 [Codex 产物传输](../../../../corsi/harness/codex/source/transport.py) 只读挂载校验后的构建产物）、外部 Target 的 `broker_requirements`（`CORSI_BROKER_MAX_CALLS` 默认上限 11）、共享额度与具名角色子额度（`role_budget_rejections` / `budget_exhausted`）、`worker_history_v1` 有界 mailbox（单次请求 ≤ 16 KiB、响应 ≤ 128 KiB）及 `execution_artifacts_v1`（每项默认保留 64 MiB、清理后保留 24 小时、单次分块 1 MiB）。

### 3. 防 CVE 出口代理、持久终端与统一观测流

`EgressProxyServer` 承担受控 HTTP(S) 出口与凭证注入隔离：所有上游主机名经 `normalize_fqdn` 小写归一化并剔除尾随点号，拒绝空主机、空格、`/`、`*` 及带 `userinfo@` 的 URL；请求到达及每次重定向前均校验 `is_blocked_egress_host` 与 DNS 解析结果（覆盖 IPv4-mapped IPv6 与环回/链路本地/ULA/RFC1918/4 个云 IMDS IP 及域名），防止 DNS 重绑定或 IP 字面量绕过；仅当 `(secret_id, lower_fqdn, (scheme, port), inject_target)` 精确命中 `SecretBinding` 时才注入凭据，否则返回 `403 ErrSecretLeak`；跨源 30x 重定向（最多 5 跳）自动剥离 `Authorization`、`Cookie`、`Proxy-Authorization` 与已注入 Header/Query 参数；响应头与响应体经 `redact_secrets` 对原始密钥及其长度 ≥ 8 的 URL/Base64/JSON 转义变体执行反向脱敏。

`TerminalSession` 在受管会话目录维护独立 tmux socket（超过 95 字节自动缩短至 `/tmp/ct_<sha256[:16]>.sock` 并保留符号链接映射），通过内嵌 `_runner.py` 在每次 `exec` 时先记录 `pgid` 再执行命令，并以 `EXIT` trap 同步 `post_cwd` 与 `post_env.json` 到 `apply.sh`，使跨调用的 `cd` / `export` / `unset` 持续生效；看门狗同时监控硬超时 `timeout_sec` 与输出无变化超时 `no_change_timeout_sec`，超时即向命令进程组发 `SIGKILL` 并轮询 `killpg(pgid, 0)` 确认全员消亡后返回 `exit_code=124`。沙箱执行与出口代理审计事件统一收敛至单轨 `ObservationStream`（`add()` + `flush()`），通过分段 `events-*.jsonl` 轮转存储并支持 `read_after` 游标读取。

## 失败、资源与恢复

| 窗口 | 处理机制 | 确认点与阻断条件 |
| --- | --- | --- |
| `create` 中断 | 状态仍为 `creating` 时抛 `BrokerUncertain` | 仅按自有标签与资源 ID 清理，禁止同身份重头重建 |
| 运行时/镜像/网关/载荷校验失败 | 立即中止并拒绝请求 | 不拉取镜像，绝不将 `runsc` 降级为 `runc` 或将 `restricted` 降级为 `process` |
| 提前取消或 `delete` 先于 `create` 到达 | 写入 `deleted` 清理墓碑（`CANCELLED_TOMBSTONE`） | 随后到达的同身份 `create` 不得启动任务，确认零模型调用 |
| 业务超时或取消 | 保留原固定 `deadline`，`TerminalSession`/轻量后端 `killpg` 强杀 | 必须确认进程组消亡与资源移除后才置 `cleanup_confirmed=True` |
| `cleanup` 成功但审计保存失败 | 复用原 `run_id` / `execution_id` 幂等补查 `logs` | 不重复执行业务调用；明确审计缺失则标记未知用量 |
| `Broker` 地址变化或资源归属不匹配 | 立即抛 `BrokerUncertain` 阻止恢复 | 禁止凭容器/网络名称猜测归属 |
| `copy_out` 归档越界或含链接 | `sanitize_copy_out_tar` 拒绝符号链接/硬链接/设备/`..`/嵌套 `.git` | 剥离 SUID/SGID 位并校验文件数（≤ 4096）与总字节（≤ 16 MiB） |

客户端仅对幂等操作（`wait`、`delete`、`logs`、`artifact`、`release_artifacts`、`worker_history`）在暂时 HTTP 状态（408/429/500/502/503/504）或连接异常下最多尝试 3 次（每次连接超时 15 秒）；`create`、`start` 与鉴权/载荷冲突绝不自动重发。`ExperimentBroker` 的 `corsi-stream-settlement-v1` 在 Task 结束后最多提供 30 秒有界结算窗口，仅回收已派发请求，不延长原回答 `deadline` 也不接收迟到答案。

传输模块分别限制解码后的普通文件与包含目录的 tar 条目。Broker 的选项模块校验产物声明和 Task 调用预算，从[内置 Broker 默认值](../../../../corsi/substrate/defaults/broker.yaml)加载部署默认值。外部 Broker 的 `sandbox` 配置和部署环境变量可以覆盖资源、产物字节上限和留存期。Broker 在创建时记录生效的产物额度和留存期，在清理确认后计算到期时刻。大文件下载使用固定的分块上限。

受管进程把产物写入 Run Archive，校验长度和摘要后原子发布。清单提交后确认释放 Broker 副本。进程退出时复用已有 sandbox-scope 回执恢复交接，控制端只向相同的受信归档补写。Broker 的容器和网络清理与产物留存分别确认，远端下载可在执行资源释放后继续。

## 关键选择与适用边界

当前仓内能力的集成状态必须严格区分**已接入主链**与**已实现待接主链/待目标环境验收**：

- **当前已接入主链**：`execute()` 已接入 `process`、`restricted`（经 `resolve_backend("os_light")` 与共享 `PosixLightSandboxBase` 的 `SeatbeltDarwinBackend` / `BwrapLinuxBackend`，且 `BwrapLinuxBackend` 支持纯 Python `compile_seccomp_bpf` + `--seccomp` 管道注入；`network_mode="egress-gateway"` 仅在具备内核级出口强制的后端即 macOS `SeatbeltDarwinBackend` 上接入 `EgressProxyServer`，`BwrapLinuxBackend` 对 `egress-gateway` 显式失败关闭并抛 `SandboxUnavailableError`，Linux 受控出网需走 `container` 档位，`render_nftables_rules` 当前作为规则模板生成器保留）与 `container`（`BrokerClient` + `Broker`）显式路由；`Broker` 与 `DockerSandboxBackend` 已共用 `verify_docker_runtime`、`build_hardened_host_config`、`cpu_quota_env` 及归档上传/强杀/删除确认原语（支持 `runtime="runc" | "runsc"` 且缺失 `runsc` 硬报错），并已全仓库清除纯原生 `win32` 遗留；`payload.py` 收敛为全仓唯一 `tar` 安全原语；`egress/guard.py` 已接入 `service_network.py` 的 `service_routes`（阻断 IMDS 与 RFC 1918）并复用 `log_redaction.py`；`LiteAgent` `shell` 工具与运行循环在 `persistent_shell=True` 下已接入 `PersistentShell`（封装 `TerminalSession`）；`ObservationStream` 单轨分段流已统一承接沙箱执行与出口代理审计事件；`ExperimentBroker` 与网关流结算、具名角色额度、`worker_history_v1` 与 `execution_artifacts_v1` 已在容器主链运行。
- **待目标环境验收 / 后续演进**：预装 gVisor 宿主机上的 Docker `runsc` 真实容器运行验收仍需独立硬件环境验证；Linux `BwrapLinuxBackend` 下特权 netns + `nftables` 真机 `egress-gateway` 强制以及 `ExperimentBroker` 容器内 LLM 网关与 `EgressProxyServer` 的进一步合并待后续按需演进。

| 选择 | 依据 | 代价 | 重新考虑条件 |
| --- | --- | --- | --- |
| 显式档位 + 禁止静默降级 | 避免因缺 `runsc`/`bwrap`/嵌套 Seatbelt 而误用宿主机 `process` 造成静默安全降级 | 宿主不满足隔离条件时直接报错中断 | 宿主机稳定提供完整隔离后端或接入受管 `microvm` 插件后仍保留显式选择 |
| 双后端协议 (`SandboxBackend`) 先独立演进再合并 `Broker` | 先用 `FakeEngine`/替身把 `ExecutionState`、`copy_out` 清洗与多平台接口对齐 | 短期存在 `Broker` 与 `DockerSandboxBackend` 两套 Docker 生命周期代码 | 完成 `Broker` 内部迁移至 `DockerSandboxBackend` 且回归测试全绿后统一入口 |
| `EgressProxyServer` 精确四元组绑定 + 反向脱敏 | 防止大小写/尾随点/重定向/编码回显导致模型密钥泄露至未授权域名 | 所有受控代理上游必须显式登记 `(secret_id, fqdn, scheme_port, target)` | 上游切换至 mTLS 零信任网关后可缩减应用层 Header 注入逻辑 |

信任边界说明：Docker Daemon、受信 Harness 的 `artifact_mounts` 回调及宿主机内核仍属于信任计算基（TCB）；`restricted` 与 `runc` 共享宿主机内核，不声称虚拟机级硬隔离。旧版 Broker 单元测试与 Docker 集成测试已随 Legacy Broker 退役；当前验证入口见 [载荷测试](../../../../tests/unit_tests/substrate/test_sandbox_payload.py)、[进程与受限档测试](../../../../tests/unit_tests/substrate/test_sandbox_process.py)、[后端协议测试](../../../../tests/unit_tests/substrate/sandbox/test_backends_protocol.py)、[Docker 后端测试](../../../../tests/unit_tests/substrate/sandbox/test_docker_backend.py)、[轻量后端测试](../../../../tests/unit_tests/substrate/sandbox/test_os_light_backends.py)、[出口护栏单测](../../../../tests/unit_tests/substrate/sandbox/test_egress_guard.py)、[出口代理重放测试](../../../../tests/system_tests/substrate/sandbox/test_egress_proxy_replay_e2e.py) 与 [轻量后端实机测试](../../../../tests/system_tests/substrate/sandbox/test_os_light_live.py)。

## 契约划分与关联

| 规约 | 独立约束的行为 | 使用方 |
| --- | --- | --- |
| [S-28 沙箱执行档位与载荷规约](../../specs/S-28-profiles-and-payloads.md) | 显式 `process`/`restricted`/`container` 分派、Broker `runtime="runc" \| "runsc"`、载荷清洗与出口代理绑定 | 评估层、Harness 适配器、沙箱后端 |
| [S-31 Broker 资源与审计生命周期规约](../../specs/S-31-broker-lifecycle.md) | HMAC 身份、`cleanup_confirmed` 与 `audit_saved` 双完成点、有限重试、流结算、角色额度与产物回收 | `BrokerClient`、执行监督、计量模块 |
| [S-10 受管执行规约](../../specs/S-10-managed-execution.md) | 本地进程范围登记、双空观测结束证明与 `sandbox-scopes` 退出对账 | `ProcessExecutor`、受管评估 |
| [S-06 调用计量规约](../../specs/S-06-call-metering.md) | 将网关审计账单与未知用量标记折算为正式费用账本 | 计量模块、Gate |

相邻复盘经验见 [独立收尾窗口 N](../../notes/N-20261118-independent-cleanup-windows.md)。

## V2 三边界清洁架构演进（`feat/sandbox-v2-clean-arch`）

为在不削弱安全底线的前提下适配任意社区 OCI 镜像、第三方 Agent CLI 与非容器轻量基础设施，沙箱在 `SandboxBackend` 之上收敛为三条正交边界，保持既有 `process`/`restricted`/`container` 主链向后兼容：

| 边界 | 模块 | 职责与演进要点 |
| --- | --- | --- |
| 控制面（Control Plane） | `corsi/substrate/sandbox/{errors.py,control/{admission.py,ledger.py,mailbox.py,runner.py,session.py}}` | 以独立 `errors.py`（`SandboxError` / `SandboxUnavailableError`）切断对旧 HTTP 客户端的反向依赖；提炼 `LedgerStore` 与 `LeaseProvider` 最小 SPI 协议供外部集中控制面替换（默认本地 SQLite WAL `ExecutionLedger` 保留 `CANCELLED_TOMBSTONE` 与 `audit_saved`）；新增 `AdmissionController` / `PlacementTicket` / `LocalDirectAdmission` 及 `corsi.sandbox_admissions` 懒注册，支持单次执行按票动态路由后端、`vault_endpoint` 与 `isolation_level`；通用 `HostMailbox` 取代硬编码 `worker_history`；`ManagedSandboxSession` 支持注入共享控制面并区分外部所有权释放边界。 |
| 统一出口凭证库（Egress Vault） | `corsi/substrate/sandbox/egress/{transport.py,metering.py,vault.py}` | 抽取共享 `egress/transport.py` 内核（DNS-pinned `_PinnedHTTPSConnection` 与 `CONNECT` 隧道中继），消除 `proxy.py` 与 `vault.py` 重复转发代码；`metering.py` 开放 `LeaseProvider` 协议，宿主机共享 `EgressVaultServer` 默认实现并支持 `endpoint` 与 `container_endpoint`（`host.docker.internal`），提供 Header/Query 凭据注入、OpenAI JSON/SSE 与 Anthropic Messages 计量、429 配额、响应脱敏及 `ObservationStream` 审计落盘。 |
| 可插拔后端（Pluggable Backends） | `corsi/substrate/sandbox/backends/{__init__.py,protocol.py,registry.py,docker_backend.py,bwrap_linux.py,seatbelt_darwin.py,remote_broker.py}` | 统一 7 方法核心协议 `SandboxBackend`（静态描述方法 `capabilities()`），可选高阶能力通过 `@runtime_checkable` 分层扩展：`SnapshotCapable`、`ImageBuildCapable` 与实时余量探测 `CapacityProbeCapable`（`probe_capacity() -> BackendCapacity`，已在 `DockerSandboxBackend` 提供 `/info` 参考实现）；统一由 `BackendRegistry`（`corsi.sandbox_backends`）懒发现，宿主机 `bind` 挂载由 `supports_host_bind_mounts` 门禁，`copy_in`/`copy_out` tar 字节流作为唯一必选数据通道。 |

对应配置与上层接入同步收敛两项边界：

1. **声明式配置与多后端 SPI 开放**：`corsi/application/sandbox_environment.py`、`corsi/application/experiment.py` 与 `corsi/application/experiment_run.py` 已接入顶层 `sandbox:` 配置校验（含 `admission`/`admission_options`、`options` 插件透传、`vault_bind_host`/`vault_advertised_endpoint`）与 `managed_sandbox_session`（`image_policy="audited"` 硬拒绝 `allow_loopback_model` / `dev_mount_source`），支持 Python `entry_points`（`corsi.sandbox_backends`、`corsi.sandbox_admissions`）懒发现及 `tests/support/sandbox_backend_contract.py` 外部后端与准入一键契约验收。
2. **二期正交 `sandbox_image` 契约与 Harbor 基准生态接入（`feat/harbor-clean`）**：彻底剔除外部 `harbor` 调度器与 `McpBridgeServer`，内核 `execution_spec` 扩展支持 `workspace={"kind": "sandbox_image"}` 与 `result={"kind": "sandbox_artifacts"}`，由公共 Stage A 运行器 `corsi/substrate/sandbox/target_runner.py`（仅引用 Layer 0 `corsi/contracts/evaluation_artifacts.py` 中的 `ArtifactEntry`/`ArtifactManifest`）支撑通用 `corsi/adapters/target/sandbox_agent.py`（`SandboxAgentTarget`）执行镜像内 Agent、Vault 计量、按票路由与 `sandbox_manifest`/`sandbox_bundle` 发布；`HarborBenchmark`（`corsi/adapters/benchmark/harbor/`）聚焦 `prepare`（`HarborTaskLoader` 静态安检 + `DockerCliImageBuilder` 冻结镜像 + `public_bundle` 发放）与离线 Stage B `grade()`（`HarborTaskRunner` 按后端能力选择 `SnapshotCapable` 快照离线克隆或 `TwoStageEvaluator` bundle 分离验分，并在终态后回收快照，不再依赖同容器 `in_place` 切网或专用 `HarborTarget`）。

## 来源与署名

原署名与原文 Git blob 保存在 frontmatter 的 `sources`；可用 `git show <git_blob>` 读取。历史验证不作为本次验证结果。

| 来源 | 原作者 | 原邮箱 |
| --- | --- | --- |
| `D-20261114-1532-corsi-sandbox` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261114_1737_broker-sandbox` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `F_20261119_2049_responses-sdk-transport` | zhangzhongteng | zhangzhongteng1@huawei.com |
| `B_20261116_1431_interrupted-sandbox-usage` | zhangzhongteng | zhangzhongteng1@huawei.com |
