"""Image-side EvalPlus 0.3.1 test kernel; never import on the host to run code."""

import json
import os
import sys
from importlib.metadata import version


def main():
    if version("evalplus") != "0.3.1":
        raise RuntimeError("Expected EvalPlus 0.3.1")
    from evalplus.eval import untrusted_check
    from evalplus.gen.util import trusted_exec

    with open("/input/request.json") as stream:
        payload = json.load(stream)
    # Read the private payload before dropping privileges. Candidate processes
    # cannot reopen its owner-only host file through the read-only mount.
    os.setgroups([])
    os.setgid(65534)
    os.setuid(65534)
    row, solution = payload["row"], payload["solution"]
    outcomes = {}
    for suite in ("base", "plus"):
        inputs = row[suite + "_input"]
        expected, times = trusted_exec(
            row["prompt"] + row["canonical_solution"], inputs, row["entry_point"], record_time=True
        )
        status, details = untrusted_check(
            "humaneval",
            solution,
            inputs,
            row["entry_point"],
            expected,
            row["atol"],
            times,
            fast_check=False,
            min_time_limit=1.0,
            gt_time_limit_factor=4.0,
        )
        outcomes[suite] = dict(status=status, total=len(inputs), passed=int(sum(details)))
    json.dump(
        dict(schema="humanevalplus.native.v1", task_id=row["task_id"], evaluator="evalplus:0.3.1", suites=outcomes),
        sys.stdout,
    )
    sys.stdout.writelines(["\n"])
    sys.stdout.flush()


if __name__ == "__main__":
    main()
