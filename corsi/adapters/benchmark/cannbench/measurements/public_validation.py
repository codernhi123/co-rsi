# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Complete public correctness verification; never supplies a performance score."""

import time
import uuid

from corsi.adapters.shared.project_bundle import digest
from corsi.contracts.benchmark import Task


def check_report(report, task, expected, execution):
    operators = report.get("operators", [])
    identity = (
        len(operators) == 1
        and isinstance(operators[0], dict)
        and operators[0].get("rel_path") == task.public_input["spec_dir"]
        and operators[0].get("operator") == task.public_input["official_name"]
    )
    cases = operators[0].get("cases", []) if identity else []
    complete = (
        bool(expected)
        and len(cases) == len(expected)
        and all(isinstance(c, dict) for c in cases)
        and {c.get("case_id") for c in cases} == expected
    )
    passed = (
        identity
        and complete
        and execution.get("code") == 0
        and not execution.get("timed_out")
        and report.get("result_stage") in ("correctness", "final")
        and all(c.get("accuracy", {}).get("passed") is True and c.get("status") == "success" for c in cases)
    )
    return dict(
        available=True,
        build_status="passed" if complete else "unknown",
        correctness_status="passed" if passed else "failed",
        complete=complete,
        expected_cases=len(expected),
        observed_cases=len(cases),
        operator_matches=identity,
        exit_code=execution.get("code"),
        timed_out=bool(execution.get("timed_out")),
    )


def validate_suite(benchmark, bundle, *, timeout):
    if "scripts/run_evaluation.sh" not in benchmark.config["eval"]["command"]:
        raise ValueError("Public validation requires the official CANNBench run_evaluation.sh entry")
    deadline = time.monotonic() + timeout
    path = benchmark.directory / "public-validation-inputs" / (uuid.uuid4().hex + ".tar.gz")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bundle)
    ref = dict(path=path.relative_to(benchmark.directory).as_posix(), sha256=digest(bundle))
    task = Task(**next(t for t in benchmark.prepare(benchmark.config, None)["tasks"] if t["split"] == "val"))
    result = benchmark.validate_official_project(
        task,
        bundle,
        ref,
        timeout=max(0.01, deadline - time.monotonic()),
    )
    return dict(
        result["validation"],
        public_feedback=result.get("public_feedback", {}),
        project_sha256=ref["sha256"],
        measurement_device=result.get("measurement_device"),
    )
