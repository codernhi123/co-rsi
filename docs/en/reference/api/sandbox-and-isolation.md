# Sandbox and admission control SPI

This reference documents the public extension SPIs and runners for Co-RSI's V2 three-boundary clean sandbox: `SandboxBackend`, `AdmissionController`, declarative environment resolution, and the Stage A runner. Internal transport sanitizers and proxy helpers are excluded.

## [corsi/substrate/sandbox/backends/protocol.py](../../../../corsi/substrate/sandbox/backends/protocol.py)

### SandboxBackend

Unified async sandbox backend protocol shared by `os_light`, `docker`, remote brokers, and custom plugins.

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

| Method | Description |
| --- | --- |
| `preflight(required_level)` | Verifies runtime meets `required_level`; raises `SandboxUnavailableError` instead of downgrading |
| `capabilities()` | Returns static and probed `BackendCapabilities` |
| `create(spec)` | Provisions an isolated instance and returns `handle_id` |
| `copy_in(handle_id, tar_stream, dest_dir)` | Copies a tar workspace payload into the instance |
| `exec(handle_id, argv, ...)` | Runs a bounded command and returns `ExecResult` |
| `copy_out(handle_id, paths)` | Extracts sanitized artifacts while rejecting path traversal and unsafe links |
| `destroy(handle_id)` | Tears down the instance and returns `True` only after cleanup is confirmed |

### SandboxSpec

Normalized resource and isolation spec passed to `SandboxBackend.create`.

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

### BackendCapabilities

Static and probed isolation, network, and mount capabilities advertised by a backend.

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

Normalized execution output returned by `SandboxBackend.exec`.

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

Monotonic lifecycle ledger record persisted on the host control plane.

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

Monotonic state enum: `PREFLIGHT_CHECKING` → `FAILED_PREFLIGHT` / `PENDING_CREATE` → `CANCELLED_TOMBSTONE` / `RUNNING` → `COLLECTING_ARTIFACTS` → `DESTROYING` → `CLEANUP_CONFIRMED`.

### MountSpec

Declarative `bind` or `volume` mount specification (read-only by default).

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

Plug-in SPI mediating scheduling admission and per-task backend or node routing.

```python
class AdmissionController(Protocol):
    def acquire(self, spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket: ...
    def release(self, ticket: PlacementTicket) -> None: ...
```

### PlacementTicket

Placement decision and optional routing overrides returned by `acquire`.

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

Default zero-overhead `AdmissionController` passing straight through to the configured backend.

```python
class LocalDirectAdmission:
    @staticmethod
    def acquire(spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket: ...
    @staticmethod
    def release(ticket: PlacementTicket) -> None: ...
```

### register_admission

Registers a custom `AdmissionController` factory into the global registry.

```python
def register_admission(name: str, factory: Callable[..., AdmissionController], *, overwrite: bool = False) -> None
```

### create_admission

Instantiates an admission controller by registered name or `module:Symbol` import path.

```python
def create_admission(name_or_import_path: str, **kwargs: Any) -> AdmissionController
```

### registered_admissions

Returns all registered admission controller names.

```python
def registered_admissions() -> tuple[str, ...]
```

Minimal example:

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

Immutable configuration parsed from the top-level `sandbox:` YAML block.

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

Validates and resolves a raw `sandbox:` mapping into `SandboxEnvironmentConfig`.

```python
def resolve_sandbox_environment(raw_config: Mapping[str, Any] | None, *, source_root: str | Path | None = None) -> SandboxEnvironmentConfig
```

Raises: `ValueError` on unknown keys or invalid isolation/network combinations.

### managed_sandbox_session

Context manager wiring ledger, Egress Vault, admission controller, and backend lifecycle.

```python
def managed_sandbox_session(config: SandboxEnvironmentConfig, *, ledger_path: str | Path, backend: SandboxBackend | None = None, backend_options: Mapping[str, Any] | None = None, vault_host: str | None = None, event_log: Any = None, mailbox: HostMailbox | None = None, admission: AdmissionController | None = None, ledger: LedgerStore | None = None, vault: LeaseProvider | None = None) -> Iterator[ManagedSandboxSession]
```

Minimal example:

```python
from corsi.application.sandbox_environment import managed_sandbox_session, resolve_sandbox_environment

cfg = resolve_sandbox_environment({"backend": "os_light", "network": "no-network"})
with managed_sandbox_session(cfg, ledger_path="/tmp/sandbox-ledger.sqlite3") as session:
    backend = session.backend
```

## [corsi/substrate/sandbox/target_runner.py](../../../../corsi/substrate/sandbox/target_runner.py)

### SandboxStageAOptions

Inputs controlling one Stage A isolated sandbox execution.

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

Digest-verified manifest, bundle, metering receipt, and cleanup status returned by Stage A.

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

Runs Stage A inside isolation and seals a snapshot or bundle manifest.

```python
def run_sandbox_stage_a(backend: SandboxBackend, options: SandboxStageAOptions, *, vault: LeaseProvider | None = None, ledger: LedgerStore | None = None, admission: AdmissionController | None = None, executor: Callable[[SandboxBackend, str, SandboxStageAOptions], Awaitable[ExecResult]] | None = None) -> SandboxStageAResult
```

### select_handoff_mode

Selects `snapshot` or `bundle` handoff mode according to backend capabilities without silent downgrade.

```python
def select_handoff_mode(backend: SandboxBackend, requested: HandoffMode = "auto") -> ResolvedHandoffMode
```

Related docs: [V2 three-boundary clean sandbox architecture](../../explanation/sandbox-architecture.md) · [Configure sandbox backends and isolation](../../how-to/configure/sandbox.md)
