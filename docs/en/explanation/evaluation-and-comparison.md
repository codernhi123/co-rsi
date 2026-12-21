# Evaluation, Version Comparison, Regrade Boundaries, and Dual-Track Metering

A score is comparable only when bound to a concrete snapshot version, task set, grading protocol, and execution environment. Comparing bare numbers strips away infrastructure failures, failure-substitute scores, and leakage risks. See [Co-RSI architecture](architecture.md) and [V2 three-boundary clean sandbox architecture](sandbox-architecture.md) for system context.

---

## 1. Three-State Verdicts and the `failure_score=0` Tie-Trap

A single mean score cannot distinguish genuine wrong answers from infrastructure crashes coerced to zero. If 90 of 100 tasks execute and score `0.0` while 10 crash with sandbox OOM and get filled with `0.0`, the headline score looks identical to 100 genuine zeros—the **`failure_score=0` tie-trap**.

Co-RSI separates outcomes explicitly via `VerdictState` in `outcomes.py`, never coercing `NO_VERDICT` into `0.0`:

| `VerdictState` | Meaning | `has_verdict` | `score` |
| --- | --- | --- | --- |
| `GRADED` | Real finite numeric verdict | `true` | Finite float |
| `NO_VERDICT` | Infrastructure or verifier fault; no valid verdict | `false` | `null` (`failure_category` required) |
| `GUARDRAIL_REJECTED` | Immutable guardrail violated (e.g., `guardrails/**` or `SECURITY.md` touched) | `false` | `null` |

`NO_VERDICT` carries seven typed `NoVerdictCategory` values: `PREFLIGHT_UNAVAILABLE`, `SANDBOX_OOM`, `EXEC_TIMEOUT_124`, `EGRESS_VAULT_FAULT`, `VERIFIER_OUTPUT_INVALID`, `ARTIFACT_COLLECTION_FAILED`, and `CANCELLED`.

Aggregations preserve fixed planned denominators alongside explicit means:

- **Standard task reports**: `score_source` separates real grades from declared failure substitutes; `complete`, `valid` / `coverage`, and `failure_scored` remain distinct. Metrics marked `zero_is_failure` default to zero; latency-style metrics require an explicit failure score.
- **Two-stage aggregation (`aggregate_outcomes`)**: emits `total`, `graded_count`, `no_verdict_count`, `guardrail_rejected_count`, `no_verdict_rate`, `judged_mean_score` (over `GRADED` only), and `conservative_mean_score` (denominator includes `GUARDRAIL_REJECTED`, still excluding `NO_VERDICT` faults).

Source entry points: [Verdict states & aggregation](../../../src/corsi/substrate/evaluation/outcomes.py) · [Guardrail checks](../../../src/corsi/substrate/evaluation/guardrail_check.py) · [Evaluator](../../../src/corsi/substrate/evaluation/evaluator.py) · [Evaluation contracts](../../../src/corsi/contracts/evaluation.py)

---

## 2. Two-Stage Bundle Split and Three-Layer Regrade Boundaries

Container and tool-use benchmarks physically split public execution assets (`CandidateBundle`) from private grading assets (`VerifierBundle`) so candidates cannot inspect or tamper with verifier scripts:

![Two-stage regrade, three-state verdicts, and dual-track metering](../images/architecture/evaluation-two-stage-regrade.svg)

`regrade_from_manifest` re-runs Stage B solely from a verified `ArtifactManifest`, stamping `source_execution_id` and `agent_execution=None`. Before grading, it enforces four checks and raises `RegradeError` on any violation: `source_completed=True`, matching `task_id`, all `required_inputs` present, and disk SHA-256 digests matching the manifest.

### Three-Layer Regrade Boundary

