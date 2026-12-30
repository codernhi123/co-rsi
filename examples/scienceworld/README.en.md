# ScienceWorld interactive science tasks

[中文](README.md) · [Paper](https://aclanthology.org/2022.emnlp-main.775/) · [Upstream code and Apache-2.0 license](https://github.com/allenai/ScienceWorld/tree/1.2.3)

The [recipe](recipe.yaml) gives LiteAgent an [experiment skill](seed/skills/scienceworld/SKILL.md) and a `scienceworld_step` tool for one action and observation at a time. Use Train traces to refine planning and error recovery, then compare skills on the same Val tasks. This example evaluates the initial snapshot without optimization.

## Setup and offline checks

Run from the repository root on Linux or macOS. ScienceWorld is available in this checkout only. The example catalog does not provide it through `corsi example show` or `corsi example fetch`. Initial installation requires a package index or a populated cache. A separate Python 3.12 environment gets its JVM from `jdk4py`. No system Java, container or external data service is required.

```bash
uv sync --frozen --python 3.12
V=examples/scienceworld/.venvs/scienceworld
uv venv --python 3.12 "$V"
uv pip install --python "$V/bin/python" -r corsi/adapters/benchmark/scienceworld/requirements.txt
uv pip check --python "$V/bin/python"
```

Four tests run the official simulator locally without model credentials. The first checks partial credit and terminal errors on Train. The second compares two fresh JVM replays of a 100-action Train episode across rooms. The last two drive LiteAgent with a scripted local provider. One completes a Train task and verifies full credit on replay. The other interrupts Val after the execution is sealed, then checks recovery and repeated reads. To reuse an installed environment, set `CORSI_SCIENCEWORLD_PYTHON` to its interpreter. Expect four passes. Skips indicate that the runtime remains unverified.

```bash
uv run --no-sync pytest -q tests/system_tests/examples/scienceworld/test_scienceworld_live.py
```

## Evaluate Val with a model

Set `MODEL_NAME`, `OPENAI_BASE_URL` and `OPENAI_API_KEY` in the local environment for a Chat Completions service with tool calling. `--offline` covers data preparation. Model calls may incur charges. The commands print a temporary directory. Use a new persistent directory for `OUT` if you need to retain the run.

```bash
set -eu
OUT="$(mktemp -d)"
OUT="$(cd "$OUT" && pwd -P)"
echo "$OUT"
uv run --no-sync python -m corsi prepare --offline --config examples/scienceworld/recipe.yaml --output "$OUT/experiment"
uv run --no-sync python -m corsi prepare --offline --recipe "$OUT/experiment/input/recipe.yaml" \
  --output "$OUT/run" --format json > "$OUT/prepared.json"
ROOT="$(uv run --no-sync python -c 'import json,sys; print(json.load(sys.stdin)["root_id"])' < "$OUT/prepared.json")"
uv run --no-sync python -m corsi evaluate --output "$OUT/run" --snapshot "$ROOT" \
  --split val --evaluation-id scienceworld-val --format json
```

Keep `OUT` and the simulator environment after an interruption. Repeat the last command with the same `ROOT` and evaluation ID to reuse sealed executions. Reserve Test for the final audit. Direct `evaluate --config` defaults to Test.

## Tasks and scoring

- The [ScienceWorld 1.2.3](https://pypi.org/project/scienceworld/1.2.3/) wheel SHA-256 is `e9737b9d099bfaad90ef053ad6ac1d795e2063ed320efdfc0e9d9c8b5bebf419`. Each launch checks package versions, SDK files and the JAR digest `f4e1fdce0cdabe1bab7128a7e78ea820210d9db3c28d7272bcbbc3f3a1c5f0d7`. JPype connects to a JVM in a supervised disposable process and retains the official `load/reset/step` methods.
- Preparation verifies the official variation order for 30 families. Train, Dev (Val) and Test have 3,592, 1,796 and 1,819 disjoint family/variation pairs. Each split takes a prefix ordered by a SHA-256 hash of seed, split and game record. The example selects 2/1/1 `find-plant` tasks with seed 42. Omit `families` to sample across all families. Use `counts: {train: all, val: all, test: all}` to select every variation in the chosen families. A private manifest binds the protocol, order and sampling settings.
- Simplifications and gold path generation are disabled. The model sees the task, observation and inventory. Submit one printable command of 1–512 characters per call. In addition to the official `envStepLimit=100`, CO-RSI caps episodes at 100 actions including invalid commands and free queries. Stop at the first terminal condition.
- The HTTP endpoint rejects duplicate JSON keys in the request body. LiteAgent first parses the model's tool arguments into a dictionary, keeping the last value for a repeated `action` key. The receipt records only executed actions and cannot recover discarded keys.
- A fresh process replays sealed actions and checks the task, snapshot, repetition and a digest of per-step state, final score, step counts and completion flag. Observation and inventory text are audited separately. Following the [official example](https://github.com/allenai/ScienceWorld/blob/1.2.3/examples/random_agent.py#L108-L126), the final `info["score"]` is floored at zero for aggregation. Replay evidence retains the raw value. `score` is the equally weighted episode mean in points (0–100). Self-reported scores, step rewards and intermediate peaks do not count.
- A valid zero has `score_source=graded`. A zero assigned for execution failure has source `failure`. Check `valid`, `failure_scored` and `coverage`. The recipe uses `failure_policy: stop`. Investigate simulator errors, digest changes and replay divergence before reporting results. Incomplete coverage does not establish a benchmark score.

ScienceWorld 1.2.3 may list paint cups of the same material in different orders. New receipts enforce the task description, each action, score, move count and completion flag, and the final state. Differences confined to observation or inventory text do not stop grading. Inspect `verbatim_match`, `original_trace` and `replay.trace` in `scienceworld-replay.json` before reporting results. Text differences may go beyond ordering. Older receipts still require a verbatim match.
