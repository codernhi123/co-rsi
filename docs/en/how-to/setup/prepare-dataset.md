# Use custom QA datasets (JSONL)

This guide explains how to wire local `musique`, `hotpotqa`, `nq`, `triviaqa`, or `searchqa` JSONL datasets into your configuration and verify the generated dataset manifest.

## Applicable scenarios and non-goals

- Applicable: running baselines, frozen transfers, or three-split evolution against your own local JSONL QA files.
- Not applicable: for a guided first run using the built-in SearchQA preset, start with [Evaluate and evolve your first agent](../../tutorial/01-first-evolution.md).

## Prerequisites

- A source or wheel installation plus the runtime environment and model credentials required by your chosen Harness.
- Supply `test` only for baselines or frozen transfers, or `train`, `val`, and `test` for evolution (local OPRO can omit `val`).

## Steps

### 1. Prepare JSONL files matching the schema

Put one question per JSONL line; Co-RSI registers tasks in file order.

| Benchmark | Required fields per line | Default scoring protocol |
| --- | --- | --- |
| `musique` | `id`, `question`, `answerable: true`, `answer`, `answer_aliases`, `paragraphs` (`title`, `paragraph_text`) | `musique_answer_em_f1` |
| `hotpotqa` | `_id` or `id`, `question`, `answer`, `context` (pairs of `[title, sentences]` or parallel `title`/`sentences` arrays) | `hotpot_answer_em_f1` |
| `nq`, `triviaqa` | MRQA v2 fields `qid`, `question`, `answers`, and passage `context` (one question per line) | `text_em_f1` |
| `searchqa` | `id`, `input`, and `answers` (preserving SkillOpt instructions, context, and question delimiters) | `variant: skillopt-hard-f1` or `text-em-f1` |

Example MuSiQue record:

```json
{"id":"q-2","question":"Which city hosted the event?","answerable":true,"answer":"London","answer_aliases":["City of London"],"paragraphs":[{"title":"Event","paragraph_text":"The event took place in London."}]}
```

### 2. Replace `evaluation.benchmark` in your YAML

Split paths resolve relative to the YAML file that declares them. Co-RSI derives counts automatically (and verifies explicit `counts` if provided). Training sampling defaults to `seed: 0`.

```yaml
evaluation:
  benchmark:
    use: musique
    config:
      source: local
      splits:
        test: data/musique-test.jsonl
```

For evaluation only, set `loop.max_attempts: 0` and `orchestrator: {use: evaluation, operators: {}}`, keeping your chosen Harness and runtime settings.

### 3. Run the evaluation

```sh
uv run corsi evaluate --config my-evaluation.yaml --output runs/my-evaluation
```

Set evaluation concurrency to `1` if tasks must be dispatched sequentially.

## Verify success

Inspect `runs/my-evaluation/input/dataset/manifest.json`:

- Exit code `0`, and `manifest.json` records input SHA-256 digests, split member order, scoring protocol, and prepared file hashes.
- Target receives only public questions; reference answers and aliases stay in private grading files, so treat the run directory as containing private answers.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| Count mismatch during prepare | Explicit `counts` does not match JSONL line count | Update `counts` or omit it to derive automatically |
| Adapter digest mismatch on resume | Current Co-RSI version or inputs differ from the original run | Resume with the original Co-RSI version and inputs |
| Schema validation error | Missing required field such as `answerable: true` | Match the table above with one question per line |

## Related references

- [Experiment configuration reference](../../reference/experiment-config.md)
- [Evaluation and comparison](../../explanation/evaluation-and-comparison.md)
