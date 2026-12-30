# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify that only a confirmed missing output is graded after Office exit 2."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.workbuddy_office import composite, rule, verifier
from corsi.substrate.sandbox.payload import pack_directory_paths

_DELIVERY_CASES = [
    "missing",
    "other_exit",
    "wrong_path",
    "mixed",
    "empty",
    "bad_manifest",
    "no_manifest",
    "bad_status",
    "errors",
    "count_drift",
    "partial",
    "bad_score",
    "no_xml",
    "invalid_xml",
    "bool_rate",
    "no_reward",
    "normal",
]


@pytest.mark.parametrize("case", _DELIVERY_CASES)
def test_rule_delivery(tmp_path, monkeypatch, case):
    _check_delivery(tmp_path, monkeypatch, case, "rules")


@pytest.mark.parametrize("case", _DELIVERY_CASES)
def test_composite_delivery(tmp_path, monkeypatch, case):
    _check_delivery(tmp_path, monkeypatch, case, "composite")


def _check_delivery(tmp_path, monkeypatch, case, mode):
    expected = "output/report.xlsx"
    task = tmp_path / "tasks/task"
    (task / "tests").mkdir(parents=True)
    (task / "tests/verifier.toml").write_text('[run]\ncwd = "/workspace"\n')
    artifacts = [dict(id="report", path=expected, required=True)]
    (task / "tests/judge.yaml").write_text(json.dumps(dict(version=1, artifacts=artifacts)))
    monkeypatch.setattr(rule, "command", lambda _: ("test", {"WORKBUDDY_VERIFIER_LLM_API_KEY": "secret"}))

    def stage(root):
        logs = root / "logs/verifier"
        logs.mkdir(parents=True)
        finding = dict(id="report", path=expected, error=f"artifact not found: {expected}")
        findings = [finding]
        if case == "mixed":
            findings.append(dict(path=expected, error="extractor failed"))
        if case == "wrong_path":
            finding.update(path="output/other.xlsx", error="artifact not found: output/other.xlsx")
        manifest = dict(status="needs_review", findings=[] if case == "empty" else findings)
        if case != "no_manifest":
            raw = "{" if case == "bad_manifest" else json.dumps(manifest)
            (logs / "evaluator_artifact_manifest.json").write_text(raw)
        passed = int(case in ("normal", "partial"))
        score = dict(
            test_pass_rate=passed / 2,
            tests_passed=passed,
            tests_total=2,
            test_status="partial_pass" if passed else "no_pass",
        )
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

    stage(tmp_path)
    code = {"normal": 0, "other_exit": 1}.get(case, 2)
    if case == "normal" and mode == "composite":
        (task / "instruction.md").write_text("instruction")
        (tmp_path / "shared/verifier").mkdir(parents=True, exist_ok=True)

        async def judge(root, record, deadline, **kwargs):
            assert (root / "logs/verifier/results.xml").is_file()
            assert (root / "tests/verifier.toml").is_file()
            return dict(overall=0.75, rubric=1)

        monkeypatch.setattr(verifier.worker, "judge", judge)

    class Backend:
        async def copy_in(self, handle, raw, dest):
            assert b"tests/verifier.toml" in raw and b"tests/judge.yaml" in raw and dest == "/"

        async def exec(self, handle, argv, **kwargs):
            assert "secret" not in str(argv)
            return SimpleNamespace(exit_code=code, timed_out=False, stderr="")

        async def copy_out(self, handle, paths):
            return pack_directory_paths(tmp_path, paths), {}

    model = None if mode == "rules" else dict(config=dict(model="m"))
    run = verifier.verify(Backend(), "b", task, scoring=mode, judge_model=model, timeout=10)
    if case in ("missing", "normal", "partial"):
        result = asyncio.run(run)
        assert result["rules_score"] == (0 if case == "missing" else 0.5)
        assert result["score"] == ((0.75 if case == "normal" else 0) if mode == "composite" else result["rules_score"])
        assert not result["usage"].get("requests")
    else:
        with pytest.raises(verifier.VerificationError):
            asyncio.run(run)


@pytest.mark.parametrize("unsafe", ["../outside", "/etc/passwd", "artifact_text/../a.txt"])
def test_untrusted_artifact_path_rejected(tmp_path, unsafe):
    record = dict(text_path=unsafe, extract_status="ok")
    (tmp_path / "artifact_manifest.json").write_text(json.dumps(dict(artifacts=[record])))
    with pytest.raises(ValueError, match="path"):
        composite.evidence(tmp_path)
