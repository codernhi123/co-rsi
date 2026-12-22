# GPQA with a single editable skill

[中文](README.md)

**Smoke test (default)** The recipe samples 8 Train, 4 Validation and 4 Test tasks with seed 42. It allows one attempt to edit only `skills/main/SKILL.md`. Use this run to check the workflow. A single answer changes Test accuracy by 25 percentage points, so do not use these scores to claim an improvement. The command below only prepares data.

```sh
python -m corsi prepare --config builtin:gpqa/liteagent.yaml --output runs/gpqa-prepare
```

Preparation verifies the pinned data by SHA-256. Use `--offline` with a populated cache. This step makes no model calls. Keep the dataset cache and prepared splits private.

**Full experiment** Run `python -m corsi run --config builtin:gpqa/liteagent-full.yaml --output runs/gpqa-full --audit-final`. GPQA uses 199/50/198 tasks and 25 attempts. Check the budget first. Timeouts scale with split sizes.

Use Train feedback for edits and compare candidates with their parents on the same Validation tasks. Freeze Test until selection is complete. Never use smoke Test results for tuning. Check `final_complete` before reporting Test scores. Report seeds, repetitions and evaluation coverage.

## Data and scoring

The [GPQA archive by Irving David Rein and collaborators](https://github.com/idavidrein/gpqa/tree/56686c06f5e19865c153de0fdb11be3890014df7) is licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Keep prompts, answers and traces private.

This CO-RSI split reserves all 198 Diamond questions in Main for Test. Of the remaining 250, one has a distractor identical to the correct answer after trimming whitespace. The adapter excludes it, then assigns 199 questions to Train and 50 to Validation by a fixed ID hash. Changing the seed affects sampling and choice order. The example selects four Diamond questions. Only full Test covers all 198.

End with a single letter A–D or a line such as `Final answer: B`. The parser accepts parentheses and common Markdown or LaTeX wrappers. Ambiguous or conflicting answers score zero. Missing grading data raises an error.
