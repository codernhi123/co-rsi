# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Doctor CLI read-only operation, validation and exit codes."""

import json
import subprocess
import sys

import pytest
import yaml

from corsi.cli import main
from tests.support.recipe import make_config


def configuration(tmp_path):
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(make_config(tmp_path)))
    return path


def test_default_does_not_spawn_import_plugin_or_write(tmp_path, monkeypatch, capsys):
    path = configuration(tmp_path)
    plugin = tmp_path / "unsafe_plugin.py"
    marker = tmp_path / "imported"
    plugin.write_text(f'from pathlib import Path\nPath({str(marker)!r}).write_text("bad")\n')
    config = yaml.safe_load(path.read_text())
    config["target"]["adapter"] = dict(module="unsafe_plugin", name="Target")
    path.write_text(yaml.safe_dump(config))
    monkeypatch.syspath_prepend(str(tmp_path))
    before = set(tmp_path.rglob("*"))

    def deny(*args, **kwargs):
        pytest.fail("Read-only doctor started a process")

    monkeypatch.setattr(subprocess, "Popen", deny)
    code = main(["doctor", "--recipe", str(path), "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == payload["exit_code"] == 0
    assert not marker.exists() and set(tmp_path.rglob("*")) == before
    assert any(c["id"] == "config.components" and c["status"] == "skip" for c in payload["checks"])


def test_strict_and_redaction(tmp_path, monkeypatch, capsys):
    path = configuration(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "doctor-test-secret")
    assert main(["doctor", "--recipe", str(path), "--strict", "--format", "json"]) == 1
    output = capsys.readouterr()
    assert "doctor-test-secret" not in output.out + output.err
    result = json.loads(output.out)
    assert any(c["status"] == "warn" for c in result["checks"])


def test_cli_model_probe_requires_one_selection(tmp_path, capsys):
    path = configuration(tmp_path)
    assert main(["doctor", "--recipe", str(path), "--probe-model", "--format", "json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert any(
        c["id"] == "model.credentials" and c["mode"] == "active" and c["status"] == "fail" for c in result["checks"]
    )


@pytest.mark.usefixtures("configuration_checks")
def test_components_accept_method_owned_ahe_gate(tmp_path, capsys):
    config = make_config(tmp_path)
    config["orchestrator"] = dict(
        use="ahe",
        config=dict(use_debugger=False),
        operators=dict(
            rollout=dict(use="full_or_random_sampler"),
            diagnose=dict(use="ahe_debugger"),
            optimize=dict(
                use="ahe_agentic_mutator",
                config=dict(
                    objective="Improve the test solver",
                    optimization_object=dict(kind="harness"),
                    agent=dict(backend="command", command=sys.executable, stdin=True),
                ),
            ),
            filter=dict(use="ahe_manifest_filter"),
        ),
    )
    path = tmp_path / "ahe.yaml"
    path.write_text(yaml.safe_dump(config))
    code = main(["doctor", "--recipe", str(path), "--components", "--format", "json"])
    result = json.loads(capsys.readouterr().out)
    assert code == 0, [(c["id"], c["reason"]) for c in result["checks"] if c["status"] in ("fail", "blocked")]
    assert any(c["id"] == "config.components" and c["status"] == "pass" for c in result["checks"])
    config["orchestrator"]["operators"]["gate"] = dict(use="simple_hillclimb_gate")
    path.write_text(yaml.safe_dump(config))
    assert main(["doctor", "--recipe", str(path), "--components", "--format", "json"]) == 2
    rejected = json.loads(capsys.readouterr().out)
    assert any(c["id"] == "config.data" and "fixed" in c["reason"] for c in rejected["checks"])


@pytest.mark.usefixtures("local_component_checks")
def test_preparation_environment_failure_has_no_business_writes(tmp_path, monkeypatch):
    from corsi.application.doctor import PreflightError
    from corsi.kernel.assembly import create_run
    from corsi.kernel.recipe import normalize_recipe

    config = make_config(tmp_path)
    config["worker"] = dict(
        client=dict(
            module="corsi.substrate.metering.model_client",
            name="AgentCoreClient",
            config=dict(
                model="test",
                client_provider="OpenAI",
                api_base="https://example.invalid/v1",
                api_key_env="CORSI_TEST_ABSENT",
            ),
        ),
        provider="openai",
        model_name="test",
    )
    monkeypatch.delenv("CORSI_TEST_ABSENT", raising=False)
    recipe = normalize_recipe(config, base_dir=tmp_path)
    destination = tmp_path / "blocked"
    with pytest.raises(PreflightError, match="model.credentials"):
        with create_run(recipe, run_dir=destination):
            pytest.fail("Preparation started without required credentials")
    assert not destination.exists()
