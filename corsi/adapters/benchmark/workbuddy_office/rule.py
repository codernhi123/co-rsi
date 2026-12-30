# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Interpret pinned Office command templates without importing downloaded modules."""

import ast
import math
from xml.etree import ElementTree

import yaml
from tomllib import loads as load_toml

from corsi.adapters.benchmark.judge.checks import strict_json
from corsi.contracts.benchmark import AdapterError


def _command(source, pytest_command):
    # Read constant templates without importing Harbor or executing downloaded code on the host.
    functions = {f.name: f for f in ast.parse(source).body if isinstance(f, ast.FunctionDef)}
    prepare = functions.get("prepare_command").body[0].value.func.value.value.strip()
    template = functions.get("_rule_command").body[0].value.func.value.value.strip()
    if template.count("__PYTEST_COMMAND__") != 1:
        raise ValueError("Unexpected Office verifier template")
    return prepare + "\n" + template.replace("__PYTEST_COMMAND__", pytest_command)


def command(task):
    source = task.parents[1] / "shared/verifier/rule.py"
    meta = load_toml((task / "tests/verifier.toml").read_text(encoding="utf-8"))
    run = meta.get("run", {})
    if run.get("cwd") != "/workspace" or meta.get("schema_version") != "workbuddy.office.verifier.v1":
        raise ValueError("Unknown verifier contract")
    return _command(source.read_text(encoding="utf-8"), run["command"]), meta.get("env", {})


def receipt(logs):
    files = [logs / name for name in ("score.json", "reward.json", "results.xml")]
    if logs.is_symlink() or any(f.is_symlink() or not f.is_file() or f.stat().st_size > 4 * 1024 * 1024 for f in files):
        raise ValueError("Invalid Office verifier files")
    score, raw = [strict_json(path.read_text(encoding="utf-8")) for path in files[:2]]
    if not isinstance(score, dict) or not isinstance(raw, dict):
        raise ValueError("Expected Office score objects")
    xml = ElementTree.parse(logs / "results.xml").getroot()
    suites = xml.findall("testsuite") if xml.tag == "testsuites" else [xml]
    total = sum(int(s.get("tests", 0)) - int(s.get("skipped", 0)) for s in suites)
    errors = sum(int(s.get("errors", 0)) for s in suites)
    failed = sum(int(s.get("failures", 0)) for s in suites)
    for data in (score, raw):
        value = data.get("test_pass_rate")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise AdapterError("Invalid Office pass rate", fatal=True)
        for field, count in (("tests_passed", total - failed), ("tests_total", total)):
            number = data.get(field)
            if isinstance(number, bool) or not isinstance(number, int) or number != count:
                raise AdapterError("Office counts differ from JUnit", fatal=True)
    rate = raw.get("test_pass_rate")
    expected = "full_pass" if failed == 0 else "no_pass" if failed == total else "partial_pass"
    if total <= 0 or not 0 <= failed <= total or errors:
        raise AdapterError("Invalid Office JUnit counts", fatal=True)
    if score.get("test_status") != expected:
        raise AdapterError("Office verifier failed to execute valid tests", fatal=True)
    if not math.isfinite(rate) or not 0 <= rate <= 1:
        raise AdapterError("Invalid Office rule score", fatal=True)
    if rate != round((total - failed) / total, 4) or rate != score.get("test_pass_rate"):
        raise AdapterError("Rule score differs from JUnit test counts", fatal=True)
    return dict(reward=rate, passed=total - failed, total=total, status=score.get("test_status"))


def confirmed_missing(logs, task):
    """Require a missing declared deliverable, not a failed extractor or broken tests."""
    manifest = strict_json((logs / "evaluator_artifact_manifest.json").read_text(encoding="utf-8"))
    findings = manifest.get("findings")
    if manifest.get("status") != "needs_review" or not isinstance(findings, list) or not findings:
        return False
    declaration = yaml.safe_load((task / "tests/judge.yaml").read_text(encoding="utf-8"))
    required = {(item["id"], item["path"]) for item in declaration["artifacts"] if item.get("required", True)}
    for finding in findings:
        path = finding.get("path")
        if (finding.get("id"), path) not in required or finding.get("error") != f"artifact not found: {path}":
            return False
    return True