| Evidence Layer | Required Assets | Safe to Regrade Without Re-Running Stage A | Must Refuse or Re-Run |
| --- | --- | --- | --- |
| Answer layer | Committed model text responses | Updating text rules or adding LLM/VLM criteria | Missing or truncated response |
| Collected artifact layer | `ArtifactManifest` + hash-verified files | Replacing `VerifierBundle` or re-running offline checks | Incomplete manifest, missing required file, or SHA-256 mismatch |
| Patch & environment layer | Patch + frozen runtime/dependencies | Runtime snapshot and dependencies are fully frozen | Missing live runtime state (external DBs or uncaptured services) |

Source entry points: [Bundles & manifests](../../../src/corsi/substrate/evaluation/bundles.py) · [Offline regrade](../../../src/corsi/substrate/evaluation/regrade.py)

---

## 3. Four Comparability Invariants and Gate Anti-Cross-Talk

Before reporting improvement, the framework verifies four hard invariants and refuses comparison on any mismatch instead of approximating:

| Invariant | What Is Verified | Why It Cannot Be Relaxed |
| --- | --- | --- |
| Completeness | Both baseline and candidate have complete final Test results | Partial samples distort difficulty and ordering |
| Tasks & snapshot | Matching initial snapshot, task membership, and content IDs | Adding, removing, or editing items breaks the shared baseline |
| Protocol & env | Matching `grader_id`, metrics, failure scores, repetitions, and `runtime_id` | Changing graders, penalties, or runtimes introduces systematic bias |
| Actual model | Actual invoked model matches (from trusted metering, not env var names) | One env var name can point to different models over time |

Gate also verifies report identity: manual `audit` reports or mismatched external payloads cannot enter promotion. `guardrail_check` ensures immutable `GUARDRAILS` paths (`guardrails/**`, `SECURITY.md`) remain untouched.

Where enabled, `score_on_execution_timeout` scores a single timed-out task using the declared failure rule only after **confirmed cleanup and exhausted retries**; shared infrastructure faults and unconfirmed cleanups still abort the run.

> **Three distinct conclusions**: receiving a score (evaluation finished) ≠ being promoted (winning on Validation) ≠ improving final Test (requires two complete, matched Test reports for baseline and `selected_version`).

Source entry points: [Gate input validation](../../../src/corsi/contracts/validation.py) · [Cross-run comparison](../../../src/corsi/views/comparison.py)

---

## 4. Dual-Track Telemetry and Metering Truth

Live observation and durable accounting have opposite reliability requirements and are physically separated:

| Track | Module | Reliability & Boundary |
| --- | --- | --- |
| Observation stream (droppable) | `ObservationStream` | Bounded in-memory queue (default `1 MiB`) + rotating JSONL segments (default `4 MiB`, 16 retained); records `dropped`/`losses` when full or failing and **never blocks or crashes the run** |
| Durable archive & metering | `Archive` / `metering/` | Persists formal verdicts and token/cost receipts independently of observation streams |

Four metering invariants apply:

- **One response stream, one meter**: prevents double-counting tokens across proxy and client layers.
- **Unknown is never `0`**: missing usage receipts or missing prices leave cost unknown/incomplete instead of coercing to zero.
- **Invalid answers still bill real usage**: timeouts, parse errors, or guardrail rejections do not erase metered model calls that already ran.
- **Log redaction**: `log_redaction` scrubs credential patterns before logs persist; report refreshes rebuild purely from committed facts without re-running models or graders.

See [model pricing specification](../reference/model-pricing.md) for lookup order, pricing tiers, and validation rules.

Source entry points: [Observation stream](../../../src/corsi/substrate/telemetry/observation_stream.py) · [Log redaction](../../../src/corsi/substrate/telemetry/log_redaction.py) · [Pricing & metering](../../../src/corsi/substrate/metering/pricing.py)

---

**Further reading** · [Co-RSI architecture](architecture.md) · [Run identity, scheduling, leases, and recovery](execution-and-recovery.md) · [Model pricing specification](../reference/model-pricing.md) · [Configure declarative judges](../how-to/configure/judge.md) · [View, resume, and compare runs](../how-to/operations/manage-runs.md)
