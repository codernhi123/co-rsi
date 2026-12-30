# WorkBuddy-Bench Office v1.0 (experimental)

[中文](README.md)

## Migration and runs

The `workbuddy`, `workbuddy_rule` and `examples.workbuddy.replay` entries were removed. Use `workbuddy_office`; replace `tasks` with `config.task_ids`, `judge` with `config.judge_model`, and drop `scoring` and `splits`. Use `variant: rule` alongside `use` without a judge for regression. Keep old runs with their original code and environment for inspection or resume. Start migrated configurations in new directories.

Run from the checkout on Linux with CO-RSI, Python 3.12+, Git and Docker supporting builds and snapshots. The first run downloads the [Office archive](https://huggingface.co/datasets/tencent/workbuddy-bench), or set `evaluation.benchmark.config.archive` relative to the YAML. Keep the verified dataset private. Build `workbuddy-office-agent:local` with an empty `/workspace`, Bash, tar, gzip, git, Python and task dependencies including openpyxl, pandas, python-docx and python-pptx. Set `target.runtime.agent_argv` to your executable and arguments. The example command `/opt/agent/run` must read `/workspace/instruction.md` and `/workspace/prompts/system.md` and save the required outputs. Use `handoff_mode: snapshot`, not a bundle. The examples run offline by default.

For [JiuwenSwarm](jiuwenswarm/README.md), build from the full checkout. Set `OPENAI_BASE_URL`, `OPENAI_API_KEY`, `MODEL_NAME` and, for GEPA, `WORKER_MODEL_NAME` on the host. The model gateway needs `max_calls` but no `allowed_domains`. The generic command defaults to `agent_argv: [/opt/jiuwenswarm/run-sandbox]` and `timeout: 600` seconds; override either in `target.runtime`.

[eval50.yaml](eval50.yaml) evaluates all 50 test tasks. Only `mode: eval50` accepts `task_ids` (1–50 unique IDs, test only, `max_attempts: 0`). [evolution.yaml](evolution.yaml) uses 30/10/10 train/validation/test tasks and one GEPA attempt. Compare only identical splits and scoring variants.

```sh
corsi plan --config examples/workbuddy_office/eval50.yaml
corsi evaluate --config examples/workbuddy_office/eval50.yaml --output runs/office-eval50
corsi report --output runs/office-eval50
```

```sh
corsi plan --config examples/workbuddy_office/evolution.yaml
corsi run --config examples/workbuddy_office/evolution.yaml --output runs/office-gepa --audit-final
corsi report --output runs/office-gepa
```

Check completion, selected version, audit and failures. The examples explicitly use `variant: rule` (`rules_score`); the default is `composite` (`composite_score`, also reporting `rules_score` and `judge_score`). `score` aliases the selected metric.

## Composite scoring and cost

Set `evaluation.benchmark` as below and adapt the endpoint and model. Install the judge in a separate trusted virtual environment. Inject `WORKBUDDY_JUDGE_API_KEY` through host secret management.

```yaml
use: workbuddy_office
variant: composite
config:
  mode: eval50
  image: workbuddy-office-agent:local
  judge_model: {model: GLM-5.3, parallelism: 3, timeout: 250, retries: 2, max_calls: 100, max_tokens: 16384}
```

```sh
python -m venv /opt/office-judge
export WORKBUDDY_JUDGE_PYTHON=/opt/office-judge/bin/python
"$WORKBUDDY_JUDGE_PYTHON" -m pip install "harbor @ git+https://github.com/harbor-framework/harbor.git@v0.18.0" "workbuddy-bench @ git+https://github.com/Tencent/WorkBuddy-Bench.git@1bcd5f6de61504e2684073a0b79bbb4ffe4dbdac" -e '.[workbuddy]'
export WORKBUDDY_JUDGE_BASE_URL=https://api.openai.com/v1
```

Use an absolute `WORKBUDDY_JUDGE_PYTHON` and an HTTPS OpenAI-compatible `WORKBUDDY_JUDGE_BASE_URL`. The child loads the verified dataset plugin. Process isolation separates dependencies, not filesystem or network access. Authorize transmission of instructions, rule results and extracted evidence first. Optionally set `WORKBUDDY_JUDGE_CACHE` to a private cache directory; rotate it when the model behind a name changes.

Grading has a 600-second timeout in the examples. Confirmed missing submissions skip the judge. Failures never fall back to rules. Retries, repairs and resumed runs may incur charges; `token_usage` is not a bill. Rule-only runs can still incur Agent and Worker costs. Per-call limits are not a global budget. Set service-side spending limits and allow for image, snapshot and container costs.

## Replay frozen submissions

The ten single-XLSX development tasks in [replay.py](replay.py) use the same verifier on a fresh task image, without running an Agent or observing other workspace changes. Set `OFFICE_IMAGE` to the base image, `ARCHIVE` to the local archive path relative to the JSON config, `XLSX` to the channel workbook and `SELF_SCORE` to its candidate reward. For a rule-only replay add `"variant":"rule"` beside `use` and remove `judge_model`.

~~~bash
mkdir -p blobs
SHA="$(sha256sum "$XLSX" | cut -d' ' -f1)"
cp "$XLSX" "blobs/$SHA"
cat > office.json <<EOF
{"use":"workbuddy_office","config":{"mode":"eval50","timeout":600,"judge_model":{"model":"GLM-5.3","parallelism":3,"timeout":250,"retries":2},"archive":"$ARCHIVE","image":"$OFFICE_IMAGE","task_ids":["channel-period-compare-L4-017"]}}
EOF
cat > samples.jsonl <<EOF
{"task_id":"channel-period-compare-L4-017","candidate_id":"run-1","sha256":"$SHA","reward":$SELF_SCORE}
{"task_id":"channel-period-compare-L4-017","candidate_id":"run-2","missing":true}
EOF
python -m examples.workbuddy_office.replay office.json samples.jsonl blobs > paired.jsonl &&
python -m corsi.adapters.benchmark.judge.quality paired.jsonl
~~~

A missing file, digest mismatch, inconsistent delivery receipt or grading error aborts the batch. Earlier requests may still be billed.

## Compare paired scores

From a CoRSI checkout with the package installed, run the synthetic example without Docker or model access.

~~~bash
python -m corsi.adapters.benchmark.judge.quality examples/workbuddy_office/pairs.jsonl
~~~

Use one frozen cohort, reference definition and reward version per file. Each JSON line has a unique (task_id, candidate_id) pair. Use separate candidate IDs for repeated attempts. A graded observation has numeric reference and reward values in [0,1]. Set status to missing for confirmed non-delivery or unavailable for grading failure and omit both scores.

- Coverage counts graded and missing rows over all rows. Delivery rate, mean and pass rate exclude unavailable rows and count missing submissions as zero. Pass means a score of 1. The example gives a reference mean of 0.375 and a pass rate of 25%.
- Saturation, distinct scores, MAE, full-score retention and global Spearman correlation use graded pairs only. Ties use average ranks. Undefined values are null.
- Within each task, compare unordered pairs with unequal reference scores. Discriminability is the fraction with different rewards. Correct fraction includes ties in the denominator. Decided accuracy excludes ties. Pair enumeration is quadratic per task.
- Inspect false_full and missed_full with the disagreement IDs. A disagreement alone cannot establish which evaluator made an error.
