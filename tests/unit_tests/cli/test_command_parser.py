# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CLI command grammar and diagnostics through the public main function."""

import json
import re

import pytest

from corsi.cli import main

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(  # test-lint: allow-large-table (CLI command help completeness sweep)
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
        (
            ("example",),
            (
                "corsi example ACTION --help",
                "Inspect official examples",
                "Fetch an official example via Git sparse checkout",
            ),
        ),
        (
            ("init",),
            ("Generate a minimal recipe.yaml", "Overwrite an existing non-empty destination"),
        ),
        (
            ("harness",),
            ("List available Harness backends", "Prepare a managed environment"),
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
def test_cli_help_describes_available_operations(path, phrases, capsys):
    assert main([*path, "--help"]) == 0
    output = capsys.readouterr()
    assert output.err == ""
    help_text = " ".join(output.out.split())
    for phrase in phrases:
        assert phrase in help_text


@pytest.mark.parametrize("format_args", [("--format=json",), ("--format", "json")])
def test_doctor_parser_error_preserves_json_and_stderr(format_args, capsys):
    assert main(["doctor", *format_args, "--unknown"]) == 2
    output = capsys.readouterr()
    assert len(output.out.splitlines()) == 1
    report = json.loads(output.out)
    assert report["operation"] == "doctor" and report["exit_code"] == 2
    assert report["checks"][0]["reason"] == "Invalid command arguments"
    assert "usage: corsi " in output.err and "unrecognized arguments: --unknown" in output.err


def test_retired_cli_entries_are_absent_from_help_and_rejected(tmp_path, capsys):
    assert main(["--help"]) == 0
    help_text = capsys.readouterr().out
    choices = re.search(r"\{([^}]+)\}", help_text)
    assert choices is not None
    assert set(choices[1].split(",")) == {
        "plan",
        "init",
        "prepare",
        "run",
        "evaluate",
        "report",
        "doctor",
        "agent",
        "example",
        "harness",
        "checkpoint",
        "meta-agent",
        "hotfix",
        "mcp",
        "liteagent-acp",
        "chat",
    }
    assert main(["prepare", "--config", "demo.yaml", "--resume", "--output", str(tmp_path)]) == 2


@pytest.mark.parametrize("name", ["eval", "experiment", "migrate-experiment", "image"])
def test_retired_cli_entries_return_usage_error(name):
    assert main([name, "--help"]) == 2


@pytest.mark.parametrize("name", ["run", "report"])
def test_retired_run_dir_flag_is_rejected(name, tmp_path):
    assert main([name, "--run-dir", str(tmp_path)]) == 2


def test_copied_recipe_base_only_applies_to_new_workspace_preparation(tmp_path):
    output = tmp_path / "out"
    recipe = tmp_path / "recipe.yaml"
    args = ["prepare", "--recipe-base-dir", str(tmp_path), "--output", str(output)]
    assert main([*args, "--resume"]) == 2
    assert main([*args, "--config", str(recipe)]) == 2
    assert main([*args, "--recipe", str(recipe)]) == 2
    recipe.write_text("target: {kind: agent}", encoding="utf-8")
    assert main([*args, "--recipe", str(recipe)]) == 2
    assert not output.exists()


def test_argument_failure_remains_json(capsys):
    assert main(["doctor", "--recipe", "one", "--experiment", "two", "--format", "json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["checks"][0]["status"] == "fail" and result["exit_code"] == 2


def test_cli_does_not_replace_new_configuration_error_with_historical_http_error(tmp_path, monkeypatch, capsys):
    import importlib

    cli_module = importlib.import_module("corsi.cli.main")

    def invalid(args, cancelled):
        raise ValueError("New experiment output must be empty")

    def forbidden(*args, **kwargs):
        raise AssertionError("Historical diagnostics must not replace a configuration error")

    monkeypatch.setattr(cli_module, "_execute", invalid)
    monkeypatch.setattr("corsi.report.progress.failure_reason", forbidden)
    assert cli_module.main(["run", "--resume", "--output", str(tmp_path), "--format", "json"]) == 1
    captured = capsys.readouterr()
    assert not captured.out and "New experiment output must be empty" in captured.err


def test_argument_errors_are_redacted_before_preparation(tmp_path, monkeypatch):
    from tests.unit_tests.cli.commands import command

    directory = tmp_path / "run"
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "private-cli-test-key")
    error = command("run", "--resume", "--output", directory, "--unknown", "private-cli-test-key")
    assert error.returncode == 2 and "private-cli-test-key" not in error.stderr
    assert "[redacted]" in error.stderr
    assert not directory.exists()
    assert (
        command("prepare", "--recipe", tmp_path / "missing.yaml", "--output", tmp_path / "missing-run").returncode == 2
    )
    assert not (tmp_path / "missing-run").exists()
