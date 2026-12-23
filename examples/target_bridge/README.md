# Local and bridged Targets

`corsi.adapters.target.base.Target` is the common interface. Native execution
uses `LocalTarget`; external bridges can extend `SnapshotTarget`, which adds
candidate materialization. The six operator stages keep their current interfaces.

Implement `run_candidate(candidate, snapshot_id, task, *, timeout)` to choose
where execution happens. `candidate` is a temporary directory containing the
selected version's resources, not the seed. `task.public_input` is the public
question; `task.execution_input` carries optional execution references. Private
grading data is not supplied. Override `include_resource(path)` to restrict
which candidate files are delivered to your environment.

The base class materializes those resources and subtracts preparation time from
the timeout. The subclass owns local execution or remote submission, waiting,
cancellation and termination confirmation. The base class does not enforce a
remote deadline or provide OS isolation. Save any referenced artifacts under
the run directory before returning, because the candidate directory is removed.
On an unknown remote terminal state, raise `ExecutionUncertain`; persist remote
job identifiers and recovery evidence outside the temporary candidate directory.
Do not mark a bridge `retry_safe=True` without a backend guarantee.

## Native local execution

`corsi.adapters.target.local.LocalTarget` owns the complete previous
`AgentTarget` execution flow: model configuration, candidate resources, Harness
runner dispatch, host or Broker environments, tools, traces, usage, retry feedback
and result publication. Newly generated Harness Recipes select `LocalTarget`.
The historical `corsi.adapters.target.harness.agent.AgentTarget` entry remains
an alias to the same implementation. "Local" means the framework's native
execution flow; configured container/Broker execution remains supported.

For an existing native Recipe, use this binding and keep its backend config:

```yaml
adapter:
  module: corsi.adapters.target.local
  name: LocalTarget
  config:
    backend: liteagent
```

This is the native execution subclass. Custom external environments implement
their own Target rather than changing the native flow.

## Optional command execution

`corsi.adapters.target.command.LocalCommandTarget` actually executes a candidate
program through the shared process supervisor. [LocalProgramTarget](src/local.py)
shows a subclass; [seed/run.py](seed/run.py) is a runnable candidate. Set the
adapter in an otherwise complete Recipe:

```yaml
target:
  source: seed
  include: [run.py]
  adapter:
    module: corsi.adapters.target.command
    name: LocalCommandTarget
```

Place `run.py` in `seed/`. By default the runner executes the current Python
interpreter with `run.py`; set adapter `config.command` to a nonempty argv list
for another executable (no shell interpolation). The working directory contains
the selected candidate resources. Stdin receives JSON with snapshot/task identity,
`public_input`, repetition, seed and optional `execution_input`. The example
expects `public_input={"numbers": [6, 7]}` and writes `42` to stdout.

Stdout becomes the text output. Stdout, stderr and the confirmed execution state
are also saved as an artifact under `target-outputs/`. Nonzero exits and timeouts
return failed status, retaining available output. Unconfirmed process cleanup
propagates `ExecutionUncertain`. The runner controls process lifetime, not OS
isolation; programs execute with the host user's permissions and environment.
It does not interpret model billing or turn arbitrary stderr into diagnostic
feedback. Benchmarks remain responsible for scoring and public feedback.

The `MinimalTarget` in `.agents/skills/corsi-adapter/assets/templates/` remains a
file-reading offline contract fixture; use `LocalCommandTarget` for execution.

## A team's execution environment

Subclass `SnapshotTarget` and call your SDK in `run_candidate`:

```python
from corsi.adapters.target.base import SnapshotTarget

class TeamTarget(SnapshotTarget):
    def include_resource(self, path):
        return path.startswith(("prompts/", "skills/"))

    def run_candidate(self, candidate, snapshot_id, task, *, timeout):
        result = self.client.run_and_wait(
            resources=candidate,
            question=task.public_input,
            version=snapshot_id,
            task_id=task.task_id,
            repetition=task.repetition,
            timeout=timeout,
        )
        return {
            "status": "completed",
            "output": {"answer": result.answer, "trace": result.trace},
        }
```

This SDK example is illustrative: initialize `self.client` in your subclass's
`from_runtime`, and implement its cancellation/termination contract. Bind your
module and class using the same Recipe `adapter` fields. Keep credentials in
environment variables rather than candidate resources. Add actual usage receipts
and the appropriate metering declaration if your backend calls models.

The output must follow the selected Benchmark's contract: a text Benchmark may
expect a string instead of the illustrated mapping. Raw trace text or JSON may
be retained in a structured output or a persisted artifact; the Benchmark must
explicitly expose diagnostic evidence through `public_feedback` if Diagnose
needs it. Uploading a trace does not automatically make it visible to Diagnose.

## CANN server example

[`CannBenchProduct`](../../corsi/adapters/target/cannbench/product.py) subclasses the
same base. It selects only `project/`, publishes a source bundle, then invokes
[`CANN execution`](../../corsi/adapters/target/cannbench/execution.py). Its
[`transport client`](../../corsi/adapters/target/cannbench/client.py) uploads the
bundle, executes the official verifier and retrieves reports when `eval.kind`
is `ssh`; `local` uses local execution.

```text
SnapshotTarget prepares candidate
  -> CannBenchProduct executes locally or through SSH and returns score_receipt
  -> CANNBench Benchmark verifies the receipt and original report
  -> public feedback reaches Diagnose
```

When a receipt is supplied, Benchmark grading never repeats the remote job.
Without a receipt it invokes the same measurement executor once, then validates
the generated receipt. It never re-enters `Target.execute` or `grade`. An invalid
supplied receipt is rejected without fallback. The existing CANN
Recipe adapter names and Benchmark `eval` configuration remain supported;
execution now receives the frozen measurement settings. The product Recipe
builder assigns the measurement timeout to execution, with 60 seconds for
the normal receipt-acceptance path. Handwritten Recipes that rely on missing-
receipt measurement must also budget `grading_timeout` for measurement.
For Cannforge this includes both the agent-generation budget and measurement.
Changed implementation identities require a new run; do not switch an already
frozen run to the new implementation. Direct construction without a prepared
measurement binding cannot execute a CANN Target.

## Execution-time scores

A Target may return an optional `score_receipt` alongside its output. The
Benchmark explicitly decides whether to accept it; the Evaluator never treats
returned numbers as official metrics automatically. Existing Targets without
this field keep their previous behavior.

```python
return {
    "status": "completed",
    "output": answer_or_file_reference,
    "elapsed": seconds,
    "artifacts": published_references,
    "score_receipt": {
        "schema_version": 1,
        "snapshot_id": snapshot_id,
        "task_id": task.task_id,
        "content_id": task.content_id,
        "repetition": task.repetition,
        "conditions_id": runtime["evaluation_conditions"]["runtime_id"],
        "scores": {"accuracy": 0.75},
        "artifacts": score_evidence_references,
    },
}
```

Every score evidence reference must also appear in the Target's published
artifacts. The receiver checks execution identity and finite metrics. Use
`validate_score_receipt` from `corsi.contracts.external_score` in the Benchmark
to additionally check the expected conditions ID and metric set, then validate
the scoring protocol and referenced evidence before returning a `TaskScore`.
The conditions handed to Targets expose public metric and protocol identities,
not private grading assets. CANN additionally verifies artifact hashes, source
association, operator identity, final performance-report status and scores.
Because the missing-receipt branch can perform physical measurement, CANN
grading is not declared retry-safe; it cannot blindly redispatch on grade errors.
Diagnostic traces retain their backend formats.
