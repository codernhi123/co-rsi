---
id: S-28-profiles-and-payloads
type: S
title: 沙箱执行档位与载荷规约
author: zhangzhongteng
author_email: zhangzhongteng1@huawei.com
modules:
- sandbox
files:
- src/corsi/substrate/sandbox/__init__.py
- src/corsi/substrate/sandbox/broker.py
- src/corsi/substrate/sandbox/client.py
- src/corsi/substrate/sandbox/experiment_broker.py
- src/corsi/substrate/sandbox/payload.py
- src/corsi/substrate/sandbox/backends/__init__.py
- src/corsi/substrate/sandbox/backends/protocol.py
- src/corsi/substrate/sandbox/backends/docker_backend.py
- src/corsi/substrate/sandbox/backends/bwrap_linux.py
- src/corsi/substrate/sandbox/backends/posix_light.py
- src/corsi/substrate/sandbox/backends/seatbelt_darwin.py
- src/corsi/substrate/sandbox/egress/guard.py
- src/corsi/substrate/sandbox/egress/proxy.py
- src/corsi/substrate/sandbox/terminal_session.py
- src/corsi/substrate/sandbox/service_network.py
- src/corsi/substrate/telemetry/observation_stream.py
---

# 沙箱执行档位与载荷规约

本规约从原 [S-10](S-10-managed-execution.md)承接沙箱档位、公开载荷与权限边界，保持原作者。机制见 [D](../designs/D-20261114-sandbox/design.md)，资源状态见 [S-31](S-31-broker-lifecycle.md)。

## 1. 显式执行入口

`corsi.substrate.sandbox.execute(request, *, directory=None, client=None, cancelled=...)` 按 `request["profile"]` 显式分派；禁止在档位或隔离后端不可用时静默回退至更弱档位。

| 档位 | 行为 | 保证边界 |
| --- | --- | --- |
| `process` | 要求显式 `directory` 证据目录，校验身份、`deadline`、`argv`、`files` 与 `result_paths` 后调用本地包装 | 可信执行与生命周期管理，不提供文件或网络安全隔离 |
| `restricted` | 支持 `network_mode="no-network"`（默认），以及在具备内核级出口强制（`supports_enforced_egress_gateway=True`）的后端上以显式域名白名单/凭据绑定启用 `network_mode="egress-gateway"`（经 `EgressProxyServer` 出口隔离）；经 `resolve_backend("os_light")` 派发，依次执行 `preflight`、`create`、`copy_in`、`exec`、`copy_out` 清洗与 `destroy` | Linux `bwrap + seccomp`（纯 Python cBPF 管道注入，当前仅允许 `no-network`，`egress-gateway` 直接抛 `SandboxUnavailableError` 交由 `container` 档位承载）/ macOS Seatbelt (`/usr/bin/sandbox-exec`，支持内核级 `no-network` 与 `egress-gateway`)；纯原生 Windows (`win32`) 或探针失败抛 `SandboxUnavailableError`（`SandboxError` 子类），绝不回退 `process` |
| `container` | 使用显式 `BrokerClient` 或环境指定的 Broker 执行；支持默认 `runtime="runc"` 与显式 `runtime="runsc"` | 按受信镜像、网关及有限载荷执行；Docker、Broker 与宿主内核属于信任基础 |
| 非法档位或缺少 `process` 目录 | 抛出 `ValueError` | 不启动替代档位 |

在统一隔离后端协议（`SandboxBackend`）中，隔离级别严格按 `ISOLATION_RANK` 排序：`os_light(1) < runc(2) < runsc(3) < microvm(4)`；`microvm` 保留为可选外部插件槽位，未注册时必须失败而不得静默降级。

## 2. Container 请求、隔离后端与载荷

