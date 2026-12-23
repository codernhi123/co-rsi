# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Paired source comparisons through the fixed CANNBench public grader."""

import copy
import math
import time
import uuid

from corsi.adapters.benchmark.cannbench.measurements.profile_summary import failure_log
from corsi.adapters.shared.project_bundle import digest, pack
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from


def measure_pair(benchmark, sources, expected_cases, *, timeout):
    from corsi.adapters.benchmark.cannbench.device_selection import leased_device_config

    deadline = time.monotonic() + timeout
    evaluation = dict(benchmark.config["eval"])
    grading = copy.copy(benchmark)
    grading.config = dict(benchmark.config)
    grading.config["profiling"] = dict(benchmark.config["profiling"], automatic=False)
    job = uuid.uuid4().hex
    affinity_group = f"pair-{job}"
    workdir = evaluation["remote_workdir"] or "/tmp/corsi-grading/{run_id}/{nonce}"
    # A and B share the same job root, with independent project and report directories.
    workdir = workdir.replace("{nonce}", job)
    task = Task(**next(item for item in grading.prepare(grading.config, None)["tasks"] if item["split"] == "val"))
    arms = {}
    measurement_device = evaluation["device"]
    base_dispatch = getattr(benchmark, "evaluation_dispatch", None)
    for label, files in sources.items():
        path = grading.directory / "ablation-inputs" / job / label
        for name, data in files.items():
            target = path / "project" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        bundle = pack(path / "project")
        artifact = path / "project.tar.gz"
        artifact.write_bytes(bundle)
        ref = dict(path=artifact.relative_to(grading.directory).as_posix(), sha256=digest(bundle))
        left = deadline - time.monotonic()
        value = dict(build_status="unknown", correctness_status="unknown", score=None, project_sha256=ref["sha256"])
        arms[label] = value
        if left <= 0:
            value["reason"] = "probe_timeout"
            continue
        arm_budget = left / (2 if label == "A" else 1)
        arm_deadline = time.monotonic() + arm_budget
        scores = {}
        try:
            arm_grading = copy.copy(grading)
            arm_grading.config = dict(grading.config)
            arm_grading.config["eval"] = dict(evaluation, remote_workdir=f"{workdir}/{label}/{{nonce}}")
            arm_grading.evaluation_dispatch = base_dispatch
            with leased_device_config(
                arm_grading,
                f"pair-{job}-{label}",
                timeout=arm_budget,
                affinity_group=affinity_group,
            ) as (leased_eval, assignment):
                arm_grading.evaluation_dispatch = assignment
                arm_grading.config["eval"] = dict(leased_eval, remote_workdir=f"{workdir}/{label}/{{nonce}}")
                measurement_device = leased_eval["device"]
                graded = arm_grading.grade_official_project(
                    task, bundle, ref, timeout=max(0.01, arm_deadline - time.monotonic())
                )
            feedback = graded.get("public_feedback", {})
            scores = graded.get("scores", {})
        except AdapterError as exc:
            if (exc.facts or {}).get("remote_execution"):
                raise
            feedback = (exc.facts or {}).get("public_feedback", {})
            if not feedback.get("failure_log"):
                feedback = dict(
                    feedback,
                    failure_log=failure_log(
                        redact_text(type(exc).__name__ + ": " + str(exc), secrets_from(evaluation)), "platform"
                    ),
                )
            value["reason"] = "official_grading_failed"
        except (OSError, ValueError, RuntimeError) as exc:
            feedback = dict(
                failure_log=failure_log(
                    redact_text(type(exc).__name__ + ": " + str(exc), secrets_from(evaluation)),
                    "timeout" if isinstance(exc, TimeoutError) else "platform",
                )
            )
            value["reason"] = "official_grading_unavailable"
        cases = feedback.get("cases", [])
        evaluation_feedback = feedback.get("evaluation", {})
        complete = (
            bool(expected_cases)
            and len(cases) == len(expected_cases)
            and {row["case_id"] for row in cases} == expected_cases
        )
        correct = complete and scores.get("correct") == 1
        failed = scores.get("correct", 1) < 1 or any(
            row.get("accuracy", {}).get("passed") is False
            or row.get("failure_type") in ("accuracy", "precision", "runtime")
            for row in cases
        )
        score = scores.get("score")
        value.update(
            build_status="passed" if correct else evaluation_feedback.get("build_status", "unknown"),
            correctness_status="passed" if correct else "failed" if failed else "unknown",
            score=score if type(score) in (int, float) and math.isfinite(score) else None,
            cases=cases,
            compiler_diagnostics=feedback.get("compiler_diagnostics", []),
            timed_out=evaluation_feedback.get("timed_out", False),
        )
        if feedback.get("compile_log"):
            value["compile_log"] = feedback["compile_log"]
        if feedback.get("failure_log"):
            value["failure_log"] = feedback["failure_log"]
        value["exit_code"] = evaluation_feedback.get("exit_code")
    measured_scores = {
        label: arm.get("score")
        for label, arm in arms.items()
        if arm.get("build_status") == "passed" and arm.get("correctness_status") == "passed"
    }
    score_a = measured_scores.get("A")
    score_b = measured_scores.get("B")
    all_measured = len(measured_scores) == len(arms) and None not in measured_scores.values()
    passed = all_measured and score_a is not None and score_b is not None
    result = dict(
        available=passed,
        verdict="PASS" if passed else "NO_VERDICT",
        build_status="passed" if passed else "unknown",
        arms=arms,
        measurement_device=measurement_device,
    )
    if passed:
        result["score_delta"] = score_b - score_a
    elif any(arm["build_status"] == "failed" for arm in arms.values()):
        result.update(reason="ablation_build_failed", build_status="failed")
    elif any(arm["correctness_status"] == "failed" for arm in arms.values()):
        result.update(reason="ablation_correctness_failed", correctness_status="failed")
    else:
        result["reason"] = "ablation_incomplete"
    return result
