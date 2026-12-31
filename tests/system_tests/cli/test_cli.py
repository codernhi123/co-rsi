# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real CLI entry points, persistent operations and read-only reports."""

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from corsi.contracts.benchmark import AdapterError
from corsi.kernel.assembly import resume_run
from corsi.report.reporting import read_report
from tests.support.paths import PROJECT
from tests.support.recipe_components import Benchmark
from tests.unit_tests.cli.commands import checked, command, contents

pytestmark = [pytest.mark.usefixtures("local_component_checks"), pytest.mark.replay_e2e]


@pytest.fixture
def recipe_file(recipe_config, tmp_path):
    recipe_config["loop"]["max_attempts"] = 0
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe_config))
    return path


class DeterministicAuditBenchmark(Benchmark):
    no_model = True


@pytest.mark.usefixtures("direct_evaluation")
def test_direct_recipe_final_audit_usage_and_refresh(recipe_config, tmp_path, caplog):
    recipe_config["loop"]["max_attempts"] = 0
    recipe_config["evaluation"]["benchmark"].update(module=__name__, name="DeterministicAuditBenchmark")
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe_config))
    directory = tmp_path / "run"
    result = command("run", "--recipe", path, "--output", directory, "--audit-final", "--format", "json")
    assert result.returncode == 0, result.stdout + result.stderr
    audit = json.loads(result.stdout)
    archive = read_report(directory)
    assert audit["final_audit"]["metrics"]["score"] == 1
    assert audit["usage"] == archive["usage"] and audit["usage_context"] == archive["usage_context"]
    assert audit["usage_context"]["deterministic_grading_records"] >= 1
    assert audit["usage_context"]["incomplete_usage"] >= 1
    progress = [line for line in result.stderr.splitlines() if "[最终评测]" in line and "成绩" in line]
    assert len(progress) == 1 and "已评 1/1" in progress[0] and "覆盖率 100.00%" in progress[0]
    assert result.stderr.index(progress[0]) < result.stderr.index("[运行] 结束")
    assert "unmetered: call test-audit:test:0:1" in caplog.text
    assert "unmetered: call test-audit:test:0:2" not in caplog.text
    before = contents(directory)
    refreshed = checked("report", "--refresh", "--output", directory, "--format", "json")
    assert refreshed["final_complete"] and refreshed["model_calls"] == 0
    assert (directory / "reports/test-items.csv").read_text().splitlines()[-1] == "test,0,graded,1"
    assert all((directory / path).read_bytes() == data for path, data in before.items())


@pytest.mark.usefixtures("direct_evaluation")
def test_cli_prepare_run_evaluate_report_and_entrypoint_parity(recipe_file, tmp_path):
    directory = tmp_path / "run"
    initial = checked(
        "prepare",
        "--recipe",
        recipe_file,
        "--output",
        directory,
        "--format",
        "json",
        entry="console",
    )
    assert initial["status"] == "prepared"
    assert read_report(directory)["evaluations"] == []
    checked(
        "evaluate",
        "--output",
        directory,
        "--snapshot",
        initial["root_id"],
        "--split",
        "test",
        "--evaluation-id",
        "early",
        code=1,
    )
    first = checked("run", "--resume", "--output", directory, "--format", "json", entry="module")
    assert first["reason"] == "attempt_limit"
    for split in ("train", "val", "test"):  # test-lint: allow-loop (evaluates splits sequentially on one run dir)
        args = (
            "evaluate",
            "--output",
            directory,
            "--snapshot",
            initial["root_id"],
            "--split",
            split,
            "--evaluation-id",
            "check-" + split,
            "--format",
            "json",
        )
        report = checked(*args)
        assert report["complete"] and report["metrics"]["score"] == 1
        if split != "test":
            continue
        before = contents(directory)
        assert checked(*args) == report
        after = contents(directory)
        # Reopening the run renews the lease even when the evaluation is reused.
        previous_owner = json.loads(before.pop("run-owner.json"))
        current_owner = json.loads(after.pop("run-owner.json"))
        assert current_owner.pop("started_at") >= previous_owner.pop("started_at")
        assert current_owner == previous_owner
        previous_log = before.pop("logs/runtime.log")
        current_log = after.pop("logs/runtime.log")
        for path in list(after):
            relative = Path(path)
            if relative.parent == Path("observability") and relative.name.startswith("events-"):
                previous = before.pop(path, b"")
                current = after.pop(path)
                assert current.startswith(previous)
                assert all(json.loads(line)["record_id"] for line in current.splitlines())
        assert after == before
        assert current_log.startswith(previous_log) and len(current_log) > len(previous_log)
        assert b'"event": "evaluation_reused"' in current_log[len(previous_log) :]
    checked(
        "evaluate",
        "--output",
        directory,
        "--snapshot",
        initial["root_id"],
        "--split",
        "train",
        "--evaluation-id",
        "check-val",
        code=1,
    )
    before = contents(directory)
    result = checked("report", "--output", directory, "--format", "json", entry="module")
    assert checked("report", "--output", directory, "--format", "json", entry="console") == result
    assert result["complete_read"] and len(result["evaluations"]) == 4
    assert len([e for e in result["evaluations"] if e["invocation"] == "manual"]) == 3
    assert contents(directory) == before
    assert not (tmp_path / "model.jsonl").exists()


