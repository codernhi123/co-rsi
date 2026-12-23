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
