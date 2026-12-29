# Offline Mind2Web action prediction

[中文](README.md)

The [Recipe](recipe.yaml) binds the adapter directly. It predicts one action at a time with annotated history. It uses only the official Train split for development and internal validation. No browser, container, API credentials, model or official Test data are needed.

## Run from the repository root

If the environment and local shard are ready, run the last command alone.

```bash
uv sync --frozen
source .venv/bin/activate
mkdir -p .cache/mind2web
base=https://huggingface.co/datasets/osunlp/Mind2Web/resolve/17ece8eb89862368edc0cc806acee6fca5163474/data/train
curl -fL "$base/train_10.json" -o .cache/mind2web/train_10.json
python -m examples.mind2web.run
```

Shard 10 is about 27 MiB and contains 9 trajectories with 49 steps. Each invocation creates a fresh directory under the data directory, checks the source SHA-256, writes a private projection, runs `corsi prepare` and evaluates the recorded snapshot with `--split val`. Expect `status=scored`, 13/13 steps and 2/2 trajectories. For a read-only check, use `python -m examples.mind2web.summarize OUTPUT internal-val` with the reported output path.

The website holdout needs two websites in one domain. The extra range below contains two complete annotations from shard 0 with a separately pinned digest. Use a server supporting byte ranges.

```bash
python -m examples.mind2web.run --mode cross_domain
curl -fL --range 0-7522509 --max-filesize 7522510 "$base/train_0.json" -o .cache/mind2web/train_0.prefix
python -m examples.mind2web.run --mode cross_website --include-prefix
```

Use `--directory DIR --shards 0 10` for other local full Train shards. The prefix and full shard 0 overlap and cannot be combined. For direct Recipe use, run `python -m corsi.adapters.benchmark.mind2web.data .cache/mind2web` to generate its default input. Keep data, answers and run archives private.

## Internal partitions and predictions

Within each parent group, sort children by a SHA-256 digest of the seed (42 by default), parent and child. For two or more children, hold out the first fifth rounded down, with a minimum of one. Singletons stay in development. Preparation rejects an empty holdout or overlapping public steps.

| Mode | Parent | Held-out unit |
| --- | --- | --- |
| `cross_task` | Website | Case-folded task with whitespace normalized |
| `cross_website` | Domain | Website |
| `cross_domain` | Entire pool | Domain |

Each trajectory stays together. Modes are independent experiments and can overlap. Compare on the same frozen partition only.

The [example candidate](seed/run.py) chooses the best lexical match and always predicts CLICK. Only `run.py` is editable. Local commands run as the current user, so use trusted candidates. The first line of `public_input.prompt` specifies the answer format. The JSON below it contains the task, up to five previous actions and current candidate HTML snippets. Attributes and text are each capped at 120 characters. The union of positive and negative candidates receives one-based IDs in cleaned DOM order. Large pages may require long contexts. Target flags, current labels and future steps stay private. Return one JSON object such as `{"element":3,"op":"TYPE","value":"London"}`.

## Scores

The adapter follows the [official multiple-choice scorer](https://github.com/OSU-NLP-Group/Mind2Web/blob/33bd95caeee7bba22dd08ecc935845e15c5e5dc7/src/action_prediction/metric.py) for the final selection. It omits MindAct's DeBERTa ranking and elimination rounds and never loads the mixed-split ranking file. These results describe the local candidate and JSON protocol.

- Element accuracy accepts any positive candidate. Operation F1 compares case-sensitive sets of whitespace tokens from the operation and first value line. CLICK has an empty reference value. A wrong but valid selection still receives independent operation credit.
- Step success requires a correct element and F1 of 1. No positives, invalid JSON or an invalid ID yield three zeros for a completed prediction. A valid ID with an invalid operation can still earn element credit.
- CORSI's primary `step_sr` is micro-averaged over steps. The summary reports `macro` by averaging within trajectories first and weighting trajectories equally. `trajectory_sr` requires every step to succeed. Repetitions are grouped separately.
- The summary checks one committed evaluation against the entire prepared split. Missing grades, incomplete evidence and failures withhold scores and expose coverage under `steps` and `trajectories`. A committed report is required. The launcher exits with code 1 after printing a `no-score` summary. If the archive ends with a partial record, the summary reads the committed prefix and sets `complete_read=false` with a `warning`.

[Deng et al., Mind2Web](https://arxiv.org/abs/2306.06070) released the [dataset](https://huggingface.co/datasets/osunlp/Mind2Web) under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) and their code under MIT. Follow the [upstream research and redistribution guidance](https://github.com/OSU-NLP-Group/Mind2Web) and keep unpacked data offline.