def test_readonly_report_preserves_archive_with_partial_tail(recipe_file, tmp_path, monkeypatch):
    import importlib

    directory = tmp_path / "run"
    checked("prepare", "--recipe", recipe_file, "--output", directory, "--format", "json")
    from corsi.report import reporting

    path = directory / "archive.jsonl"
    (prepared,) = (
        json.loads((directory / event["artifacts"][0]["path"]).read_text())
        for line in path.read_text().splitlines()
        for event in [json.loads(line)["event"]]
        if event.get("metadata", {}).get("key") == "recipe:benchmark"
    )
    data_files = {
        reference["path"] for kind in ("public_artifacts", "private_artifacts") for reference in prepared[kind]
    }
    assert data_files
    original_read = reporting.read_regular

    def report_read(root, relative):
        assert relative not in data_files
        return original_read(root, relative)

    monkeypatch.setattr(reporting, "read_regular", report_read)
    monkeypatch.setattr(importlib, "import_module", lambda *a, **kw: pytest.fail("Report imported a component"))
    with path.open("ab") as stream:
        stream.write(b'{"sequence":')
    before = contents(directory)
    args = ("report", "--output", directory, "--format", "json")
    result = checked(*args)
    assert not result["complete_read"] and "tail" in result["warning"]
    assert contents(directory) == before
    with path.open("ab") as stream:
        stream.write(b"\n{}\n")
    before = contents(directory)
    corrupt = command(*args)
    assert corrupt.returncode == 1 and not corrupt.stdout
    assert "Invalid JSON middle record" in corrupt.stderr
    assert contents(directory) == before


def test_cli_input_errors_conflicts_and_missing_directory(recipe_file, tmp_path):
    assert command("prepare", "--output", tmp_path / "empty").returncode == 2
    assert command("run", "--resume", "--output", tmp_path / "missing").returncode == 1
    assert command("report", "--output", tmp_path / "missing").returncode == 1
    assert not (tmp_path / "missing").exists()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_bytes(b"original")
    result = command("prepare", "--recipe", recipe_file, "--output", foreign)
    assert result.returncode == 1
    assert contents(foreign) == {"keep.txt": b"original"}
    directory = tmp_path / "run"
    checked("prepare", "--recipe", recipe_file, "--output", directory, "--format", "json")
    before = contents(directory)
    assert command("prepare", "--recipe", recipe_file, "--output", directory).returncode == 1
    assert contents(directory) == before
    with resume_run(directory):
        assert command("run", "--resume", "--output", directory).returncode == 1
    recipe_file.write_text("bad: [")
    assert command("prepare", "--recipe", recipe_file, "--output", tmp_path / "bad").returncode == 2
    assert not (tmp_path / "bad").exists()


