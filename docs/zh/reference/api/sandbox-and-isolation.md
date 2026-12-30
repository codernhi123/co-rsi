# 沙箱与准入控制 SPI

本页收录 V2 三边界清洁沙箱的公开扩展协议与运行入口：`SandboxBackend`、`AdmissionController`、声明式环境解析及两阶段 Stage A 执行器。内部传输清洗与代理路由辅助函数不收录在此页。

## [corsi/substrate/sandbox/backends/protocol.py](../../../../corsi/substrate/sandbox/backends/protocol.py)

### SandboxBackend

由 `os_light`、`docker` 与远端/自定义插件共同实现的异步沙箱后端协议。

```python
class SandboxBackend(Protocol):
    def preflight(self, required_level: IsolationLevel) -> None: ...
    def capabilities(self) -> BackendCapabilities: ...
    def create(self, spec: SandboxSpec) -> str: ...
    def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None: ...
    def exec(self, handle_id: str, argv: Sequence[str], *, command_id: str, timeout_sec: float, no_change_timeout_sec: float | None = None) -> ExecResult: ...
    def copy_out(self, handle_id: str, paths: Sequence[str], *, allow_nested_git: bool = False) -> tuple[bytes, dict]: ...
    def destroy(self, handle_id: str) -> bool: ...
```

| 方法 | 说明 |
| --- | --- |
| `preflight(required_level)` | 校验运行时能否满足目标隔离等级；不达标抛出 `SandboxUnavailableError`，禁止静默降级 |
| `capabilities()` | 返回后端静态与探测能力描述符 `BackendCapabilities` |
| `create(spec)` | 按 `SandboxSpec` 创建隔离实例并返回 `handle_id` |
| `copy_in(handle_id, tar_stream, dest_dir)` | 向隔离实例注入 tar 工作区载荷 |
| `exec(handle_id, argv, ...)` | 在受限超时内执行命令并返回 `ExecResult` |
| `copy_out(handle_id, paths)` | 回收并清洗指定路径产物，拒绝路径穿越与非法链接 |
| `destroy(handle_id)` | 销毁实例并仅在确认清理后返回 `True` |

### SandboxSpec

传给 `SandboxBackend.create` 的资源与隔离规格。

```python
@dataclass
class SandboxSpec:
    run_id: str
    execution_id: str
    role: ExecutionRole
    isolation_level: IsolationLevel
    network_mode: NetworkMode
    cpu_quota_cores: float | None = None
    memory_limit_bytes: int | None = None
    pids_limit: int = 512
    allowed_domains: Sequence[str] = ()
    env_whitelist: Mapping[str, str] = ...
    denied_paths: Sequence[str] = ()
    proxy_port: int | None = None
    image: str | None = None
    mounts: Sequence[MountSpec] = ()
    egress_endpoint: str | None = None
    egress_token: str | None = None
    working_dir: str = "/tmp/workspace"
    result_paths: Sequence[str] = ()
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `run_id` / `execution_id` | `str` | 必填 | 关联运行与单次物理执行 ID |
| `role` | `ExecutionRole` | 必填 | `candidate`、`verifier` 或 `oracle` |
| `isolation_level` | `IsolationLevel` | 必填 | `os_light`、`runc`、`runsc` 或 `microvm` |
| `network_mode` | `NetworkMode` | 必填 | `no-network` 或 `egress-gateway` |
| `allowed_domains` | `Sequence[str]` | `()` | 允许经可信出口网关访问的域名白名单 |
| `egress_endpoint` / `egress_token` | `str \| None` | `None` | 出口网关地址与单次执行租约令牌（绝不注入上游 API 密钥） |

### BackendCapabilities

后端声明与探测到的隔离、网络与挂载能力。

```python
@dataclass(frozen=True)
class BackendCapabilities:
    backend_type: str
    isolation_level: IsolationLevel
    supports_offline_nic_removal: bool
    supports_cgroup_v2_memory_current: bool
    supports_snapshot_resume: bool
    supports_enforced_egress_gateway: bool = False
    supports_host_bind_mounts: bool = False
    vault_reachability: VaultReachability | None = None
