# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read judged scores from committed WebArena reports without changing CORSI publication formats."""

import argparse
import json
import warnings

from corsi.report.reporting import committed_evaluation, read_report, run_directory

FIELDS = (
    "evaluation_id", "split", "complete", "planned", "valid", "coverage",
    "judged_mean_score", "no_verdict_count", "not_started",
)


def verdicts(root):
    report = read_report(run_directory(root))
    if not (report["recipe"]["grader"] or "").startswith("webarena-verified:"):
        raise ValueError("Expected a prepared WebArena-Verified run")
    if not report.get("complete_read"):
        message = "Archive read is incomplete. Only earlier committed evaluations are shown."
        warnings.warn(message, RuntimeWarning, stacklevel=2)
    for row in report["evaluations"]:
        evaluation = committed_evaluation(root, report, row["evaluation_id"])
        if evaluation is None:
            raise ValueError("Missing committed evaluation report")
        if not all(name in evaluation for name in FIELDS):
            raise ValueError("Incomplete committed evaluation report")
        yield {name: evaluation.get(name) for name in FIELDS}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    results = list(verdicts(parser.parse_args().run))
    if not results:
        parser.error("No committed evaluation. No score is available.")
    print(json.dumps(results, indent=2, allow_nan=False))