def test_prepare_resumes_before_recipe_identity_is_published(recipe_file, tmp_path, monkeypatch):
    from corsi.kernel import assembly

    directory = tmp_path / "run"
    identity = directory / assembly.recipe_identity_path()
    publish = assembly.durable_publish

    def interrupt_before_identity(path, *args, **kwargs):
        if path == identity:
            os.kill(os.getpid(), signal.SIGINT)
            raise InterruptedError("Interrupted before Recipe identity publication")
        return publish(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(assembly, "durable_publish", interrupt_before_identity)
        assert command("prepare", "--recipe", recipe_file, "--output", directory).returncode == 130
    assert directory.is_dir()
    assert not identity.exists()
    assert command("prepare", "--resume", "--output", directory).returncode == 1
    result = checked("prepare", "--recipe", recipe_file, "--resume", "--output", directory, "--format", "json")
    assert result["status"] == "prepared"
    assert identity.is_file()
    assert not read_report(directory)["evaluations"]

    different = tmp_path / "different.yaml"
    config = yaml.safe_load(recipe_file.read_text())
    config["loop"]["run_seed"] = config["loop"].get("run_seed", 0) + 1
    different.write_text(yaml.safe_dump(config))
    before = identity.read_bytes()
    mismatch = command("prepare", "--recipe", different, "--resume", "--output", directory)
    assert mismatch.returncode == 1
    assert "Run identity changed" in mismatch.stderr
    assert identity.read_bytes() == before


def test_resume_rejects_frozen_identity_before_preparing_broker(recipe_file, tmp_path):
    from corsi.kernel import assembly

    directory = tmp_path / "run"
    checked("prepare", "--recipe", recipe_file, "--output", directory, "--format", "json")
    identity_path = directory / assembly.recipe_identity_path()
    identity = json.loads(identity_path.read_text())
    target = identity["implementations"]["target.adapter"]
    target["retry_safe"] = not target["retry_safe"]
    identity_path.write_text(json.dumps(identity))

    result = command("run", "--resume", "--output", directory)
    assert result.returncode == 1
    assert "Run identity changed" in result.stderr


@pytest.mark.parametrize(
    ("path", "phrases"),
    [
        (
            (),
            (
                "corsi COMMAND --help",
                "Prepare inputs",
                "Start or resume",
                "Evaluate a baseline",
                "Read, compare",
                "selected diagnostics",
                "inspect an experiment plan",
            ),
        ),
        (
            ("agent",),
            (
                "corsi agent ACTION --help",
                "Check local backend",
                "Expand an Experiment",
                "Prepare a managed environment",
            ),
        ),
        (("agent", "check"), ("ready: true means local checks passed", "No model is called")),
        (("agent", "plan"), ("resolved Experiment configuration", "Configuration YAML path (Agent or Workspace)")),
        (
            ("agent", "setup"),
            ("Destination for the backend environment", "cached sources and dependencies"),
        ),
        (("prepare",), ("prepare --resume --recipe recipe.yaml", "before saving the run identity")),
        (
            ("run",),
            ("exact original --output path", "reuse a complete Test audit", "final_audit.complete"),
        ),
        (
            ("evaluate",),
            (
                "--snapshot SNAPSHOT_ID --split val --evaluation-id check-1",
                "new ID for an independent repeat",
                "final eligible snapshot",
            ),
        ),
        (
            ("report",),
            (
                "report --output run-dir --format json",
                "parent directory",
                "committed results",
                "Exit 0 means the requested report operation succeeded",
            ),
        ),
        (
            ("doctor",),
            ("local image required by --deep", "Requires --probe-model", "May incur charges"),
        ),
    ],
)
def test_cli_help_describes_available_operations(path, phrases):
    result = command(*path, "--help", entry="console")
    assert result.returncode == 0
    assert result.stderr == ""
    help_text = " ".join(result.stdout.split())
    for phrase in phrases:
        assert phrase in help_text


@pytest.mark.parametrize("format_args", [("--format=json",), ("--format", "json")])
def test_doctor_parser_error_preserves_json_and_stderr(format_args):
    result = command("doctor", *format_args, "--unknown", entry="module")
    assert result.returncode == 2
    assert len(result.stdout.splitlines()) == 1
    report = json.loads(result.stdout)
    assert report["operation"] == "doctor" and report["exit_code"] == 2
    assert report["checks"][0]["reason"] == "Invalid command arguments"
    assert "usage: corsi " in result.stderr and "unrecognized arguments: --unknown" in result.stderr


def test_retired_cli_entries_are_absent_from_help_and_rejected(tmp_path):
    help_text = command("--help").stdout
    choices = re.search(r"\{([^}]+)\}", help_text)
    assert choices is not None
    assert set(choices[1].split(",")) == {
        "prepare",
        "run",
        "evaluate",
        "report",
        "doctor",
        "init",
        "plan",
        "example",
        "harness",
        "agent",
        "checkpoint",
        "hotfix",
        "meta-agent",
        "liteagent-acp",
        "mcp",
        "chat",
    }
    assert command("prepare", "--config", "demo.yaml", "--resume", "--output", tmp_path).returncode == 2


@pytest.mark.parametrize("name", ["eval", "experiment", "migrate-experiment"])
def test_retired_cli_entries_reject_help(name):
    assert command(name, "--help").returncode == 2


@pytest.mark.parametrize("name", ["run", "report"])
def test_retired_cli_run_dir_flag_rejected(tmp_path, name):
    assert command(name, "--run-dir", tmp_path).returncode == 2


def test_sigint_stops_preparation_and_can_resume(recipe_config, tmp_path):
    recipe_config["evaluation"]["benchmark"]["config"]["delay"] = 60
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe_config))
    directory = tmp_path / "run"
    prepare_log = tmp_path / "prepare.log"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "corsi",
            "prepare",
            "--recipe",
            str(path),
            "--output",
            str(directory),
        ],
        cwd=PROJECT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Wait for Benchmark.prepare to start after CLI imports and capture.
        until = time.monotonic() + 60
        while time.monotonic() < until:
            if prepare_log.is_file() and prepare_log.read_text().endswith(":recipe:benchmark:0\n"):
                break
            if process.poll() is not None:
                out, err = process.communicate()
                pytest.fail(f"Prepare exited before Benchmark.prepare started\n{out}{err}")
            time.sleep(0.02)
        else:
            pytest.fail("Benchmark.prepare did not start within 60 seconds")
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=15)
        assert process.returncode == 130, out + err
        from corsi.kernel.dispatch.worker import ProcessExecutor

        ProcessExecutor(directory / "executions").reconcile()
        result = checked("prepare", "--resume", "--output", directory, "--format", "json")
        assert result["status"] == "prepared"
        attempts = prepare_log.read_text().splitlines()
        assert len(attempts) == 2
        assert attempts[0].endswith(":recipe:benchmark:0")
        assert attempts[1].endswith(":recipe:benchmark:1")
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)


