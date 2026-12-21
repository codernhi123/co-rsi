# Run Identity, Scheduling, Leases, and Recovery

Co-RSI binds run identity freezing, four-stage lifecycle scheduling, exclusive hardware leases, and crash recovery into one set of invariants: assembly freezes implementation digests, execution governs concurrency with dual clocks and four-dimensional quotas, fenced WAL writes block zombie state updates, and recovery follows on-disk evidence rather than blind retries.

---

## 1. Run Identity Freezing and Short-Name Drift

An evolution run progresses through three solidification steps: **Experiment YAML → Recipe → run directory**. Author YAML captures intent, the Recipe resolves concrete Python classes and `scope_limit`, and the run directory records immutable execution facts. Re-resolving registry short names during resume could silently split one run across two algorithms.

The kernel therefore writes effective component bindings, source digests, and the initial snapshot fingerprint into `recipe:identity`. Algorithm templates (`library/algorithms/<algo>/recipe.yaml`) declare top-level `scope_limit` for resource categories, while full user configs narrow concrete paths under `scope`.

### How Registry Short-Name Changes Affect Existing Runs

Suppose an original run resolved `use: greedy_best` to implementation A, and the registry later remaps that short name to B:

| Operation | Basis | Outcome |
| --- | --- | --- |
| Reading historical reports | Reads committed archive records directly | Unaffected by current short-name mappings |
| Resuming in the original directory | Checks saved reference, config, and inputs for A | Reports identity conflict if A or its digest changed |
| Resuming with a new Recipe resolving to B | Compares effective implementation against `recipe:identity` | Refuses to continue the original run; use a new directory or branch from a checkpoint |

Source entry points: [Experiment preparation](../../../src/corsi/run/experiment.py) · [Recipe loading](../../../src/corsi/kernel/recipe.py) · [Run assembly](../../../src/corsi/kernel/assembly.py)

---

## 2. Four-Stage Lifecycle State Machine and `WaitReason`

`ExecutionLifecycle` drives every managed execution through four monotonic stages with explicit substates for active vs paused execution and drain vs physical release verification:

![Four-stage execution lifecycle, dual clocks, and fencing stop-loss](../images/architecture/execution-lifecycle-fencing.svg)

Queueing and blocking attribute cleanly to six structured `WaitReason` literals: `frontier_full`, `wave_dependency`, `compute_quota`, `model_rate_limit`, `resource_lease_busy`, and `infeasible`.

When a request is `infeasible` (for example, asking for more exclusive devices than physically exist or an empty healthy pool), the scheduler raises `InfeasibleRequestError` immediately instead of stalling in `Queued` until timeout.

Source entry points: [Lifecycle state machine](../../../src/corsi/substrate/scheduling/lifecycle.py)

---

## 3. Dual-Clock Budgets, 4-D Quotas, and Retry Exclusions

### Four Timers Under `DualClock`

A single wall-clock timeout kills healthy tasks waiting in queues or backing off on HTTP 429. `DualClock` and `ClockBudget` therefore track four independent timers:

| Timer | Default | `Queued` | `Acquiring` | `Running/Active` | `Running/Suspended` | `Teardown` |
| --- | --- | --- | --- | --- | --- | --- |
| `wall_timeout_sec` (`wall_deadline`) | `1800.0` s | Running | Running | Running | Running | Deferred to teardown |
| `working_timeout_sec` (`working_limit`) | `600.0` s | Paused | Paused | Running | Paused | Paused |
| `acquire_timeout_sec` (`acquire_timeout`) | `120.0` s | Paused | Running | Paused | Paused | Paused |
| `teardown_timeout_sec` (`teardown_timeout`) | `30.0` s | Paused | Paused | Paused | Paused | Running |

Entering `Running/Suspended` during 429 backoff or child waits pauses `working_limit`, while `wall_deadline` still bounds end-to-end latency.

### Four-Dimensional Orthogonal Quotas and `RetryPolicy`

`resolve_scheduling_config` maps `loop.scheduling` onto four orthogonal quota dimensions so saturation in one dimension does not starve unrelated work:

| Dimension | Key Fields | Isolation Responsibility |
| --- | --- | --- |
| Search frontier | `quotas.search.frontier` | Caps in-flight exploration candidates |
| Model endpoint pool | `quotas.model.{worker_limit,target_limit,aimd_enabled,base_backoff_sec,max_backoff_sec}` | Isolates Worker and Target rate limits with AIMD scaling and backoff |
| Compute slots | `quotas.compute.{slots,cpu_cores,memory_mb}` | Derived safely from host/cgroup CPU and memory ceilings |
| Exclusive devices | `quotas.exclusive.devices` | Binds managed exclusive GPU/NPU leases |

`RetryPolicy` separates transient faults from deterministic errors: HTTP `408`/`425`/`429`/`500`/`502`/`503`/`504` and transient socket drops (`ConnectionResetError`, `ConnectionAbortedError`, `BrokenPipeError`) retry with exponential backoff. Deterministic failures in `DEFAULT_RETRY_EXCLUDE_KINDS`—`CompilationError`, `ScopeViolation`, `SurfaceViolation`, `WorkingTimeoutError`, `InvalidOperatorOutput`, `InvalidEvaluationResult`, `InfeasibleRequestError`, `SecurityProbeError`, `ProbeError`, `StaleFenceError`, `ValueError`, `TypeError`, `ConfigurationError`, and `BudgetExhausted`—**never retry automatically**.

Cancellation propagates through thread-safe `CancelToken` hierarchies; `CancelToken.bounded_drain` caps drain callbacks strictly within `timeout_sec`.