Broker `validate_request` 接收固定必需字段 `run_id`、`execution_id`、`task_id`、`profile`、`deadline`、`image`、`argv`、`files`、`result_paths`、`gateway_ref`，以及受控可选字段（包含 `runtime="runc" | "runsc"`、`container_resources`、`model_request_timeout`、`model_roles`、`execution_artifacts`、`worker_history`、`max_artifact_bytes`、`max_calls`）。多余字段直接拒绝；`deadline` 必须有限且创建前尚未到期；镜像与网关必须在受信许可中。声明 `runtime="runsc"` 时，Broker 与 `DockerSandboxBackend` 均须校验 Docker Engine `/info` 的 `Runtimes` 中存在 `runsc`，缺失时抛出 `SandboxUnavailableError`，严禁静默回退 `runc`。

容器与轻量后端创建 Task 时，必须经 `cpu_quota_env(cpu_quota_cores)` 注入 8 项并发对齐环境变量（`GOMAXPROCS`、`MAKEFLAGS`、`CMAKE_BUILD_PARALLEL_LEVEL`、`RAYON_NUM_THREADS`、`OMP_NUM_THREADS`、`UV_CONCURRENCY`、`OPENBLAS_NUM_THREADS`、`MKL_NUM_THREADS`），防止容器内构建/运行时按宿主全部核心并发导致虚假 OOM。

| 条款 | 约束 | 核验点 |
| --- | --- | --- |
| SB-P1 | 不接受任意 HostConfig、`privileged`、`host` 网络或用户任意宿主挂载字段 | [validate_request](../../../src/corsi/substrate/sandbox/broker.py) |
| SB-P2 | 载荷与结果路径须满足相对路径、普通文件、文件数（≤ 4096）与字节上限（≤ 16 MiB）；`copy_out` 统一经 `payload.sanitize_copy_out_tar` 拒绝符号链接、硬链接、设备文件、路径穿越与嵌套 `.git`/`.gitmodules`，并剥离 SUID/SGID 位 | [payload.py](../../../src/corsi/substrate/sandbox/payload.py) |
| SB-P3 | 任务不持有 Docker socket 或真实模型 Key，任务可写层按执行隔离 | Broker / `DockerSandboxBackend` 创建的 `HostConfig` |
| SB-P4 | `ExperimentBroker` 的额外挂载只能由注册 Harness 的受信产物回调生成 | [experiment_broker.py](../../../src/corsi/substrate/sandbox/experiment_broker.py) 与 [注册项](../../../src/corsi/agents/registry.py) |
| SB-P5 | `ExecutionRecord` 严格按 `PREFLIGHT_CHECKING -> PENDING_CREATE -> RUNNING -> COLLECTING_ARTIFACTS -> DESTROYING -> CLEANUP_CONFIRMED` 状态机迁移，仅在确认无残留进程/容器后置 `cleanup_confirmed=True` | [protocol.py](../../../src/corsi/substrate/sandbox/backends/protocol.py) |

SB-P4 不开放用户任意挂载；例如 [Codex 传输](../../../src/corsi/agents/codex/source/transport.py)校验产物后交付只读挂载。旧 S-10 的“全部 Task 零挂载”不能覆盖这一已存在的受信路径。