@pytest.mark.usefixtures("direct_evaluation")
def test_failed_scoring_is_successful_command_with_warning(recipe_config, tmp_path):
    recipe_config["loop"]["max_attempts"] = 0
    recipe_config["evaluation"]["benchmark"] = dict(
        module=__name__, name="FailingBenchmark", config=dict(log="prepare.log")
    )
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe_config))
    directory = tmp_path / "run"
    initial = checked("prepare", "--recipe", path, "--output", directory, "--format", "json")
    report = checked(
        "evaluate",
        "--output",
        directory,
        "--snapshot",
        initial["root_id"],
        "--split",
        "val",
        "--evaluation-id",
        "failure",
        "--format",
        "json",
    )
    assert report["metrics"]["score"] == 0 and report["failure_scored"] == 1
    assert report["warning"] and report["complete"]
    summary = checked("report", "--output", directory, "--format", "json")
    assert summary["evaluations"][0]["failure_scored"] == 1


def test_budget_stop_records_pending_evaluation(recipe_config, tmp_path):
    recipe_config["loop"]["budget"]["token_limit"] = 0
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe_config))
    directory = tmp_path / "run"
    initial = checked("prepare", "--recipe", path, "--output", directory, "--format", "json")
    result = checked(
        "evaluate",
        "--output",
        directory,
        "--snapshot",
        initial["root_id"],
        "--split",
        "val",
        "--evaluation-id",
        "budget",
        "--format",
        "json",
        code=1,
    )
    assert result["status"] == "not_started" and result["reason"] == "budget_exhausted"
    pending = read_report(directory)["evaluations"]
    assert pending[0]["evaluation_id"] == "budget" and pending[0]["status"] == "pending"


class FailingBenchmark(Benchmark):
    def grade(self, task, output, *, timeout):
        raise AdapterError("Invalid candidate output", retryable=False)
