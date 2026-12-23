# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CLI preparation failures, ownership and retained diagnostics."""

import json

import pytest
import yaml

from corsi.application import experiment_run as workflow
from corsi.cli import main
from corsi.report import publication as output
from tests.unit_tests.run.experiment_profiles import write_experiment_profile

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reading_view_preflight(monkeypatch):
    """These unit tests use fake archives; real preflight is covered by integration tests."""
    from corsi.application import doctor, experiment
    from corsi.kernel import recipe

    def validate(path, destination, **kwargs):
        resolved = experiment.load_experiment(path)
        if kwargs.get("cancelled", lambda: False)():
            raise InterruptedError("Cancelled before preparation")
        return dict(
            resolved=resolved,
            checked_recipe=recipe.ResolvedRecipe({}, {}),
            profile=dict(dataset_plan=None),
        )

    monkeypatch.setattr(experiment, "validate_experiment", validate)
    monkeypatch.setattr(recipe, "load_recipe", lambda *a, **kw: recipe.ResolvedRecipe({}, {}))
    monkeypatch.setattr(doctor, "environment_checks", lambda *a, **kw: [])
    # This fixture has no real archive or snapshots. Public-flow integration
    # tests exercise the authoritative usage interpretation separately.
    from corsi.report import usage as experiment_usage

    monkeypatch.setattr(
        experiment_usage,
        "interpretation",
        lambda directory, report: dict(
            deterministic_grading_records=0,
            **{
                key: report["usage"].get(key, 0)
                for key in ("incomplete_usage", "unknown_call_counts", "incomplete_cost")
            },
        ),
    )


@pytest.fixture
def directory(tmp_path):
    config = write_experiment_profile(tmp_path / "searchqa.yaml", "searchqa")
    root = workflow._initialize(tmp_path / "experiment", config)
    (root / "run").mkdir()
    (root / "run/archive.jsonl").write_text("test report boundary")
    return root


@pytest.fixture
def report():
    return dict(
        status="stopped",
        reason="attempt_limit",
        complete_read=True,
        root_id="root",
        selected_version="child",
        attempts=[
            dict(
                attempt_id="attempt-0",
                terminal=dict(
                    event=dict(
                        status="promoted",
                        reason="quality improved",
                        parent=dict(snapshot_id="root"),
                        candidate=dict(snapshot_id="child"),
                    )
                ),
            )
        ],
        evaluations=[
            dict(
                evaluation_id="baseline",
                snapshot_id="root",
                split="val",
                complete=True,
                coverage=1,
                planned=4,
                valid=4,
                metrics=dict(correct=0.5, f1=0.75, tokens=100),
            ),
            dict(
                evaluation_id="test-audit",
                snapshot_id="child",
                split="test",
                complete=True,
                coverage=1,
                planned=8,
                valid=8,
                metrics=dict(correct=0.75, f1=0.9, tokens=110),
            ),
        ],
        usage=dict(
            known_calls=12,
            known_tokens=1320,
            incomplete_usage=0,
            unknown_call_counts=0,
            incomplete_cost=12,
        ),
    )


def test_prepare_failure_retains_diagnostics_and_resume_input(tmp_path, monkeypatch, capsys):
    count = 0

    def prepare(config, destination, **kwargs):
        nonlocal count
        count += 1
        destination.mkdir()
        if count == 1:
            (destination / "partial.json").write_text("retained")
            raise OSError("injected offline preparation failure")
        (destination / "recipe.yaml").write_text("prepared")

    monkeypatch.setattr(workflow, "prepare_validated_experiment", prepare)
    root = tmp_path / "experiment"
    config = write_experiment_profile(tmp_path / "searchqa.yaml", "searchqa")
    args = ["prepare", "--output", str(root), "--offline", "--format", "json"]
    assert main([*args, "--config", str(config)]) == 1
    error = capsys.readouterr()
    assert "injected offline preparation failure" in error.err
    assert (root / "README.md").is_file()
    assert "本次执行失败" in (root / "README.md").read_text()
    assert "injected offline" in (root / "logs/prepare.log").read_text()
    assert list((root / "_debug").glob("*/partial.json"))
    assert main([*args, "--resume"]) == 0
    assert json.loads(capsys.readouterr().out)["model_calls"] == 0
    assert (root / "input/recipe.yaml").is_file()
    assert list((root / "_debug").glob("*/partial.json"))  # No cleanup of failed evidence.
    with pytest.raises(ValueError, match="frozen configuration"):
        workflow.execute(root, resume=True, config=config)
    (root / "input/recipe.yaml").write_text("changed")
    with pytest.raises(ValueError, match="Recipe changed"):
        workflow.execute(root, resume=True, prepare_only=True)


def test_foreign_directory_config_changes_and_output_aliases_are_rejected(
    tmp_path, directory, report, monkeypatch, capsys
):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "notes.txt").write_text("keep")
    config = directory / "reports/experiment.yaml"
    assert (
        main(
            [
                "prepare",
                "--config",
                str(config),
                "--output",
                str(foreign),
                "--format",
                "json",
            ]
        )
        == 2
    )
    result = json.loads(capsys.readouterr().out)
    assert result["exit_code"] == 2
    assert any("must be empty" in check["reason"] for check in result["checks"])
    assert {path.name: path.read_bytes() for path in foreign.iterdir()} == {"notes.txt": b"keep"}
    changed = yaml.safe_load(config.read_text())
    changed["loop"]["max_attempts"] += 1
    config.write_text(yaml.safe_dump(changed))
    with pytest.raises(ValueError, match="Frozen experiment metadata and configuration differ"):
        workflow.execute(directory, resume=True, prepare_only=True)
    monkeypatch.setattr(output, "read_report", lambda _: report)
    external = tmp_path / "external.md"
    external.write_text("preserve")
    (directory / "README.md").symlink_to(external)
    with pytest.raises(ValueError, match="regular file"):
        output.summarize(directory)
    assert external.read_text() == "preserve"


def test_invalid_configuration_and_cancellation_do_not_create_fake_results(tmp_path):
    invalid = tmp_path / "invalid.yaml"
    invalid.write_text("name: missing-required-fields\n")
    untouched = tmp_path / "untouched"
    with pytest.raises(ValueError):
        workflow.execute(untouched, config=invalid, prepare_only=True)
    assert not untouched.exists()
    config = write_experiment_profile(tmp_path / "searchqa.yaml", "searchqa")
    cancelled = tmp_path / "cancelled"
    with pytest.raises(InterruptedError):
        workflow.execute(
            cancelled,
            config=config,
            prepare_only=True,
            cancelled=lambda: True,
        )
    assert not cancelled.exists()


def test_prepare_resume_reports_unreadable_existing_run_as_failure(tmp_path, monkeypatch):
    def prepare(config, destination, **kwargs):
        destination.mkdir()
        (destination / "recipe.yaml").write_text("prepared")

    monkeypatch.setattr(workflow, "prepare_validated_experiment", prepare)
    config = write_experiment_profile(tmp_path / "searchqa.yaml", "searchqa")
    root = tmp_path / "unreadable"
    workflow.execute(root, config=config, prepare_only=True)
    (root / "run").mkdir()
    (root / "run/archive.jsonl").write_text("not a committed archive")
    result, code = workflow.execute(root, resume=True, prepare_only=True)
    assert code == 1 and result["status"] == "unreadable" and result["metrics"] is None
