# MBPP with a single editable skill

[中文](README.md)

**Smoke test (default)** The recipe samples 8 Train, 4 Validation and 4 Test tasks with seed 42. It allows one attempt to edit only `skills/main/SKILL.md`. Use this run to check the workflow. A single answer changes Test accuracy by 25 percentage points, so do not use these scores to claim an improvement. The command below only prepares data.

```sh
python -m corsi prepare --config builtin:mbpp/liteagent.yaml --output runs/mbpp-prepare
```

Preparation verifies the pinned data by SHA-256. Use `--offline` with a populated cache. This step makes no model calls. Keep the dataset cache and prepared splits private.

**Full experiment** Run `python -m corsi run --config builtin:mbpp/liteagent-full.yaml --output runs/mbpp-full --audit-final`. MBPP uses 371/90/500 tasks and 47 attempts. Check the budget first. Timeouts scale with split sizes.

Use Train feedback for edits and compare candidates with their parents on the same Validation tasks. Freeze Test until selection is complete. Never use smoke Test results for tuning. Check `final_complete` before reporting Test scores. Report seeds, repetitions and evaluation coverage.

## Data and scoring

Use [Google's original MBPP](https://github.com/google-research/google-research/tree/70cd6b999d08b56034854e5db1a6fbc1b4853c05/mbpp). The adapter skips examples 1–10, reserves IDs 11–510 for Test and 511–600 for Validation, and uses IDs 601–974 for Train except 602, 704 and 872, whose prompts overlap Test. The resulting pools contain 371, 90 and 500 tasks respectively in Train, Validation and Test.

Return complete Python source including imports. The model receives the problem statement and function signature. All three private `test_list` checks must pass. The grader omits `challenge_test_list`. Compare results only with runs using the same test visibility and scoring protocol.

Before preparation, start local Docker and provision the platform-specific Python 3.12 image below. Grader v2 records the image ID and runner digest, rejects drift and requires fresh preparation for old runs. No automatic pull or host execution. Each submission uses a separate resource-limited container without networking. Unconfirmed cleanup stops grading without automatic retry. Tree tasks provide Node. The worker normalizes container subclasses recursively. The supervisor compares Python literals only (1 MiB total). Use only for controlled evaluations.

- ARM64 `python@sha256:d85015f061f0c189e6cc615135bf107d344b9eedcfaaf9d13c45aca0377c6a35`
- AMD64 `python@sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217`

## MBPP+ after skill selection

With the unified package, use `python -m corsi.adapters.benchmark.mbppplus` for the CLI. Update older scripts and Recipe module paths before starting a new run.

Freeze the skill before generating answers to the [EvalPlus v0.2.0](https://github.com/evalplus/mbppplus_release/releases/tag/v0.2.0) prompts.
The default `mbpp_test` scope selects 224 IDs from the original Test range. Three entry points differ, so do not simply relabel old answers.
Use `--scope full` for a separate 378-task run. It shares 107 Train and 39 Val IDs with the original recipe. Keep both commands on the same scope.

```sh
curl -fL https://github.com/evalplus/mbppplus_release/releases/download/v0.2.0/MbppPlus.jsonl.gz -o MbppPlus.jsonl.gz &&
gzip -dc MbppPlus.jsonl.gz > MbppPlus.jsonl &&
python -m corsi.adapters.benchmark.mbppplus --dataset MbppPlus.jsonl --export-prompts --output prompts.jsonl
```

Expose only prompts.jsonl to the generator. Official public examples remain in the prompt. Keep the source dataset private.
Generate one JSON object per line with task_id and solution (complete Python source including imports, no Markdown).
Each solution is limited to 1 MiB of UTF-8 source. The CLI checks all answers before starting Docker or creating the report and identifies oversized lines. Each batch uses one runner snapshot whose digest appears in the summary.

MBPP+ and HumanEval+ pass private requests to the container through stdin. The CLI still reads answers from `--solutions`. To resume an older run, keep the original runner and image. If the runner digest changed, prepare a new run in a separate directory.
Use a local Linux Docker image with Python, GNU timeout and evalplus==0.3.1 with dependencies. The supervisor runs as container UID 0 with SETUID, SETGID and KILL for cross-UID timeout cleanup. Use trusted reference code only, as it runs under the supervisor UID. OpenBLAS and OpenMP each use one thread. Each spawned worker drops supplementary groups and switches to UID/GID 65534. A failed identity, capability or NoNewPrivs check stops grading before the candidate runs. The runner digest covers both the entry point and the shared worker. Prepare a new run when upgrading from either version of the single-file runner. EvalPlus still compares expected values in the candidate process. Use only for controlled model outputs.

```sh
python -m corsi.adapters.benchmark.mbppplus --dataset MbppPlus.jsonl --image corsi-evalplus:0.3.1 --solutions answers.jsonl --output scores.jsonl
```

Each solution is checked against both suites. Report base_pass (EvalPlus base), plus_pass (additional only) and correct (both) separately from Google MBPP.
Mbpp/793 follows EvalPlus empty-suite semantics. The final summary reports coverage and means over scored tasks.
Partial coverage exits with code 2. Infrastructure failures abort without a summary. Existing files are never overwritten.
For a test-only Recipe use module `corsi.adapters.benchmark.mbppplus.benchmark`, name `MBPPPlus` and config fields dataset, image and scope.
