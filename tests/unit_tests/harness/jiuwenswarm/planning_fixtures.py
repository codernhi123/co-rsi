# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolate JiuwenSwarm metadata reads from backend and model calls."""

from corsi.adapters.worker.client import AgentClient


def _native(tmp_path, monkeypatch):
    metadata = dict(
        backend="jiuwenswarm",
        source_dir=str(tmp_path / "native/sources/jiuwenswarm"),
        python_executable=str(tmp_path / "native/venv/bin/python"),
    )
    monkeypatch.setattr("corsi.harness.jiuwenswarm.environment.load_environment", lambda directory: metadata)

    def forbidden(*args, **kwargs):
        raise AssertionError("Planning must not probe a backend or invoke a model")

    monkeypatch.setattr("corsi.harness.jiuwenswarm.environment.check_environment", forbidden)
    monkeypatch.setattr(AgentClient, "invoke", forbidden)
    return metadata