```

### ExecResult

`SandboxBackend.exec` 返回的标准化执行结果。

```python
@dataclass(frozen=True)
class ExecResult:
    command_id: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    peak_memory_bytes: int | None
    timed_out: bool
```

### ExecutionRecord

宿主机账本中的持久化生命周期记录，支持单向状态推进。

```python
@dataclass
class ExecutionRecord:
    run_id: str
    execution_id: str
    role: ExecutionRole
    request_digest: str
    deadline_at: float
    cleanup_confirmed: bool = False
    state: ExecutionState = ExecutionState.PREFLIGHT_CHECKING
    backend_type: str = ""
    isolation_level: IsolationLevel = "runc"
    handle_id: str | None = None
    remote_instance_id: str | None = None
    idempotency_key: str | None = None
    run_scope: str | None = None
```

### ExecutionState

受管沙箱执行的单向状态枚举：`PREFLIGHT_CHECKING` → `FAILED_PREFLIGHT` / `PENDING_CREATE` → `CANCELLED_TOMBSTONE` / `RUNNING` → `COLLECTING_ARTIFACTS` → `DESTROYING` → `CLEANUP_CONFIRMED`。

### MountSpec

声明后端挂载条目（`bind` 或 `volume`，默认只读）。

```python
@dataclass(frozen=True)
class MountSpec:
    source: str
    target: str
    read_only: bool = True
    kind: Literal["bind", "volume"] = "bind"
