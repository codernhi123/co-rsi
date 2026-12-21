# τ³-bench base tasks

[中文](README.md)

Use the direct recipe with `tau_bench` and `TauTarget`. The package is named tau2. The adapter pins [Sierra v1.0.1](https://github.com/sierra-research/tau2-bench/tree/fc0055dc4e0a316c3f83133267fbd6faaa770992) and verifies the SDK, domain files and user simulator. Keep the checkout clean and store the virtual environment and runs outside it. Telecom Full is out of scope.

| Domain | Train | Validation | Test |
|---|---:|---:|---:|
| airline | 20 | 10 | 20 |
| retail | 54 | 20 | 40 |
| telecom or telecom-workflow | 54 | 20 | 40 |
| banking_knowledge | 50 | 20 | 27 |
| Total | 178 | 70 | 127 |

These are custom CO-RSI splits of 375 tasks. Preserve the official test sets for the first three domains. Sort official training IDs by SHA-256 of UTF-8 `corsi-tau3-v1/<native ID>` and take the first 10, 20 and 20 for validation respectively. For banking, sort all 97 IDs and take 20 for validation, 50 for training and 27 for testing. Workflow uses the telecom skill and task pool. Only the agent receives the snapshot prompt, common skill and active domain skill.

## Setup

From the CO-RSI root, configure a separate Python 3.12 environment for Sierra.

```bash
export TAU_TEST_ROOT=/absolute/path/to/tau2-bench
export TAU_TEST_PYTHON=/absolute/path/to/venv/bin/python
git clone --branch v1.0.1 --depth 1 https://github.com/sierra-research/tau2-bench.git "$TAU_TEST_ROOT"
test "$(git -C "$TAU_TEST_ROOT" rev-parse HEAD)" = fc0055dc4e0a316c3f83133267fbd6faaa770992 || exit 1
python3.12 -m venv "$(dirname "$(dirname "$TAU_TEST_PYTHON")")"
"$TAU_TEST_PYTHON" -m pip install -e "${TAU_TEST_ROOT}[knowledge]"
python -m pytest -q tests/unit_tests/adapters/benchmarks/test_tau_bench.py
```

The optional integration test requires both environment variables. It uses the actual isolated interpreter with scripted LiteLLM responses and network connections disabled. One Airline training task exercises three calls, agent-only guidance, official scoring and synthetic token accounting. This checks the integration only.

```bash
d=$(mktemp -d)
cp -R examples/tau_bench/seed "$d/"
sed -e "s|/absolute/path/to/tau2-bench|$TAU_TEST_ROOT|" \
    -e "s|/absolute/path/to/venv/bin/python|$TAU_TEST_PYTHON|" \
    examples/tau_bench/base.template.yaml > "$d/base.yaml"
CORSI_MODEL_API_KEY=offline-placeholder python -m corsi prepare --offline --recipe "$d/base.yaml" --output "$d/prepared"
```

Preparation makes no model requests. For a paid run, configure the worker model, endpoint and credential variable in the copied recipe. Set the target agent_model, user_model, judge_model and provider environment variables. Run `python -m corsi run --recipe "$d/base.yaml" --output "$d/run"` with a fresh output directory.

## Execution and scoring

- Banking uses BM25. Select a subset of domains or replace telecom with telecom-workflow. Voice requires the upstream voice extra, benchmark `mode: voice`, target provider and a realtime agent_model. Voice remains unverified.
- Optimize on Train, select on Validation with simple_hillclimb_gate, and reserve Test for frozen evaluation. The two-task training sample may miss domains. The default per-trial timeout is `3600` seconds (multi-turn Telecom and Banking tasks can take 15–30+ minutes; adjust timeouts for model latency).
- Each Sierra subprocess has 3600 seconds. The outer execution limit is 3660 seconds per task, leaving 60 seconds for startup, cleanup and usage reporting. Preparation and operator calls have a default stage timeout of one hour.
- Each evaluation has a 48-hour limit (`evaluation.total_timeout: 172800`). The entire loop has a 120-hour limit (`loop.total_timeout: 432000`), which can end an evaluation early. At 15 minutes per task, a serial pass takes 17.5 hours for 70 validation tasks or 31.75 hours for 127 test tasks. Adjust both limits for task count, repetitions, measured latency and concurrency. Allow time for repeated validation, selection and optimization.
- A usage file over 4 KiB marks usage incomplete. A trial result over 64 KiB stops evaluation. Trial results contain only the reward, termination reason, message count and numeric reward components.
- Each repetition uses run_simulation with EvaluationType.ALL and binds the receipt to snapshot, task, split, seed, repetition and judge model. Prepare and execute again for older receipts. Mean reward weights domains by task count. It differs from pass^k. Match tasks, modality, retrieval, models including judges, dependencies, seeds and repetitions across runs.
- Agent errors fail one item. Infrastructure faults, timeouts, user errors, invalid receipts and missing rewards stop evaluation. Inspect valid, failure_scored and score_source to distinguish fallback scores from official zeros. Whole trials are never automatically retried. Errors report fixed categories, exit codes or timeout durations without raw logs.

## Metering

Missing or inconsistent token totals mark usage incomplete while preserving observed counters. Archive failures stop evaluation and carry known usage in the error.

Target and Benchmark `judge_model` values must match, and the model is part of the evaluation runtime identity. `judge_model` selects the LiteLLM model for Sierra natural-language assertions and defaults to the upstream `gpt-4.1-2025-04-14`. Configure provider credentials and routing for that model. The judge runs during target execution and is included in the target's external usage; the benchmark grade method only validates the receipt and makes no model calls.

External metering aggregates observable LiteLLM input and output tokens across agent, user and judges using the same entry point. Each call checkpoints counters locally. Failures return partial observations when available. CO-RSI checks settled known tokens against its budget. Missing counters, default zeros and voice usage are incomplete. SDK retries, interrupted processes and realtime audio may incur unobserved charges. Set provider-side spending caps because aggregate usage across models has no reliable monetary rate.

Single Telecom or Banking tasks can consume ~280k–370k tokens; avoid setting low soft `token_limit` caps (such as 150k) when running multi-domain evaluations.

## Verified smoke baseline

An end-to-end smoke check across 1 fixed Train task per domain (`seed=42`, `DeepSeek-V4.1-Flash-1017` for both agent and user simulator, Sierra v1.0.1) produced 4/4 valid trials, 3/4 passed, mean reward `0.75`, 108 model calls, and 805,687 tokens total. This verified execution, tool interaction, official grading, and metering only (Full, Validation, Test, and RSI evolution were not run).

| Domain | Reward | Official check | Calls | Tokens |
| --- | ---: | --- | ---: | ---: |
| Airline | 1.0 | COMMUNICATE, DB passed | 21 | 106,478 |
| Retail | 1.0 | DB passed | 11 | 49,044 |
| Telecom | 1.0 | ENV_ASSERTION passed | 52 | 364,635 |
| Banking Knowledge | 0.0 | DB failed (submitted 3/4 cashback disputes; real task failure) | 24 | 285,530 |
