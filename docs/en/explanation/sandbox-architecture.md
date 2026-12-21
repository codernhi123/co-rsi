# V2 three-boundary clean sandbox architecture

Co-RSI's V2 sandbox separates host-side control, execution isolation, and upstream credential management into three explicit boundaries, using fail-closed enforcement to prevent silent downgrade, secret leakage, and blind re-dispatch after uncertain cleanup.

---

## 1. Why three boundaries are required

Candidate code, prompts, and tools generated during evolution are untrusted inputs. If a host process runs candidates directly with upstream API keys and unrestricted filesystem access, a single bad edit can leak credentials, contaminate sealed tests, or leave orphaned containers. Silently falling back to an unisolated subprocess when a runtime is missing breaks the isolation guarantee altogether.

To prevent those failure modes, the V2 sandbox enforces three invariants:

- **Zero secrets inside the sandbox**: execution environments never receive upstream API keys; outbound requests go through a trusted proxy that injects credentials by exact binding.
- **No silent downgrade**: isolation levels are ordered `os_light < runc < runsc < microvm`; missing runtimes or failed probes abort loudly.
- **Confirmed cleanup before retry**: a monotonic host ledger tracks teardown state, blocking replacement dispatches until termination is verified.

---

## 2. How the three boundaries work together

Each sandbox run starts in the control plane, executes untrusted work inside an isolated backend, and routes approved outbound calls through the trusted egress vault:

![V2 three-boundary clean sandbox architecture](../images/architecture/sandbox-three-boundaries.svg)

| Boundary | Core responsibility | Key invariants |
| --- | --- | --- |
| **Host control plane** | Orchestrate runs, mediate admission and routing, maintain lifecycle ledger and bounded mailbox | Advances monotonically through preflight, run, artifact collection, destroy, and confirmed cleanup; persists audit independently |
| **Execution backends** | Implement unified lifecycle ops, stage workspaces, execute candidates, and sanitize returned archives | Raises unavailable errors instead of downgrading; rejects path traversal and unsafe links during extraction |
| **Trusted egress vault** | Inject credentials by exact domain, scheme, and port four-tuple; capture JSON/SSE token metering | Blocks cloud metadata (IMDS) and RFC1918 private ranges; strips credentials on cross-origin redirects and redacts logs |

> **Responsibility boundary.** Admission, ledger progression, and cleanup verification belong to the control plane; container or lightweight sandbox lifecycle execution belongs to the backend. Swapping backends preserves ledger and recovery semantics. For Stage A/B grading isolation rationale, see [Evaluation, version comparison, and interpreting results](evaluation-and-comparison.md).

---

## 3. Backend capability matrix and trade-offs

Operating systems and deployment hosts differ in kernel-level isolation primitives. Co-RSI unifies all backends behind one contract, declares network-enforcement capabilities explicitly, and fails closed on mismatched requirements:

| Backend | Isolation level | `no-network` mode | Enforced `egress-gateway` |
| --- | --- | --- | --- |
| Linux `bwrap_linux` | `os_light` | Supported | Not supported (use `docker`) |
| macOS `seatbelt_darwin` | `os_light` | Supported | Supported |
| `docker_backend` | `runc` / `runsc` | Supported | Supported |
| `remote_broker` | Deployment-defined | Supported | Supported |

Use `os_light` (Linux `bubblewrap` + seccomp or macOS `sandbox-exec` SBPL) for fast local development and offline tests. Switch to `docker` (preferring gVisor `runsc` where available) or `remote_broker` for controlled egress, untrusted container images, and formal evaluations.

Source entry points: [Control plane](../../../src/corsi/substrate/sandbox/control/) · [Execution backends](../../../src/corsi/substrate/sandbox/backends/) · [Trusted egress vault](../../../src/corsi/substrate/sandbox/egress/) · [Stage A runner](../../../src/corsi/substrate/sandbox/target_runner.py)

---

**Further reading** · [Co-RSI architecture](architecture.md) · [Storage, dual-line snapshots, and scoped workspaces](storage-and-workspace.md) · [Run identity, scheduling, leases, and recovery](execution-and-recovery.md) · [Configure sandbox backends and isolation](../how-to/configure/sandbox.md) · [Sandbox and admission control SPI](../reference/api/sandbox-and-isolation.md)
