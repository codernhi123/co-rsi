# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source requests are rejected through public entry points before side effects."""

import socket
import subprocess
import urllib.request

import pytest
import yaml

from corsi.application.experiment import load_experiment
from corsi.cli import main
from corsi.harness.claude import SOURCE_UNAVAILABLE


@pytest.mark.parametrize("entry", ["prepare"])
def test_claude_source_is_rejected_before_preparation(tmp_path, monkeypatch, capsys, entry):
    destination = tmp_path / "unreachable"

    def unexpected(*args, **kwargs):
        pytest.fail("An unavailable Claude source request attempted network or process execution")

    if entry != "setup":
        seed = tmp_path / "claude-base.yaml"
        seed.write_text(
            yaml.safe_dump(
                {
                    "name": "claude-hello",
                    "target": {"kind": "agent", "backend": "claude", "system_prompt": "Hello"},
                    "orchestrator": {"use": "evaluation", "operators": {}},
                    "loop": {"max_attempts": 0, "run_seed": 42},
                    "evaluation": {"benchmark": {"use": "hello_world", "config": {"seed": 42, "counts": {"test": 1}}}},
                }
            )
        )
        config = load_experiment(seed)["config"]
        if entry == "prepare":
            config["target"]["backend"] = "claude-source"
        else:
            config["target"]["runtime"]["source_environment"] = str(tmp_path / "source")
        path = tmp_path / "experiment.yaml"
        path.write_text(yaml.safe_dump(config))
        args = ["prepare", "--config", str(path), "--output", str(destination)]
    else:
        args = ["agent", "setup", "--backend", "claude-source", "--directory", str(destination)]
    monkeypatch.setattr(subprocess, "Popen", unexpected)
    monkeypatch.setattr(socket, "create_connection", unexpected)
    monkeypatch.setattr(urllib.request, "urlopen", unexpected)
    assert main([*args, "--format", "json"]) == 2
    result = capsys.readouterr()
    assert SOURCE_UNAVAILABLE in result.out + result.err
    assert not destination.exists()
