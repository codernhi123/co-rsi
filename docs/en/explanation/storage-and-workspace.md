# Storage, Dual-Line Snapshots, and Scoped Workspaces

Co-RSI separates fast-changing lightweight code/prompt snapshots from large binary model weights across two content-addressed storage (CAS) lines, and enforces three-tier path protection plus an irreversible decontamination index whenever a workspace is materialized. This avoids Git worktree bloat, accidental weight commits, and blind-test leakage.

---

## 1. Why Dual-Line CAS Instead of Git Worktrees or DVC

An evolution run creates many concurrent candidates spanning two fundamentally different asset profiles: kilobyte-scale prompts/source files and gigabyte-scale model weights. Putting both inside Git worktrees or a single snapshot tree bloats object history, couples concurrent checkouts to mutable `.git` state, and cannot physically withhold `NoAccess` files.

| Approach | Lightweight Code/Prompt Snapshots | Large Model Weights | `NoAccess` Physical Isolation & Pinning |
| --- | --- | --- | --- |
| Git worktree | Works, but couples checkouts to `.git` metadata | Poor fit (object store bloat) | Requires external cleanup; `.git` itself poses escape risks |
| DVC external cache | Still depends on external repo config | Supported, but adds CLI and remote protocol | Unaware of evolution `Scope` or run `Pin` lifecycles |
| Co-RSI dual-line CAS | `SnapshotStore` (TreeManifest + content-hash dedup) | `BlobStore` (leaf dedup + `<= 16 KiB` `ModelRef` pointer) | `ScopeGuard` never writes `NoAccess`; `PinRegistry` protects live refs |

---

## 2. Dual-Line Storage and Workspace Materialization

Objects under `.corsi-store/` are immutable and shared by digest; each attempt receives an isolated materialized directory linked to large weights only via a lightweight pointer:

![Dual-line CAS storage and scoped workspace architecture](../images/architecture/storage-dual-line-cas.svg)

### Lightweight Snapshot Guardrails

`validate_lightweight_model_workspace` enforces three invariants before sealing any snapshot, raising `LightweightSnapshotViolation` on violation:

- **Forbidden weight extensions**: `.safetensors`, `.bin`, `.pt`, `.pth`, `.ckpt`, `.gguf`, `.onnx`, and `.h5` are rejected from `SnapshotStore`.
- **Per-file byte limit**: Regular workspace files cannot exceed `1 MiB` (`MAX_WORKSPACE_BINARY_BYTES`), preventing large binaries from sneaking into text snapshots.
- **Pointer size cap**: `checkpoint_ref.json` cannot exceed `16 KiB` (`MAX_CHECKPOINT_REF_BYTES`) and must pass `ModelRef.from_bytes` validation.

### Read-Only Leaf Pool and Integrity Verification

`BlobStore` stores weights and adapters as deduplicated leaves (`manifest_leaves_v1`), rejects symlinks, special files, and empty directories, and tracks materialized readiness through `.corsi-store/view-markers/`. Any mismatch in manifest headers, leaf metadata, or content digests raises `BlobIntegrityError`.

`ReadOnlyModelCatalog` and `ModelCatalog` record run-scoped model entries, while `PinRegistry` (`pins.json`) tracks active snapshot and weight references so garbage collection cannot delete objects needed by active evaluations or resumes.

Source entry points: [BlobStore & ModelCatalog](../../../src/corsi/substrate/storage/blob_store.py) · [SnapshotStore](../../../src/corsi/substrate/storage/snapshot_store.py) · [CAS helpers](../../../src/corsi/substrate/storage/cas.py) · [PinRegistry](../../../src/corsi/substrate/storage/pin_store.py)

---

## 3. Three-Tier Path Protection (`ScopeGuard` + `PolicyGuard`)

Evolution Workers and candidate code are untrusted inputs. Co-RSI splits permission enforcement into static scope filtering and runtime tool interception so neither prompt injection nor disabling `Filter` can bypass boundaries.

| Protection Layer | Module | Core Mechanism and Invariant |
| --- | --- | --- |
| Static scope and tier locks | `ScopeGuard` | Partitions paths into `Editable`, `Readonly`, and `NoAccess`; `NoAccess` files are **physically never materialized to disk** rather than hidden by prompt instructions |
| Host & agent config locks | `ScopeGuard` | **Tier 1 locked globs** (`.git`, `.git/hooks/**`, `.git/config`, `.gitmodules`, `.bashrc`, `.zshrc`, etc.) cannot be overridden; **Tier 3 executable configs** (`.claude/hooks/**`, `.codex/config.toml`, `.mcp.json`, etc.) are protected unless explicitly opted in via narrow non-wildcard patterns |
| Runtime tool & env guard | `PolicyGuard` | Unwraps shell wrappers (`sh -c`, `sudo`, `xargs`, `timeout`, `tee`, `mv`/`cp`/`rm`, etc.) and output redirections, returning `ALLOW` / `ASK` / `DENY`; strips `*_KEY`/`*_TOKEN`/`AWS_*` secrets and `LD_PRELOAD`/`DYLD_INSERT_LIBRARIES` injection vars |

`PolicySpec` enforces monotonic non-degradation: any child policy attempting to weaken a parent isolation level or permission boundary raises `PolicyDegradationError`.

> **Key boundary**: `ScopeGuard` decides which paths exist and are writable during materialization and snapshot diff sealing; `PolicyGuard` decides whether a runtime tool invocation or command may run. The `Filter` operator is purely a strategy-layer pre-check and cannot weaken either guard.

Source entry points: [ScopeGuard](../../../src/corsi/substrate/storage/scope_guard.py) · [PolicyGuard](../../../src/corsi/substrate/storage/policy_guard.py) · [Workspace manager](../../../src/corsi/substrate/storage/workspace_manager.py)

---

## 4. Irreversible 13-Gram Decontamination (`DecontaminationGuard`)

During model fine-tuning or trajectory replay, mixing samples that overlap with `Val` or `Test` invalidates comparisons. However, storing raw validation/test text inside a filtering step risks leaking sealed items to `Optimize` subprocesses.

`DecontaminationGuard` resolves this tension with a one-way digest index:

- **Canonical tokenization**: Applies NFKC normalization, lowercases text, and extracts English/code word tokens alongside individual CJK characters.
- **Dual-granularity digests**: Builds exact-match hashes (`exact:`, minimum 8 tokens) and 13-gram shingle hashes (`ng:13:`, 24-hex SHA-256 truncated digests).
- **Zero raw text persisted**: Only irreversible hashes are stored on disk, blocking contaminated training samples without exposing sealed `Val`/`Test` wording.

Source entry points: [DecontaminationGuard](../../../src/corsi/substrate/storage/decontaminate.py)

---

**Further reading** · [Co-RSI architecture](architecture.md) · [Run identity, scheduling, and recovery](execution-and-recovery.md) · [V2 three-boundary clean sandbox architecture](sandbox-architecture.md) · [Evaluation, version comparison, and result interpretation](evaluation-and-comparison.md)
