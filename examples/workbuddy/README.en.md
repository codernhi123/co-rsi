# WorkBuddy Office scoring and reward diagnostics

[中文](README.md)

## Compare paired scores

From a CoRSI checkout with the package installed, run the synthetic example without Docker or model access.

~~~bash
python -m corsi.adapters.benchmark.judge.quality examples/workbuddy/pairs.jsonl
~~~

Use one frozen cohort, reference definition and reward version per file. Each JSON line has a unique (task_id, candidate_id) pair. Use separate candidate IDs for repeated attempts. A graded observation has numeric reference and reward values in [0,1]. Set status to missing for confirmed non-delivery or unavailable for grading failure and omit both scores.

- Coverage counts graded and missing rows over all rows. Delivery rate, mean and pass rate exclude unavailable rows and count missing submissions as zero. Pass means a score of 1. The example gives a reference mean of 0.375 and a pass rate of 25%.
- Saturation, distinct scores, MAE, full-score retention and global Spearman correlation use graded pairs only. Ties use average ranks. Undefined values are null.
- Within each task, compare unordered pairs with unequal reference scores. Discriminability is the fraction with different rewards. Correct fraction includes ties in the denominator. Decided accuracy excludes ties. Pair enumeration is quadratic per task.
- Inspect false_full and missed_full with the disagreement IDs. A disagreement alone cannot establish which evaluator made an error.

## Replay frozen submissions

The [allowlist](../../corsi/adapters/benchmark/workbuddy/dataset.py) covers ten single-XLSX development tasks. Replay cannot observe other workspace changes. Use Python 3.12, Docker, a trusted local verifier image with Bash, Python, pytest, openpyxl, pandas, PyYAML and task dependencies, and the [Office v1.0 archive](https://huggingface.co/datasets/tencent/workbuddy-bench) with SHA-256 89d4480b483ca2e0555ba96cc7d73c16c78802b17cd822044d5f7f27ab0558bf. Docker runs offline with read-only inputs and tests. The default user is the non-root caller. Only for rootless Docker, set WORKBUDDY_ROOTLESS=1 and point DOCKER_HOST at the local Unix socket.

**Formal evaluation** uses workbuddy (Rule + official LLM Rubric + finalize_score). Configure the plugin and endpoint below before running this example. For offline regression or ablation only, use workbuddy_rule and remove judge. Do not pool the two reward definitions. Missing judge settings cause an error before scoring.

Set OFFICE_IMAGE to the local image tag, ARCHIVE to the archive path, XLSX to the channel workbook and SELF_SCORE to its self-reward. Relative archive paths resolve against the config directory.
~~~bash
export IMAGE_ID="$(docker image inspect "$OFFICE_IMAGE" --format '{{.Id}}')"
mkdir -p blobs
SHA="$(sha256sum "$XLSX" | cut -d' ' -f1)"
cp "$XLSX" "blobs/$SHA"
cat > office.json <<EOF
{"use":"workbuddy","config":{"judge":{"model":"GLM-5.3","parallelism":3,"timeout":250,"retries":2},"archive":"$ARCHIVE","image":"$IMAGE_ID","tasks":["channel-period-compare-L4-017"]}}
EOF
cat > samples.jsonl <<EOF
{"task_id":"channel-period-compare-L4-017","candidate_id":"run-1","sha256":"$SHA","reward":$SELF_SCORE}
{"task_id":"channel-period-compare-L4-017","candidate_id":"run-2","missing":true}
EOF
python -m examples.workbuddy.replay office.json samples.jsonl blobs > paired.jsonl &&
python -m corsi.adapters.benchmark.judge.quality paired.jsonl
~~~

A missing file, digest mismatch, Docker failure or unavailable judge aborts replay. Only confirmed non-delivery counts as zero. Replay stages all submissions before scoring with PreparationContext and ScoringContext in a temporary directory. For SandboxAgent set handoff_mode to bundle, collect_paths to ["output"] and enable include_inputs (off by default). The workspace is a public_bundle. The adapter verifies sandbox_manifest and sandbox_bundle. Custom Targets can publish a named deliverable. Tasks default to train. An explicit splits map must assign train, val or test to every selected ID. Relabeling development data does not create an independent test set.

## Configure official rubrics for formal evaluation

Formal evaluation uses workbuddy and requires the judge field shown below.

~~~json
{"judge":{"model":"GLM-5.3","parallelism":3,"timeout":250,"retries":2}}
~~~

Install WorkBuddy-Bench and its dependencies in a trusted environment (tested revision a4ef69ca0615a40b442c8f162361ab504b51bc4f). In that separate venv run pip install -e ".[workbuddy]" from this checkout. Set WORKBUDDY_JUDGE_PYTHON to the absolute interpreter path. The child loads the official verifier from the verified dataset. Process isolation separates dependencies and does not sandbox filesystem or network access.

Supply WORKBUDDY_JUDGE_BASE_URL (HTTPS including /v1) and WORKBUDDY_JUDGE_API_KEY through the environment. The OpenAI-compatible endpoint must accept the configured decoding parameters. Enable this mode only when sending instructions, Rule results and extracted evidence to the judge is authorized. A private WORKBUDDY_JUDGE_CACHE directory optionally stores successful verdicts. Cache identity includes task, workbook, item, route, model, decoding and prompt, ignoring Rule elapsed time, timeout, retries and parallelism. The judge receives the original prompt. Rotate the directory when the model behind a name changes.

The workbuddy_rule entry reports the Rule pass fraction as reward. The default workbuddy entry returns rule, rubric and reward using official task weights (85/15 for channel and 80/20 for subscription). Grading failures never fall back to Rule. Average success for the strict all-check pass rate and reward for the mean score. Missing deliveries skip the model.

## Evidence and scope

All 77 historical development workbooks matched archived Rule scores. Of 229 comparable pairs, original GPS produced 11 correct, 208 tied and 10 reversed results. The enhanced version produced 62, 148 and 19 respectively. Global Spearman changed from 0.2555 to 0.2538. Deduplicated workbooks do not estimate execution pass rates.

On two tasks with two attempts per group, checking 167 archived rubric decisions and one missing delivery reproduced mean composite scores of 44.96, 94.78 and 92.87 out of 100 for initial, original GPS and enhanced GPS. Fresh judgments may vary. The bundled sample is synthetic. Reproducing historical results requires the corresponding frozen inputs and scores.
