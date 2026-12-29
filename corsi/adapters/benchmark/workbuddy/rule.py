# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated replay of the pinned WorkBuddy Office v1.0 deterministic verifier."""

import ast
import asyncio
import hashlib
import io
import json
import math
import os
import re
import tarfile
import tempfile
import time
import uuid
from pathlib import Path
from xml.etree import ElementTree

from tomllib import loads as load_toml

from corsi.adapters.benchmark.local_docker import docker_environment
from corsi.contracts.benchmark import AdapterError
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.substrate.process.supervision import ProcessRun

from .dataset import ARCHIVE_SHA, DATASET, SAMPLE

DOCKER = "docker"


def dataset_bytes(path):
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != ARCHIVE_SHA:
        raise ValueError("WorkBuddy Office archive digest mismatch")
    return data


def _command(source, command):
    # Read constant templates without importing Harbor or executing downloaded code on the host.
    functions = {f.name: f for f in ast.parse(source).body if isinstance(f, ast.FunctionDef)}
    prepare = functions.get("prepare_command").body[0].value.func.value.value.strip()
    template = functions.get("_rule_command").body[0].value.func.value.value.strip()
    if template.count("__PYTEST_COMMAND__") != 1:
        raise ValueError("Unexpected Office verifier template")
    return prepare + "\n" + template.replace("__PYTEST_COMMAND__", command)


def stage(data, task_id, root):
    if task_id not in SAMPLE:
        raise ValueError("Unknown Office sample task")
    with tarfile.open(fileobj=io.BytesIO(data)) as source:
        prefix = f"{DATASET}/tasks/{task_id}/"
        for entry in source:
            if entry.isfile() and entry.name.startswith(f"{DATASET}/shared/verifier/") and entry.name.endswith(".py"):
                target = root / "plugin" / entry.name.removeprefix(f"{DATASET}/")
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_bytes(source.extractfile(entry).read())
            if entry.isfile() and entry.name.startswith(prefix + "tests/"):
                target = root / entry.name.removeprefix(prefix)
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_bytes(source.extractfile(entry).read())
        (root / "instruction.md").write_bytes(source.extractfile(prefix + "instruction.md").read())
        workspace = source.extractfile(prefix + "environment/workspace.tar.gz").read()
        rule = source.extractfile(f"{DATASET}/shared/verifier/rule.py").read()
    with tarfile.open(fileobj=io.BytesIO(workspace)) as files:
        files.extractall(root / "workspace", filter="data")
    (root / "workspace/output").mkdir(exist_ok=True)
    (root / "logs").mkdir()
    meta = load_toml((root / "tests/verifier.toml").read_text(encoding="utf-8"))
    run = meta.get("run", {})
    if run.get("cwd") != "/workspace" or meta.get("schema_version") != "workbuddy.office.verifier.v1":
        raise ValueError("Unknown verifier contract")
    return _command(rule, run.get("command")), meta.get("env", {})


def receipt(logs, *, missing=False):
    files = [logs / name for name in ("score.json", "reward.json", "results.xml")]
    if logs.is_symlink() or any(f.is_symlink() or not f.is_file() or f.stat().st_size > 4 * 1024 * 1024 for f in files):
        raise ValueError("Invalid Office verifier files")
    score, raw = [json.loads(path.read_text(encoding="utf-8")) for path in files[:2]]
    if not isinstance(score, dict) or not isinstance(raw, dict):
        raise ValueError("Expected Office score objects")
    xml = ElementTree.parse(logs / "results.xml").getroot()
    suites = xml.findall("testsuite") if xml.tag == "testsuites" else [xml]
    total = sum(int(s.get("tests", 0)) - int(s.get("skipped", 0)) for s in suites)
    errors = sum(int(s.get("errors", 0)) for s in suites)
    failed = sum(int(s.get("failures", 0)) for s in suites)
    if missing and (failed != total or score.get("test_status") != "no_pass"):
        raise AdapterError("Missing output requires a completed zero score", fatal=True)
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


def _confirmed_missing(logs, expected):
    """Recognize only a missing declared deliverable after completed rule scoring."""
    try:
        path = logs / "evaluator_artifact_manifest.json"
        if logs.is_symlink() or path.is_symlink():
            return None
        if not path.is_file() or path.stat().st_size > 1024 * 1024:
            return None
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("status") != "needs_review":
            return None
        findings = manifest.get("findings")
        if not isinstance(findings, list) or not findings:
            return None
        if not all(isinstance(f, dict) and f.get("path") == expected
                   and f.get("error") == f"artifact not found: {expected}" for f in findings):
            return None
        return receipt(logs, missing=True)
    except (OSError, ValueError, AttributeError, TypeError, ElementTree.ParseError):
        return None


def invoke(args, root, timeout):
    if timeout <= 0:
        raise TimeoutError("Office deadline exceeded")
    process = ProcessRun()
    try:
        asyncio.run(process.execute(
            args, b"", cwd=root, env=docker_environment(), timeout=timeout,
            output_limit=65536, fail_on_output_limit=True,
        ))
    except ExecutionUncertain:
        raise
    except RuntimeError as exc:
        raise AdapterError("Office process failed", fatal=True) from exc
    return process.process.returncode


def docker_run(command, root, name, deadline):
    if deadline <= time.monotonic():
        raise TimeoutError("Office deadline exceeded")
    try:
        return invoke(command, root, deadline - time.monotonic())
    finally:
        invoke([DOCKER, "rm", "-f", name], root, 10)


def docker_user():
    if os.environ.get("WORKBUDDY_ROOTLESS") == "1":
        return "0:0"  # Explicit opt-in to the rootless daemon's host-user mapping.
    if os.getuid() == 0:
        raise ValueError("Run the Office adapter as a non-root user")
    return f"{os.getuid()}:{os.getgid()}"


def run_rule(data, task_id, output, *, image, timeout, judge=None, package_sha=None):
    if not math.isfinite(timeout) or timeout <= 0:
        raise TimeoutError("Office deadline exceeded")
    deadline = time.monotonic() + timeout
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("Expected a pinned local Docker image ID")
    if hashlib.sha256(data).hexdigest() != (package_sha or ARCHIVE_SHA):
        raise ValueError("Untrusted Office dataset")
    name = "corsi-wb-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        command, env = stage(data, task_id, root)
        if output is not None:
            (root / "workspace" / SAMPLE.get(task_id)).write_bytes(output)
        args = [
            DOCKER, "run", "--name", name, "--rm", "--pull=never", "--network", "none",
            "--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only",
            "--memory=1g", "--cpus=1", "--pids-limit=64", "--tmpfs", "/tmp:size=128m",
            "--user", docker_user(),
            "-v", f"{root}/workspace:/workspace:ro", "-v", f"{root}/tests:/tests:ro",
            "-v", f"{root}/logs:/logs:rw", "-w", "/workspace", "--entrypoint", "/bin/bash",
            "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "OPENBLAS_NUM_THREADS=1",
        ]
        for key, value in sorted(env.items()):
            args.extend(["-e", f"{key}={value}"])
        code = docker_run([*args, image, "-c", command], root, name, deadline)
        if code == 2 and output is None:
            report = _confirmed_missing(root / "logs/verifier", SAMPLE.get(task_id))
            if report:
                return report
        if code:
            raise AdapterError(f"Office verifier execution failed (exit {code})", fatal=True)
        logs = root / "logs/verifier"
        record = receipt(logs)
        if output is None:
            if record["passed"] or record["status"] != "no_pass":
                raise AdapterError("Inconsistent missing delivery", fatal=True)
        elif judge is not None:
            record.update(judge(root, record, deadline))
        return record
