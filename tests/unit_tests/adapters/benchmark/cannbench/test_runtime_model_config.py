"""CANN startup gives WS workers enough output tokens without changing deadlines."""

import importlib.util
import shutil
from pathlib import Path

import yaml


def test_startup_sets_worker_output_limit_and_preserves_other_settings(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[5] / "examples/cannbench/docker/launch.py"
    spec = importlib.util.spec_from_file_location("cannbench_launch", source)
    launch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launch)
    original = {
        "models": {
            "defaults": [
                {
                    "is_default": True,
                    "model_client_config": {
                        "api_key": "${MODEL_KEY}",
                        "model_name": "GLM-5.4",
                        "timeout": 120,
                        "model_config_obj": {"max_tokens": 8192},
                    },
                    "model_config_obj": {"max_tokens": 8192, "temperature": 0.6},
                },
                {"model_client_config": {"model_name": "fallback", "timeout": 60}},
            ]
        },
        "agents": {"timeout": 3600},
    }
    mounted = tmp_path / "mounted.yaml"
    mounted.write_text(yaml.safe_dump(original), encoding="utf-8")
    runtime = tmp_path / "runtime.yaml"
    shutil.copyfile(mounted, runtime)
    runtime.chmod(0o600)
    mode = runtime.stat().st_mode
    monkeypatch.setattr(launch, "WORKER_MODEL_CONFIG", runtime)
    monkeypatch.setenv("CORSI_EXPERIENCE_ENABLED", "0")
    monkeypatch.setattr(launch.sys, "argv", ["launch.py", "--help"])
    executed = []
    monkeypatch.setattr(launch.os, "execv", lambda executable, args: executed.append(args))

    launch.main()

    expected = yaml.safe_load(mounted.read_text(encoding="utf-8"))
    for model in expected["models"]["defaults"]:
        model["model_client_config"].pop("model_config_obj", None)
        model.setdefault("model_config_obj", {})["max_tokens"] = 65536
    expected["models"]["defaults"][0]["model_client_config"].update(
        stream_idle_timeout=300,
        timeout=360,
    )
    assert yaml.safe_load(runtime.read_text(encoding="utf-8")) == expected
    assert yaml.safe_load(mounted.read_text(encoding="utf-8")) == original
    assert runtime.stat().st_mode == mode
    assert executed[0][1:3] == ["-m", "examples.cannbench.optimize_operator"]


def test_worker_private_env_references_resolve_without_mutating_mounted_profile(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[5] / "examples/cannbench/docker/launch.py"
    spec = importlib.util.spec_from_file_location("cannbench_launch_env", source)
    launch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launch)
    profile = dict(
        models=dict(
            defaults=[
                dict(
                    model_client_config=dict(
                        api_key="${MODEL_KEY}",
                        api_base="${MODEL_URL}",
                        model_name="deepseek-flash",
                        client_provider="OpenAI",
                    )
                )
            ]
        )
    )
    mounted = tmp_path / "mounted.yaml"
    mounted.write_text(yaml.safe_dump(profile), encoding="utf-8")
    runtime = tmp_path / "config.yaml"
    shutil.copyfile(mounted, runtime)
    runtime.chmod(0o600)
    mode = runtime.stat().st_mode
    (tmp_path / ".env").write_text("MODEL_KEY=private-worker-key\nMODEL_URL=https://model.example/v1\n")
    monkeypatch.setenv("MODEL_KEY", "platform-value-must-not-be-used")
    launch.configure_worker_output(runtime)
    client = yaml.safe_load(runtime.read_text())["models"]["defaults"][0]["model_client_config"]
    assert client["api_key"] == "private-worker-key"
    assert client["api_base"] == "https://model.example/v1"
    assert yaml.safe_load(mounted.read_text()) == profile
    assert runtime.stat().st_mode == mode
