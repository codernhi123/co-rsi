# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated CLI agent check and model-free experiment plan contracts."""

import io
import json
from contextlib import redirect_stderr, redirect_stdout

import pytest

from corsi.cli import main
from corsi.harness.assets import asset
from tests.unit_tests.run.experiment_configurations import write_config


def test_model_free_check_reports_packaged_framework_version(monkeypatch, capsys):
    from packaging.requirements import Requirement

    from corsi.harness import environment

    project = environment.tomllib.loads(asset("framework-project").read_text())["project"]
    raw_deps = [
        *project.get("dependencies", ()),
        *project.get("optional-dependencies", {}).get("openjiuwen", ()),
    ]
    expected = next(
        str(Requirement(item).specifier)
        for item in raw_deps
        if Requirement(item).name.lower() == "openjiuwen"
    )
    monkeypatch.setattr(environment.importlib.metadata, "version", lambda _: "0.1.20.post1")

    code = main(["agent", "check", "--format", "json"])

    result = json.loads(capsys.readouterr().out)
    assert result["model_calls"] == 0
    assert result["framework_openjiuwen"]["expected"] == expected
    assert code == (0 if result["ready"] else 1)


@pytest.mark.unit
def test_plan_is_model_free_and_legacy_prepare_is_removed(tmp_path):
    path = write_config(tmp_path / "searchqa.yaml")
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(["agent", "plan", "--config", str(path), "--format", "json"])
    assert code == 0, stderr.getvalue()
    result = json.loads(stdout.getvalue())
    assert result["model_calls"] == 0 and result["config"]["evaluation"]["benchmark"]["use"] == "searchqa"
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        code = main(
            [
                "agent",
                "prepare",
                "--config",
                str(path),
                "--scenario",
                "aime",
                "--output",
                str(tmp_path / "out"),
            ]
        )
    assert code == 2 and not (tmp_path / "out").exists()
