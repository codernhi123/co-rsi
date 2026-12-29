# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated harness agentic binding, JiuwenSwarm profile wiring, and LiteAgent isolated baseline contracts."""

import sys
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from corsi.application.experiment import ExperimentError, _merge, load_experiment
from corsi.harness.harness_options import native_llm, normalize_native
from corsi.harness.jiuwenswarm.runtime.profile import prompt_profile_identity
from tests.support.paths import PROJECT


@pytest.mark.unit
def test_public_experiment_freezes_profile_before_recipe_preparation(tmp_path, monkeypatch):
    from corsi.application.experiment import load_experiment, plan_experiment
    from corsi.application.recipe.composition import verify_frozen
    from tests.unit_tests.run.experiment_configurations import entry, write_single_config

    path = tmp_path / "public.yaml"
    path.write_text(
        yaml.safe_dump(entry(benchmark="searchqa", harness="jiuwenswarm", mode="baseline", dataset="sampled")),
        encoding="utf-8",
    )
    write_single_config(path, yaml.safe_load(path.read_text()))
    resolved = load_experiment(path)
    expected = prompt_profile_identity("qa_skill_v1")
    assert resolved["config"]["target"]["runtime"]["prompt_profile_identity"] == expected
    verify_frozen(resolved, resolved["config"])
    monkeypatch.setattr(
        "corsi.harness.jiuwenswarm.environment.load_environment",
        lambda _: dict(backend="jiuwenswarm", source_dir=str(tmp_path), python_executable=sys.executable),
    )
    plan = plan_experiment(path, tmp_path / "prepared")
    assert plan["profile"]["runtime"]["prompt_profile_identity"] == expected
    assert plan["recipe"]["target"]["adapter"]["config"]["prompt_profile_identity"] == expected
    assert not (tmp_path / "prepared").exists()

    # A persisted execution configuration must reject later trusted-code drift.
    frozen = tmp_path / "frozen.yaml"
    frozen.write_text(yaml.safe_dump(resolved["config"]), encoding="utf-8")
    changed = deepcopy(expected)
    changed["profile_version"] = "unknown"
    monkeypatch.setattr("corsi.harness.jiuwenswarm.runtime.profile.prompt_profile_identity", lambda _: changed)
    with pytest.raises(ValueError, match="identity changed"):
        load_experiment(frozen)


@pytest.mark.unit
@pytest.mark.usefixtures("local_component_checks")
def test_resume_accepts_formatting_but_rejects_profile_version_change(tmp_path, monkeypatch):
    from corsi.application import experiment_run
    from corsi.application.experiment import plan_experiment
    from corsi.harness.jiuwenswarm.runtime import profile
    from corsi.kernel.recipe import RecipeError
    from tests.unit_tests.run.experiment_configurations import write_config

    config = write_config(
        tmp_path / "public.yaml",
        benchmark="aime",
        harness="jiuwenswarm",
        mode="baseline",
        dataset="sampled",
    )
    monkeypatch.setattr(
        "corsi.application.experiment.load_managed_environment",
        lambda *args: dict(source_dir=str(tmp_path), python_executable=sys.executable),
    )
    root = tmp_path / "experiment"
    plan = plan_experiment(config, root / "input")
    run = experiment_run._initialize(root, config, plan=plan)
    report = run / "reports/experiment.yaml"
    frozen = report.read_bytes()

    class PreparationReached(Exception):
        pass

    def stop_before_preparation(*args, **kwargs):
        raise PreparationReached

    monkeypatch.setattr("corsi.application.doctor.environment_checks", stop_before_preparation)
    with pytest.raises(PreparationReached):
        experiment_run.execute(run, resume=True, prepare_only=True, offline=True)

    bundled = Path(profile.__file__).parent
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    for name in profile.profile_file_names("qa_skill_v1"):
        (runtime / name).write_bytes((bundled / name).read_bytes())
    guard = runtime / "prompt_guard.py"
    guard.write_bytes(guard.read_bytes() + b"\n")
    monkeypatch.setattr(profile, "__file__", str(runtime / "profile.py"))

    with pytest.raises(PreparationReached):
        experiment_run.execute(run, resume=True, prepare_only=True, offline=True)

    monkeypatch.setattr(profile, "PROFILE_VERSION", "unknown")
    with pytest.raises(RecipeError, match=r"target\.adapter\.config: Component check failed"):
        experiment_run.execute(run, resume=True, prepare_only=True, offline=True)
    assert report.read_bytes() == frozen
    assert not (run / "logs").exists()


@pytest.mark.parametrize("name", ["aime", "searchqa"])
def test_config_reaches_native_model_and_preserves_default_profile(monkeypatch, name):
    for key, value in dict(
        OPENAI_API_KEY="local-key",
        OPENAI_BASE_URL="http://local",
        MODEL_NAME="deepseek-v4-flash",
    ).items():
        monkeypatch.setenv(key, value)
    config = load_experiment(PROJECT / f"tests/fixtures/liteagent-isolated-baseline/{name}.yaml")["config"]
    target = normalize_native(dict(config["target"]["runtime"], backend="liteagent"), PROJECT)
    llm = native_llm(target)
    assert llm["reasoning_effort"] == "high" and llm["llm_max_retries"] == 1
    assert llm["max_tokens"] == 16384 and llm["model_name"] == "deepseek-v4-flash"
    assert target["max_turns"] == 10 and target["timeout"] == 300
    assert target["enable_file_tools"] and target["model_only_network"]
    assert config["loop"]["max_attempts"] == 0 and config["evaluation"]["recovery"]["max_retries"] == 0


@pytest.mark.parametrize(
    "override",
    [
        dict(loop=dict(max_attempts=1)),
        dict(target=dict(runtime=dict(container_image=""))),
        dict(target=dict(runtime=dict(enable_file_tools=False))),
        dict(target=dict(runtime=dict(model_only_network=False))),
    ],
)
def test_native_profile_requires_isolation_and_cannot_evolve(tmp_path, override):
    base = yaml.safe_load((PROJECT / "tests/fixtures/liteagent-isolated-baseline/aime.yaml").read_text())
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(_merge(base, override)))
    with pytest.raises((ValueError, ExperimentError)):
        load_experiment(path)
