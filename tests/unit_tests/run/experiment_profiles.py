# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Neutral single-file Experiment fixtures for tests of QA behavior."""

from pathlib import Path


def experiment_profile(name):
    filename = "searchqa-smoke" if name == "searchqa" else name
    return Path(__file__).parents[2] / "fixtures/experiment-profiles" / (filename + ".yaml")


def write_experiment_profile(path, name):
    path.write_bytes(experiment_profile(name).read_bytes())
    return path


def fixture_source_plan(monkeypatch, definition, raw):
    """Expose the same synthetic source manifest to preflight and preparation."""
    from corsi.application import experiment

    original = experiment.plan_experiment

    def planned(*args, **kwargs):
        plan = original(*args, **kwargs)
        plan["data_plan"] = dict(definition, cache_key=raw.name)
        return plan

    monkeypatch.setattr(experiment, "plan_experiment", planned)
    for key, value in [
        ("OPENAI_API_KEY", "offline-fixture"),
        ("OPENAI_BASE_URL", "https://example.invalid/v1"),
        ("MODEL_NAME", "offline"),
        ("WORKER_MODEL_NAME", "offline"),
    ]:
        monkeypatch.setenv(key, value)
