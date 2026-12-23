# AutomationBench Full Cluster Run (56c / 800 GB RAM)

## Fixes Included vs Local Step 6 & First Cluster Run
- Reasoning defaults: `SOLVER_REASONING_EFFORT=high`, `IMPROVER_REASONING_EFFORT=max`.
- `target.runtime.max_tokens`: `65536`, `max_retry_tokens`: `131072`, `timeout`: `900`, `execution_timeout`: `920`.
- `worker.max_tokens`: `131072`, `worker.timeout`: `1800` (was `1500`; reduces proposal timeouts at `improver=max`), `loop.stage_timeout`: `2400` (was `1800`), `evaluation.total_timeout`: `21600`.
- `loop.budget.token_limit`: `4000000000` (was `3000000000`; gives Held-out Val comfortable headroom after 56 Train attempts).
- `WINDOW_SIZE`: defaults to `COMPUTE_SLOTS` (so raising `COMPUTE_SLOTS=48` widens the sliding window automatically).
- `target.runtime.max_turns` / `max_calls`: `100`.
- `research_max_briefing_chars`: `1500000`, `history_max_chars`: `1500000` (`3072` queries), `search_tree_chars`: `72000`, `digester_summary_chars`: `36000`, `max_item_chars`: `72000`, `max_skill_chars`: `240000`, `max_prompt_chars`: `3000000`, `research_max_report_chars`: `64000`.
- Held-out Val uses whole-split requests with `parallelism=len(val_tasks)` inside Wallace, preserving Co-RSI's formal validation checks while running all Val tasks concurrently per `(candidate, rep)`.
- Frozen Test (`compare-frozen.py`) defaults to `FROZEN_TEST_REPS=4` and shards by `(version, task_id, rep)` (`240` shards for `2 × 30 × 4`) across `TEST_WORKERS=48`, reporting `Solved (>=3/4)`, `Runs Passed`, `mean_partial_credit`, and per-domain rollups (without `first_time_29`).
- `paid-run.log`: UTC timestamps on every line, plus `check-health.py` alerts for `>= 90%` of `worker.max_tokens`, `>= max_turns`, and errors.
- Portability: zero hardcoded local paths; `splits.json` preserves the exact `28` train / `12` val / `30` test tasks.
- Verify your OpenRouter/provider route supports `max_completion_tokens >= 131072` and advertises `high`/`max` reasoning before launching.