```

## [corsi/substrate/sandbox/control/admission.py](../../../../corsi/substrate/sandbox/control/admission.py)

### AdmissionController

协调中心调度准入与按任务节点/后端路由的插件 SPI。

```python
class AdmissionController(Protocol):
    def acquire(self, spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket: ...
    def release(self, ticket: PlacementTicket) -> None: ...
```

| 方法 | 说明 |
| --- | --- |
| `acquire(spec, queue_timeout_sec=None)` | 申请执行槽位并返回一个 `PlacementTicket` |
| `release(ticket)` | 释放持有的准入票据 |

### PlacementTicket

准入控制器返回的放置决策与可选路由覆写。

```python
@dataclass(frozen=True)
class PlacementTicket:
    ticket_id: str
    backend: str | None = None
    backend_options: Mapping[str, Any] = ...
    isolation_level: IsolationLevel | None = None
    vault_endpoint: str | None = None
    node_id: str | None = None
    lease_expires_at: float | None = None
    metadata: Mapping[str, Any] = ...
```

### LocalDirectAdmission

零开销默认准入实现，直接透传至配置后端。

```python
class LocalDirectAdmission:
    @staticmethod
    def acquire(spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket: ...
    @staticmethod
    def release(ticket: PlacementTicket) -> None: ...
```

### register_admission

向全局注册表注册自定义 `AdmissionController` 工厂。

```python
def register_admission(name: str, factory: Callable[..., AdmissionController], *, overwrite: bool = False) -> None
```

| 名称 | 类型 | 默认 / 必填 | 说明 |
| --- | --- | --- | --- |
| `name` | `str` | 必填 | 注册名（供 YAML `sandbox.admission` 引用） |
| `factory` | `Callable[..., AdmissionController]` | 必填 | 构造控制器实例的工厂函数 |
| `overwrite` | `bool` | `False` | 是否允许覆盖同名注册 |

### create_admission

按注册名或 `module:Symbol` 导入路径实例化准入控制器。

```python
def create_admission(name_or_import_path: str, **kwargs: Any) -> AdmissionController
```

### registered_admissions

返回当前已注册的所有准入控制器名称集合。

```python
def registered_admissions() -> tuple[str, ...]
```

最小示例：

```python
from corsi.substrate.sandbox.control.admission import PlacementTicket, register_admission


class StaticNodeAdmission:
    async def acquire(self, spec, *, queue_timeout_sec=None):
        return PlacementTicket(ticket_id=f"t-{spec.execution_id}", node_id="gpu-01")

    async def release(self, ticket):
        return None


register_admission("static_node", StaticNodeAdmission, overwrite=True)
```

## [corsi/application/sandbox_environment.py](../../../../corsi/application/sandbox_environment.py)

### SandboxEnvironmentConfig

顶层 `sandbox:` YAML 块解析后的不可变配置对象。

```python
@dataclass(frozen=True)
class SandboxEnvironmentConfig:
    backend: str
    runtime: Literal["runc", "runsc", "os_light", "microvm"] | None
    isolation_level: IsolationLevel
    network: NetworkMode
    image_policy: ImagePolicy
    allow_loopback_model: bool
    dev_mount_source: bool
    source_root: str | None
    options: Mapping[str, Any]
    vault_bind_host: str | None
    vault_advertised_endpoint: str | None
    admission: str
    admission_options: Mapping[str, Any]
```

### resolve_sandbox_environment

解析并校验实验配置中的 `sandbox:` 原始字典。

```python
def resolve_sandbox_environment(raw_config: Mapping[str, Any] | None, *, source_root: str | Path | None = None) -> SandboxEnvironmentConfig
```

异常：包含未知键或非法隔离/网络组合时抛出 `ValueError`。

### managed_sandbox_session

创建托管沙箱会话上下文，自动装配账本、Egress Vault、准入控制器与后端生命周期。

```python
def managed_sandbox_session(config: SandboxEnvironmentConfig, *, ledger_path: str | Path, backend: SandboxBackend | None = None, backend_options: Mapping[str, Any] | None = None, vault_host: str | None = None, event_log: Any = None, mailbox: HostMailbox | None = None, admission: AdmissionController | None = None, ledger: LedgerStore | None = None, vault: LeaseProvider | None = None) -> Iterator[ManagedSandboxSession]
```

最小示例：

```python
from corsi.application.sandbox_environment import managed_sandbox_session, resolve_sandbox_environment

cfg = resolve_sandbox_environment({"backend": "os_light", "network": "no-network"})
with managed_sandbox_session(cfg, ledger_path="/tmp/sandbox-ledger.sqlite3") as session:
    backend = session.backend
```

## [corsi/substrate/sandbox/target_runner.py](../../../../corsi/substrate/sandbox/target_runner.py)

### SandboxStageAOptions

执行 Stage A 隔离任务的输入选项（含快照、任务文件、域名白名单、网关绑定与上游配置）。

```python
@dataclass(frozen=True)
class SandboxStageAOptions:
    run_id: str
    execution_id: str
    task_id: str
    image: str
    isolation_level: IsolationLevel = "runc"
    candidate_network_mode: NetworkMode = "no-network"
    handoff_mode: HandoffMode = "auto"
    max_calls: int = 11
    allow_loopback_upstream: bool = False
    wire_api: Literal["chat", "responses", "messages"] = "chat"
    provider: str = "openai-compatible"
    queue_timeout_sec: float | None = None
```

### SandboxStageAResult

Stage A 执行结束后产出的清单、产物包、计量回执与清理状态。

```python
@dataclass(frozen=True)
class SandboxStageAResult:
    manifest: ArtifactManifest
    bundle_tar: bytes | None
    exec_result: ExecResult
    metering_receipt: MeteringReceipt | None
    handoff_mode: ResolvedHandoffMode
    token_usage: dict[str, Any] | None
    cleanup_confirmed: bool
    oom_killed: bool
    timed_out: bool
    backend_type: str = ""
    node_id: str | None = None
    ticket_id: str | None = None
```

### run_sandbox_stage_a

在隔离沙箱中执行 Stage A 并生成带摘要的快照或产物包清单。

```python
def run_sandbox_stage_a(backend: SandboxBackend, options: SandboxStageAOptions, *, vault: LeaseProvider | None = None, ledger: LedgerStore | None = None, admission: AdmissionController | None = None, executor: Callable[[SandboxBackend, str, SandboxStageAOptions], Awaitable[ExecResult]] | None = None) -> SandboxStageAResult
```

### select_handoff_mode

根据后端能力在 `snapshot` 与 `bundle` 交接模式间无静默降级地进行选择。

```python
def select_handoff_mode(backend: SandboxBackend, requested: HandoffMode = "auto") -> ResolvedHandoffMode
```

相关原理与指南：[V2 三边界清洁沙箱架构](../../explanation/sandbox-architecture.md) · [配置沙箱后端与隔离网络](../../how-to/configure/sandbox.md)
