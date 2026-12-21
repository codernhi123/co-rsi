# Configure sandbox backends and egress isolation

This guide explains how to configure isolation levels, network egress policies, and custom backend/admission plugins under the top-level `sandbox:` block. For architectural rationale, see [V2 three-boundary clean sandbox architecture](../../explanation/sandbox-architecture.md).

## Applicable scenarios and non-goals

- Applicable: selecting `os_light`, `docker`, or `remote_broker`, configuring `no-network` vs `egress-gateway`, or registering custom plugins.
- Not applicable: LiteAgent container resource quotas, model roles, and artifact collection are covered in [Configure LiteAgent resources, model roles, and artifacts](liteagent.md).

## Prerequisites

- `os_light` requires Linux `bubblewrap` or macOS `sandbox-exec` (native Windows is unsupported; use WSL2 + Docker).
- `docker` requires a working Docker daemon; `runsc` additionally requires gVisor.

## Steps

### 1. Choose an isolation backend

| `sandbox.backend` | Platform and isolation level | Best for |
| --- | --- | --- |
| `os_light` (default) | Linux `bwrap` + seccomp or macOS `sandbox-exec` (SBPL) | Lightweight local isolation without Docker |
| `docker` | `runtime: runc` (default) or `runtime: runsc` (gVisor) | Containerized tasks, enforced egress, and two-stage Harbor evaluations |
| `remote_broker` | Remote Broker service | Shared or cluster-managed Broker deployments |

Isolation levels are strictly ordered `os_light < runc < runsc < microvm`. Failed probes raise `SandboxUnavailableError` instead of silently downgrading.

### 2. Configure network mode and Egress Vault

```yaml
sandbox:
  backend: docker
  runtime: runsc
  isolation_level: runsc
  network: egress-gateway
  image_policy: standard
  allow_loopback_model: false
  admission: local
```

- `network: no-network`: fully offline across Linux `bwrap`, macOS Seatbelt, and Docker.
- `network: egress-gateway`: routes outbound calls through the trusted Vault/proxy injecting four-tuple `SecretBinding` credentials and recording usage. Linux `bwrap` does not enforce kernel-level egress routing; switch to `docker`.
- Set `vault_bind_host` and `vault_advertised_endpoint` (no embedded credentials) when containers reach the Vault over a custom bridge or hostname.
- Set `dev_mount_source: true` during local development to mount the checkout read-only at `/project`.

### 3. Plug in custom backends or admission controllers

- Implement `SandboxBackend` and register under the `corsi.sandbox_backends` entry point (or `BackendRegistry.register`).
- Implement `AdmissionController` (returning `PlacementTicket`), register under `corsi.sandbox_admissions`, and reference it via `sandbox.admission` and `sandbox.admission_options`.

## Verify success

```sh
uv run corsi doctor --config my-config.yaml --deep --image <your-task-image>
```

Success indicators:

- Exit code `0` with no `SandboxUnavailableError` or missing-runtime errors.
- With `egress-gateway`, receipts include metering records while containers never receive plaintext upstream keys.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `SandboxUnavailableError` raised | Missing `bwrap`, `sandbox-exec`, Docker, or `runsc`, or running on native Windows | Install the required runtime or switch to WSL2 + Docker |
| Egress proxy rejects connection | Host or `(scheme, port)` misses `allowed_domains` or `SecretBinding` | Add the exact binding, or enable `allow_loopback_model: true` for loopback mocks |
| Retry blocked by unconfirmed cleanup | Ledger has not reached `CLEANUP_CONFIRMED` | Inspect and terminate orphaned containers/process groups before retrying |

## Related references

- [V2 three-boundary clean sandbox architecture](../../explanation/sandbox-architecture.md)
- [Sandbox and admission control SPI](../../reference/api/sandbox-and-isolation.md)