## Concurrency & Wallace Defaults (FlashRSI-Parity, 56-core Xeon / 800 GB RAM)
- `TASK_EPISODES=4` (keeps `evaluation.repetitions: 1` unconditionally; Wallace's gap rule manages multi-episode triage)
- `BLANK_ROOT_NET_PASSES=2`, `HELD_OUT_TOP_K=5`, `HELD_OUT_EPISODES=4`, `FROZEN_TEST_REPS=4`
- `MAX_ATTEMPTS=56`, `WINDOW_SIZE=${COMPUTE_SLOTS}` (default `30`)
- Proposer / researcher caps (matching true Wallace `recipe.yaml`): `PROPOSER_MAX_ITERATIONS=60`, `PROPOSER_WARNING_TURNS=5`, `MAX_RESEARCH_CALLS=12`, `RESEARCH_MAX_ITERATIONS=20`, `RESEARCH_WARNING_TURNS=3`, `MAX_TRANSPORT_RETRIES=4`
- `PROPOSAL_CONCURRENCY=12`, `DIGESTER_CONCURRENCY=16`
- `FRONTIER_QUOTA=30`, `COMPUTE_SLOTS=30`, `TARGET_LIMIT=30`, `WORKER_LIMIT=30`
- `TEST_WORKERS=48` (shards all `2 × 30 × FROZEN_TEST_REPS` episodes across workers)
- OpenRouter rate limits — not CPU/RAM — are the primary bottleneck. Lower `COMPUTE_SLOTS`/`TARGET_LIMIT` on 429s, or raise to `40–48` if clean.

## Cluster Setup & Launch
- Fetch and checkout: `git fetch origin feat/E2E-test && git checkout feat/E2E-test`
- Install the Co-RSI environment with the `openjiuwen` optional extra (required since upstream `7d81665a` moved `openjiuwen` out of base dependencies):
  `uv sync --locked --extra openjiuwen`
- Ensure `bwrap` (Bubblewrap) and `flock` are installed on the Linux cluster node (see below for rootless Docker if unprivileged user namespaces are blocked on the host).
- Clone AutomationBench at pinned commit `4a8e1061254004d9dac807054eed33fad7d1ff14` and install its locked Python 3.13 environment (`AUTOMATIONBENCH_PYTHON=/path/to/automationbench/.venv/bin/python`).
- Point `CORSI_MODEL_ENV_FILE=/path/to/.env` with `MODEL_NAME`, `WORKER_MODEL_NAME`, `OPENAI_BASE_URL`, `OPENAI_API_KEY`.
- Verify offline prepare first (no paid calls): `AUTOMATIONBENCH_PYTHON=... CORSI_MODEL_ENV_FILE=... ./examples/automationbench/cluster/run-cluster.sh --prepare-only /path/to/stage`
- Launch detached paid run: `nohup env AUTOMATIONBENCH_PYTHON=... CORSI_MODEL_ENV_FILE=... ./examples/automationbench/cluster/run-cluster.sh /path/to/stage >/dev/null 2>&1 &`
- Monitor live health: `uv run --no-sync --offline python examples/automationbench/cluster/check-health.py /path/to/stage`

## Rootless Docker + Bubblewrap (Restricted Cluster Nodes)
If the cluster host lacks `bwrap` or blocks unprivileged user namespaces (`unshare -Ur /bin/true` fails with `Operation not permitted`), run inside a rootless Docker container built from `ubuntu:24.04` with `bubblewrap`, `flock`, and `git` installed:
```bash
docker run --rm -it \
  --name corsi-ab-e2e \
  --security-opt seccomp=unconfined \
  --security-opt apparmor=unconfined \
  -v /data/$USER:/data/$USER \
  -w /data/$USER \
  corsi-ab-runner:latest bash
```
Keep `TMPDIR`, `XDG_*`, `UV_*`, and `HF_HOME` pointed under `/data/$USER` so all caches, snapshots, and run artifacts stay in your quota directory. Verify `bwrap --unshare-user --unshare-pid --unshare-net --ro-bind / / /bin/true` succeeds inside the container before launching.

## Optional Env Overrides
- `SOLVER_REASONING_EFFORT` (default `high`), `IMPROVER_REASONING_EFFORT` (default `max`)
- `TARGET_MAX_TOKENS` (default `65536`), `TARGET_MAX_RETRY_TOKENS` (default `131072`), `TARGET_TIMEOUT` (default `900`), `EXECUTION_TIMEOUT` (default `920`)
- `WORKER_MAX_TOKENS` (default `131072`; lower to `65536` if your OpenRouter route caps completion tokens there), `WORKER_TIMEOUT` (default `1800`), `STAGE_TIMEOUT` (default `2400`)
- `TARGET_MAX_TURNS` (default `100`), `TARGET_MAX_CALLS` (default `100`), `LOOP_TOKEN_LIMIT` (default `4000000000`), `MAX_ATTEMPTS` (default `56`), `WINDOW_SIZE` (default `COMPUTE_SLOTS`)
- `TASK_EPISODES` (default `4`), `BLANK_ROOT_NET_PASSES` (default `2`), `HELD_OUT_TOP_K` (default `5`), `HELD_OUT_EPISODES` (default `4`), `FROZEN_TEST_REPS` (default `4`)
- `PROPOSER_MAX_ITERATIONS` (default `60`), `PROPOSER_WARNING_TURNS` (default `5`), `MAX_RESEARCH_CALLS` (default `12`), `RESEARCH_MAX_ITERATIONS` (default `20`), `RESEARCH_WARNING_TURNS` (default `3`), `MAX_TRANSPORT_RETRIES` (default `4`)
- `PROPOSAL_CONCURRENCY`, `DIGESTER_CONCURRENCY`, `FRONTIER_QUOTA`, `COMPUTE_SLOTS`, `TARGET_LIMIT`, `WORKER_LIMIT`, `TEST_WORKERS` (default `48`)
