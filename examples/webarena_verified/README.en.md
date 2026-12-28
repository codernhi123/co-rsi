# WebArena-Verified · Shopping Admin

[中文](README.md)

The [recipe](experiment.yaml) runs [public demo task 107](https://github.com/ServiceNow/webarena-verified/tree/v1.2.3/examples/agent_logs/demo/107) on a dedicated Shopping Admin site. Use it to check a deployment before running a larger selection. A single demo score cannot establish benchmark performance.

The `webarena_verified` benchmark selects tasks, manages the browser and calls the official evaluator. CORSI starts, finishes and closes the environment for each attempt, including cleanup after errors. LiteAgent receives `browser` and `submit` through `interactive_env`. The grader reads the sealed submission and network trace from `env_artifacts`. Only `liteagent` currently supports this host environment. Supply prompts or skills through `target.seed` as in [ALFWorld](../alfworld/tsi.yaml). The recipe uses standard resources and does not allow replacing `agent.yaml` or editing subagent configuration.

## Install and verify locally

Run from the repository root with Python 3.12. Install the official scorer in a separate environment because it pins Pydantic 2.12.0. Install Playwright in the CORSI environment and use its executables directly to retain the extra dependency.

```bash
uv sync --locked --group dev
uv pip install --python .venv/bin/python playwright==1.60.0
.venv/bin/python -m playwright install --only-shell chromium
uv venv --python 3.12 .venvs/webarena
uv pip install --python .venvs/webarena/bin/python -r corsi/adapters/benchmark/webarena_verified/requirements.txt
.venv/bin/python -m pytest -q tests/unit_tests/adapters/benchmark/webarena_verified tests/system_tests/adapters/benchmark/webarena_verified
```

The unit tests use synthetic data. The `live_env` tests run Chromium, LiteAgent and the official evaluator against local substitutes for the website, reset service and model. Check pytest's skip reasons if dependencies are missing. The tests cover reads, writes and navigation. In the CLI test for task 107, the simulated agent deliberately omits its submission. Expect an official score of zero. Resuming should make no further model or reset calls. This check needs neither a live account nor Docker.

For an offline configuration check, use a temporary recipe and an empty credentials file. The following commands only check components and prepare the run. The empty file cannot log in.

```bash
(
  export OPENAI_BASE_URL=http://127.0.0.1:1/v1 OPENAI_API_KEY=offline MODEL_NAME=offline
  mkdir -p .cache
  stage=$(mktemp -d .cache/webarena-prepare.XXXXXXXX)
  touch "$stage/empty-auth"
  sed -e "s|../../.venvs/webarena/bin/python|$PWD/.venvs/webarena/bin/python|" \
      -e "s|../../.venvs/webarena-admin.txt|./empty-auth|" \
      examples/webarena_verified/experiment.yaml > "$stage/check.yaml"
  .venv/bin/corsi doctor --config "$stage/check.yaml" --components &&
    .venv/bin/corsi prepare --offline --config "$stage/check.yaml" --output "$stage/run"
)
```

## Connect a dedicated site

Configure `evaluation.benchmark.config` in the recipe. File paths are relative to the YAML file.

| Field | Value |
| --- | --- |
| `task_ids` | A list of distinct integers in evaluation order. Choose official non-hard tasks restricted to Shopping Admin with a single starting URL. |
| `site_url` | The [Shopping Admin](https://github.com/ServiceNow/webarena-verified/blob/v1.2.3/docs/environments/shopping_admin.md) admin URL, such as `http://localhost:7780/admin`. Configure Magento to use the same external address. |
| `reset_url` | An operator-provided HTTP service that restores this dedicated site to a clean snapshot before each attempt. Port 17881 is an example. |
| `auth_file` | A private host file containing one line of `username:password` for the test account. Use mode 0600 and store only the path in the recipe. |
| `webarena_python` | Path to the interpreter with the pinned official package. |
| `max_steps` | Positive integer. Each browser attempt consumes a step. The final attempt returns an observation and allows one submission at no step cost. |
| `reset_snapshot` | Optional snapshot ID. Requires the extended reset receipt described below. |
| `reset_after` | Defaults to `false`. Enable only if authorized to restore again during cleanup after a successful initial reset. |

The demo allows 960 seconds for execution, 60 for grading, 1,080 for evaluation and 1,200 for the stage. For more tasks or repetitions, adjust both `evaluation.total_timeout` and `loop.stage_timeout` or remove both for automatic sizing. With explicit task IDs the default evaluation budget in seconds is `tasks × repetitions × (execution_timeout + grading_timeout) + 60`.

### Restore and verify the snapshot

Provide a reset service that restricts which site it can restore. The adapter sends a JSON POST such as `{"site_url":"http://localhost:7780/admin"}`. Restore the database and application state, wait for readiness, then return HTTP 2xx with `{"success":true,"site_url":"http://localhost:7780/admin"}`. The v1.2.3 control service's `/restart` restarts processes and `/init` configures the site and clears caches. Neither operation rolls back data. See the [control routes](https://github.com/ServiceNow/webarena-verified/blob/v1.2.3/packages/environment_control/environment_control/server/app.py) and [Shopping Admin implementation](https://github.com/ServiceNow/webarena-verified/blob/v1.2.3/packages/environment_control/environment_control/ops/sites/shopping_admin.py).

With `reset_snapshot` set, the POST also includes `snapshot_id` and a unique `request_id`. The response must echo both IDs and `site_url`, with `success` and `ready` both true. Verify restoration with an authorized reversible change before evaluating. A receipt alone cannot prove what the database contains.

Use exclusive access and `loop.scheduling.parallelism: 1`. Processes sharing a host and temporary directory lock the normalized site address. Coordinate other machines and address aliases separately. A deadline that expires before dispatch leaves no marker. After dispatch, a timeout, cancellation, negative or mismatched receipt can mean a partial restore. A `corsi-shopping-<site digest>.pending` file holds the request ID and blocks reuse. Check the path in the exception. Confirm the outcome, absence of in-flight operations and actual site state with the operator before removing that marker. Managed runs register Chromium's process group before reset and verify its exit before any post-task reset.

## Browser actions and retries

- Login runs in a separate request context. Only the configured admin entry and its same-origin trailing-slash variant receive the login header. Recording starts after the browser receives the session state.
- Stay on the main page and the configured origin. The browser waits up to eight seconds on entry and four after actions for Magento's page, form and grid masks. If still busy, use `wait` or `observe` within the task deadline.
- Use `observe` with `offset` and `total_controls` to page through visible controls, up to 150 at a time. Actions include scrolling on either axis, clicking, hovering, filling, checking, selecting native options, pressing keys and going back. During navigation, observation can retry reads without repeating writes.
- `click_confirm` accepts only the first native confirmation from that click. Ordinary `click` declines it. Use visible controls for custom dialogs. Invalid actions and malformed submissions return errors the agent can correct.
- Send `task_type`, `status`, `retrieved_data` and `error_details` via `submit`. Final prose has no scoring effect. Recording ends at submission or step exhaustion. Requests from the last action are allowed until the environment freezes. The adapter excludes static assets, blocked cross-origin traffic and unfinished reads. Unexplained write failures, network errors and empty evidence prevent grading.
- On retryable HTTP 429 responses, the local interactive LiteAgent gateway resends only the rejected model request. Delays are 2, 4, 8 and 16 seconds. Each attempt consumes one `max_calls` slot and shares the original deadline. Shutdown interrupts the wait. If the delay cannot fit, the gateway returns the rejection. Browser actions are never replayed by this retry.
- Missing usage receipts remain missing. Recovery requires a matching successful request with valid usage. Both attempts must have the same valid endpoint digest in `trusted_model_gateway.records[].request_audit.upstream_endpoint_sha256` under `agent-outputs/`. The gateway hashes the UTF-8 scheme, lowercase hostname, explicit port if present and full path including `/chat/completions`, excluding credentials and query parameters. This identifies the selected endpoint but cannot reveal the provider's internal routing. Older archives without this field cannot verify the route retrospectively.

## Evaluate, resume and inspect results

Obtain permission to use the site, restore service and model. Set `OPENAI_BASE_URL`, `OPENAI_API_KEY` and `MODEL_NAME`. The first command resets the site, calls the model and may write data. The second resumes the same run. The third reads committed results. Keep `shopping-admin-v4` archives separate from earlier runs. Use the original version to resume v1, v2 or v3.

```bash
.venv/bin/corsi evaluate --config examples/webarena_verified/experiment.yaml --output runs/webarena-demo
.venv/bin/corsi evaluate --resume --output runs/webarena-demo
.venv/bin/python examples/webarena_verified/verdicts.py runs/webarena-demo
```

The official Full set of 812 includes 258 Hard tasks. The adapter checks the pinned non-hard manifest and IDs before loading selected rows. It uses only CORSI's Test entry without a Train or Validation split. Complete rows stay under `preparation/private/`. The target receives the instruction, starting URL and execution settings. Offline grading uses v1.2.3 `TaskSubset`, `WebArenaVerifiedDataReader` and `WebArenaVerifiedEvaluator`. Recheck the data, manifest, source digests and internal APIs before upgrading.

- Keep `target-outputs/` private. It contains task and snapshot identities, repetition, stop reason, submission and HAR (64 MiB limit). The archive keeps selected request headers, Magento message cookies, URLs and structured bodies for grading. It filters known password, token and `form_key` fields and drops HTML, non-object JSON and duplicate parameter copies. It replaces 64-character lowercase hexadecimal Magento keys in URLs and `Referer` headers with 64 zeros to preserve the path format for grading. Business fields, free text and messages can still contain sensitive data.
- `evaluation.recovery.max_retries` controls offline retries on the sealed submission and HAR when evidence loading exceeds the call budget or grading times out with confirmed subprocess cleanup. Retries do not repeat browser actions. The example defaults to zero retries. The grading budget includes evidence loading, cleanup and returning the result. An expired overall deadline cancels the call. Unconfirmed cleanup stops evaluation.
- `grading-evidence/` stores the evaluator version, digests, individual checks and verdict. A normal finish or step limit without a submission passes an empty response to the evaluator. Official `success` scores 1 and `failure` scores 0. Even a correct answer can fail if required network events are missing.
- Reset or browser errors, missing or corrupt evidence, identity mismatches and official `error` results can stop evaluation or leave a task without a verdict. Check `complete`, `valid`, `coverage`, `no_verdict_count` and `judged_mean_score` together. Count zero as a graded failure only for `status=graded`. Plan summaries may include `failure_score=0` placeholders. If the archive is truncated, `verdicts.py` warns on stderr and shows only earlier committed results. These cannot establish completion of the entire run.
