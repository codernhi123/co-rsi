# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify that only a confirmed missing output is graded after Office exit 2."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.workbuddy import rule
from corsi.adapters.benchmark.workbuddy.benchmark import WorkBuddyOffice
from corsi.contracts.benchmark import AdapterError


def _run_missing_delivery_case(monkeypatch, case):
    key = "health-quote-L2-003"
    expected = rule.SAMPLE[key]
    monkeypatch.setattr(rule, "ARCHIVE_SHA", hashlib.sha256(b"archive").hexdigest())

    def stage(data, task_id, root):
        (root / "workspace/output").mkdir(parents=True)
        logs = root / "logs/verifier"
        logs.mkdir(parents=True)
        finding = dict(path=expected, error=f"artifact not found: {expected}")
        findings = [finding]
        if case == "mixed":
            findings.append(dict(path=expected, error="extractor failed"))
        if case == "wrong_path":
            finding.update(path="output/other.xlsx")
        manifest = dict(status="needs_review", findings=[] if case == "empty" else findings)
        if case != "no_manifest":
            raw = "{" if case == "bad_manifest" else json.dumps(manifest)
            (logs / "evaluator_artifact_manifest.json").write_text(raw)
        passed = int(case in ("normal", "partial"))
        score = dict(test_pass_rate=passed / 2, tests_passed=passed, tests_total=2,
                     test_status="partial_pass" if passed else "no_pass")
        if case == "bad_status":
            score.update(test_status="build_error")
        if case != "no_reward":
            (logs / "reward.json").write_text(json.dumps(score))
        if case == "count_drift":
            score.update(tests_total=3)
        if case == "bool_rate":
            score.update(test_pass_rate=False)
        (logs / "score.json").write_text("[]" if case == "bad_score" else json.dumps(score))
        xml = f'<testsuite tests="2" failures="{2 - passed}" errors="{int(case == "errors")}"/>'
        if case != "no_xml":
            (logs / "results.xml").write_text("<" if case == "invalid_xml" else xml)
        return "verify", {}

    monkeypatch.setattr(rule, "stage", stage)
    code = {"normal": 0, "other_exit": 1}.get(case, 2)
    monkeypatch.setattr(rule, "docker_run", lambda *a: code)
    monkeypatch.setenv("WORKBUDDY_ROOTLESS", "1")
    artifacts = []
    ctx = SimpleNamespace(read_artifact=lambda ref: b"archive", read_execution_artifact=lambda *a: b"",
                          write_artifact=lambda path, data: artifacts.append(json.loads(data)))
    task = SimpleNamespace(task_id=key, content_id="x", repetition=0, split="train")
    grading = dict(tasks=[vars(task)], packages={key: dict(sha256=rule.ARCHIVE_SHA)}, image="sha256:" + "a" * 64)
    grade = WorkBuddyOffice(grading, ctx).grade
    result = dict(vars(task), status="completed")
    if case in ("submitted", "normal"):
        result.update(result_artifacts={"deliverable": {}})
    return grade, task, result, artifacts


@pytest.mark.parametrize(
    "case",
    ["normal", "missing", "submitted", "other_exit", "wrong_path", "mixed", "empty", "bad_manifest", "no_manifest"],
)
def test_office_missing_delivery_manifest_guards(monkeypatch, case):
    grade, task, result, artifacts = _run_missing_delivery_case(monkeypatch, case)
    if case in ("missing", "normal"):
        scores = grade(task, result, timeout=30)["scores"]
        assert scores == {"reward": 0.5 if case == "normal" else 0, "success": 0}
        assert artifacts[0]["submitted"] == (case == "normal")
    else:
        with pytest.raises(AdapterError):
            grade(task, result, timeout=30)
        assert not artifacts


@pytest.mark.parametrize(
    "case",
    ["bad_status", "errors", "count_drift", "partial", "bad_score", "no_xml", "invalid_xml", "bool_rate", "no_reward"],
)
def test_office_missing_delivery_score_and_xml_guards(monkeypatch, case):
    grade, task, result, artifacts = _run_missing_delivery_case(monkeypatch, case)
    with pytest.raises(AdapterError):
        grade(task, result, timeout=30)
    assert not artifacts