Source entry points: [Scheduling config mapping](../../../src/corsi/substrate/scheduling/config_mapping.py) · [Retry policy & cancel token](../../../src/corsi/substrate/scheduling/retry_policy.py)

---

## 4. Dual-Ledger Split, Fencing Tokens, and Hardware Leases

High-frequency lease heartbeats and immutable experiment lineage have opposite write profiles. Co-RSI stores them separately:

| Store | Contents & Write Pattern | Concurrency & Corruption Guard |
| --- | --- | --- |
| `scheduling.sqlite3` (`SqliteLedger`) | 6 WAL tables: `execution_ledger`, `resource_leases`, `affinity_bindings`, `dead_letters`, `decision_records`, `execution_events` | `BEGIN IMMEDIATE` short transactions + monotonic `lease_generation` Fencing Tokens; stale writers seeing `rowcount == 0` raise `StaleFenceError` |
| `archive.jsonl` | Append-only immutable version lineage, stage results, evaluations, and reports | `repair_tail()` repairs **only** a single truncated crash tail line while preserving it; mid-file corruption fails hard |

### Exclusive Leases and Wild-PID Avoidance

`SqliteResourceLeaseManager` pairs the SQLite ledger with the fail-closed `ResourceProbe` SPI (probe errors raise `ProbeError`):

- **No SQLite lock across probes**: Expired-lease verification reads candidates, invokes `probe.verify_released` outside any DB lock, then commits updates in a short transaction.
- **Wild-PID classification**: `classify_wild_pids` marks non-managed processes as `adopted_occupied` (same UID) or `foreign_occupied` (other UID). It **avoids rather than kills** foreign/unmanaged processes.
- **Fail-closed quarantine**: If release verification cannot confirm process exit and idle baseline, the resource moves to `Quarantined` instead of returning to `available`.

Source entry points: [SQLite WAL ledger](../../../src/corsi/substrate/leasing/sqlite_ledger.py) · [Lease manager](../../../src/corsi/substrate/leasing/lease_manager.py) · [ResourceProbe SPI](../../../src/corsi/substrate/leasing/probe_spi.py) · [Archive implementation](../../../src/corsi/substrate/storage/archive.py)

---

## 5. Four-Level Evidence Chain from Candidate to Promotion

Seeing a snapshot directory on disk or a Worker log stating "edit finished" does not mean a candidate was adopted. Verify formal evidence step by step:

| Fact to Confirm | Required Formal Evidence | Invalid Substitute |
| --- | --- | --- |
| Traceable candidate exists | Completed `Optimize` `stage_result` referencing a snapshot ID | Temporary workspace file or Worker completion message |
| Gate issued a verdict | `Gate` stage result or managed call record with verdict and reason | Candidate received a Validation score |
| Promoted in default flow | Same round's `attempt_finished` has status `promoted` (or `admitted`/`updated` in other orchestrators) | Snapshot persisted in object store |
| Final delivered version | Top-level `selected_version` field in the report | Last attempted candidate ID |

Source entry points: [Archive records](../../../src/corsi/contracts/records.py) · [Version state](../../../src/corsi/kernel/state/versions.py)

---

## 6. Logical Calls, Physical Executions, and Stop-Loss Recovery

Managed calls separate logical identity (`call_key`, e.g., `attempt-0:optimize`, bound to stage, inputs, and implementation digest) from physical execution (`execution_id`, unique per dispatch). Intent is recorded before dispatch (`:start:<ordinal>` in `Kernel`, `call_started` in `Evaluator`, `active_turn` in `SessionManager`, or `dispatch.json` in remote adapters).

| Evidence Found After Crash | Verification Step | Continuation |
| --- | --- | --- |
| Formal stage terminal state committed | Match stage, inputs, and bound implementation for `call_key` | Reuse committed result and advance |
| Execution result saved, stage uncommitted | Verify `execution_id`, termination proof, return value, and artifact digest | Re-validate against parent version and `Scope`, then commit |
| Only dispatch intent persisted | Check ownership, termination proof, Broker receipts, and session protocol | Reuse verified result if recovered; otherwise re-dispatch only when stopped, recoverable, `retry_safe`, and within budget |

When termination cannot be proven, Co-RSI halts rather than blindly re-dispatching:

- **Local managed calls**: `Kernel` and `ProcessExecutor` raise `ExecutionUncertain` when process-group lock release cannot be proven.
- **Remote SSH grading (e.g., CANNBench)**: On timeout or SSH exit `255`, the current implementation writes an `uncertain` receipt (recording `nonce` and `remote_reports`) and raises `AdapterError(fatal=True, retryable=False)` for manual inspection rather than automatically re-running.
- **In-round resume vs cross-round branching**: Resume interrupted rounds in place with `corsi run --resume`; explore new strategies from history using `corsi checkpoint` into a separate branch directory without modifying the source run.

Source entry points: [Managed runtime](../../../src/corsi/orchestration/runtime.py) · [Supervisor](../../../src/corsi/kernel/execution/supervisor.py) · [Process scope](../../../src/corsi/substrate/process/process_scope.py) · [Continuous session manager](../../../src/corsi/adapters/workers/continuous_session/manager.py) · [CANNBench client](../../../adapters/benchmarks/cannbench/client.py)

---

**Further reading** · [Co-RSI architecture](architecture.md) · [Storage, dual-line snapshots, and scoped workspaces](storage-and-workspace.md) · [V2 three-boundary clean sandbox architecture](sandbox-architecture.md) · [View, resume, and compare runs](../how-to/operations/manage-runs.md)