内联文件映射最多包含 4096 个普通文件，解码后总量最多 16 MiB。结果 tar 的逻辑条目最多 8193 个，普通文件仍按同一文件数和字节上限校验。目录条目只计入 tar 条目数。每份结果归属于请求指定的单个路径名，可以是独立普通文件或目录树。重复路径及普通文件拥有后代的结构均会被拒绝。执行产物的大文件留存和分块下载沿用 [S-31](S-31-broker-lifecycle.md#执行产物) 的独立额度。

## 3. 网络、网关与用量

Task 网络由 Broker 建立（容器内部网络或 `no-network`）；`restricted` 档位仅支持 `network_mode="no-network"`。模型请求通过受信配置选择的网关或受控代理发送；不得由候选选择任意上游、服务脚本或凭据。网关使用只读根文件系统及专用可写审计位置，通过有界日志交付审计快照。Experiment 的额外服务出口来自受信配置，不授予任意公网访问。

### 防 CVE 出口代理与服务路由守卫

集中维护于 [guard.py](../../../src/corsi/substrate/sandbox/egress/guard.py) 并被 [proxy.py](../../../src/corsi/substrate/sandbox/egress/proxy.py) 与 [service_network.py](../../../src/corsi/substrate/sandbox/service_network.py) 共同执行的防 CVE 出口契约：

1. **四元组精确凭证绑定**：`SecretBinding` 键为 `(secret_id, lower_fqdn, (scheme, port), inject_target)`；主机名经 `normalize_fqdn` 小写归一化并去掉尾随点，禁止 `*` 通配符、`userinfo@` 与空白字符，未精确命中即拒绝并返回 `403 ErrSecretLeak`。
2. **IMDS 与私网阻断**：请求与每次重定向的 DNS 解析结果均须通过 `is_blocked_egress_host` 与 `_resolve_and_verify_ip`，阻断 RFC 1918 私网、链路本地、IPv6 ULA、IPv4-mapped IPv6 绕过、未指定/多播地址以及云厂商元数据地址（`169.254.169.254`、`169.254.170.2`、`100.100.100.100`、`fd00:ec2::254` 与 `metadata.google.internal` 等）；配合 `render_nftables_egress_rules` 在内核网络层默认丢弃 53 端口 DNS 与内网出口。
3. **跨源重定向剥离与反向脱敏**：30x 重定向超过 `max_redirects` 立即报错；一旦目标 origin `(scheme, norm_host, port)` 偏离初始请求 origin，立即剥离 `Authorization`、`Cookie`、`Proxy-Authorization` 与已注入凭据；响应头与响应体经 `redact_secrets` 擦除真实密钥及长度 ≥ 8 的 URL/Base64/JSON 编码变体。

`max_calls` 限制实际请求次数，与 Token/费用预算分开。缺失 usage 保留未知，不补造零账单；Target 对结果的用量要求仍可独立使评分失败。正式计量与预算见 [S-06](S-06-call-metering.md)。网关不可用或鉴权失败时不向任务注入真实 Key，不回落到直接模型访问。

## 4. 验证入口

- [载荷测试](../../../tests/unit_tests/substrate/test_sandbox_payload.py)：路径、归档与大小上限。
- [进程与受限档测试](../../../tests/unit_tests/substrate/test_sandbox_process.py)：`process` 复用与 `restricted` 无回退（含 macOS Seatbelt 端到端及纯原生 `win32` 拒绝）。
- [Broker 测试](../../../tests/unit_tests/substrate/test_sandbox_broker.py) 与 [Broker V1 扩展测试](../../../tests/unit_tests/substrate/sandbox/test_broker_v1_extensions.py)：权限字段、身份、`runtime="runsc"` 防回退及 `cpu_quota_env`。
- [后端协议测试](../../../tests/unit_tests/substrate/sandbox/test_backends_protocol.py)、[Docker 后端测试](../../../tests/unit_tests/substrate/sandbox/test_docker_backend.py) 与 [轻量后端测试](../../../tests/unit_tests/substrate/sandbox/test_os_light_backends.py)：`ExecutionState` 状态机、`sanitize_copy_out_tar`、`DockerSandboxBackend`、`BwrapLinuxBackend` 与 `SeatbeltDarwinBackend` 单机契约。
- [出口护栏单测](../../../tests/unit_tests/substrate/sandbox/test_egress_guard.py)、[出口代理重放测试](../../../tests/system_tests/substrate/sandbox/test_egress_proxy_replay_e2e.py) 与 [轻量后端实机测试](../../../tests/system_tests/substrate/sandbox/test_os_light_live.py)：四元组凭证隔离、双看门狗、`service_routes` IMDS/私网阻断与统一分段观测流。
- [Docker 集成测试](../../../tests/system_tests/substrate/sandbox/test_sandbox_docker.py)：真实容器网络、挂载和凭据隔离验收（测试替身不能证明 Linux/Docker 宿主隔离强度）。
