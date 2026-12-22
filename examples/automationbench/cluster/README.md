# AutomationBench Full Cluster Run (56c / 800 GB RAM)

## Fixes Included vs Local Step 6
- Reasoning defaults: `SOLVER_REASONING_EFFORT=high` (local was `low`), `IMPROVER_REASONING_EFFORT=max` (local was `high`).
- `target.runtime.max_tokens`: `65536` (was `32768`), `max_retry_tokens`: `131072` (was `65536`), `timeout`: `900` (was `600`), `execution_timeout`: `920` (was `620`).
- `worker.max_tokens`: `131072` (was `32768`; local `improver=high` hit `32,768/32,768` all-reasoning on `attempt-00000007`), `worker.timeout`: `1500` (was `600`), `loop.stage_timeout`: `1800` (was `900`), `evaluation.total_timeout`: `21600` (was `10800`).
- `loop.budget.token_limit`: `3000000000` (was `500000000`; wide headroom for `solver=high` / `improver=max`).
- `target.runtime.max_turns` / `max_calls`: `100` (was `50`; `2` local episodes hit `50/50`).
- `research_max_briefing_chars`: `1500000` (was `600000`; local `attempt-00000003` serialized JSON hit `601,071`), `history_max_chars`: `1500000` (`3072` queries), `search_tree_chars`: `72000`, `digester_summary_chars`: `36000`, `max_item_chars`: `72000`, `max_skill_chars`: `240000`, `max_prompt_chars`: `3000000`.
- `research_max_report_chars`: `64000` (was `18000`; `1` local report reached `19,434`).
- `paid-run.log`: UTC timestamps on every line, plus `check-health.py` alerts for `>= 90%` of `worker.max_tokens` (including `reasoning_tokens`), `>= max_turns`, and errors.
- Portability: zero hardcoded local paths; `splits.json` preserves the exact `28` train / `12` val / `30` test tasks (note `sales.milestone_celebration` remains flagged in `test_seen_in_prior_smoke`).
- Verify your OpenRouter/provider route supports `max_completion_tokens >= 131072` and advertises `high`/`max` reasoning before launching.

## Concurrency Defaults (Tuned for 56-core Xeon / 800 GB RAM)
- `PROPOSAL_CONCURRENCY=6` (local was `3`)
- `DIGESTER_CONCURRENCY=16` (local was `8`)
- `FRONTIER_QUOTA=24`, `COMPUTE_SLOTS=28`, `TARGET_LIMIT=28`, `WORKER_LIMIT=28` (local was `12`)
- `TEST_WORKERS=12` (runs all `6` domains × `2` versions concurrently during frozen Test)
- OpenRouter rate limits — not CPU/RAM — are the primary bottleneck. Lower `COMPUTE_SLOTS`/`TARGET_LIMIT` on 429s, or raise to `40–48` if clean.

## Cluster Setup & Launch
- Fetch and checkout: `git fetch origin experiment/automationbench-cluster && git checkout experiment/automationbench-cluster`
- Ensure `bwrap` (Bubblewrap) and `flock` are installed on the Linux cluster node.
- Clone AutomationBench at pinned commit `4a8e1061254004d9dac807054eed33fad7d1ff14` and install its locked Python 3.13 environment (`AUTOMATIONBENCH_PYTHON=/path/to/automationbench/.venv/bin/python`).
- Point `CORSI_MODEL_ENV_FILE=/path/to/.env` with `MODEL_NAME`, `WORKER_MODEL_NAME`, `OPENAI_BASE_URL`, `OPENAI_API_KEY`.
- Verify offline prepare first (no paid calls): `AUTOMATIONBENCH_PYTHON=... CORSI_MODEL_ENV_FILE=... ./examples/automationbench/cluster/run-cluster.sh --prepare-only /path/to/stage`
- Launch detached paid run: `nohup env AUTOMATIONBENCH_PYTHON=... CORSI_MODEL_ENV_FILE=... ./examples/automationbench/cluster/run-cluster.sh /path/to/stage >/dev/null 2>&1 &`
- Monitor live health: `uv run --no-sync --offline python examples/automationbench/cluster/check-health.py /path/to/stage`

## Optional Env Overrides
- `SOLVER_REASONING_EFFORT` (default `high`), `IMPROVER_REASONING_EFFORT` (default `max`)
- `TARGET_MAX_TOKENS` (default `65536`), `TARGET_MAX_RETRY_TOKENS` (default `131072`), `TARGET_TIMEOUT` (default `900`), `EXECUTION_TIMEOUT` (default `920`)
- `WORKER_MAX_TOKENS` (default `131072`; lower to `65536` if your OpenRouter route caps completion tokens there), `WORKER_TIMEOUT` (default `1500`), `STAGE_TIMEOUT` (default `1800`)
- `TARGET_MAX_TURNS` (default `100`), `TARGET_MAX_CALLS` (default `100`), `LOOP_TOKEN_LIMIT` (default `3000000000`), `MAX_ATTEMPTS` (default `30`)
- `BLANK_ROOT_NET_PASSES` (default `1`; set `0` if you want tie/partial-credit candidates past the blank root gate), `EVAL_REPETITIONS` (default `1`)
- `PROPOSAL_CONCURRENCY`, `DIGESTER_CONCURRENCY`, `FRONTIER_QUOTA`, `COMPUTE_SLOTS`, `TARGET_LIMIT`, `WORKER_LIMIT`, `TEST_WORKERS`
