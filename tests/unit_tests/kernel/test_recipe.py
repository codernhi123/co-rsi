# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recipe configuration, assembly and persistent execution contracts."""

import copy
import os
import subprocess
import sys
import time

import pytest
import yaml

from corsi.kernel.recipe import RecipeError, load_recipe, normalize_recipe
from tests.support.recipe import resolve
from tests.support.recipe_components import Target


@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
def test_yaml_python_defaults_paths_and_ownership(recipe_config, tmp_path, monkeypatch):
    recipe_config.pop("loop")
    recipe_config["evaluation"].pop("execution_timeout")
    recipe_config["evaluation"].pop("grading_timeout")
    before = copy.deepcopy(recipe_config)
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe_config, sort_keys=False))
    python = resolve(recipe_config, tmp_path)
    monkeypatch.chdir(tmp_path.parent)
    loaded = load_recipe(path)
    assert loaded.config == python.config
    assert recipe_config == before
    assert loaded.config["loop"]["max_attempts"] == 1
    assert loaded.config["loop"]["max_retries"] == 2
    assert loaded.config["evaluation"]["execution_timeout"] == 5
    assert loaded.config["target"]["source"] == str(tmp_path / "seed")
    changed = loaded.config
    changed["loop"]["max_attempts"] = 99
    assert loaded.config["loop"]["max_attempts"] == 1
    assert not (tmp_path / "prepare.log").exists()
    assert not (tmp_path / "model.jsonl").exists()


def test_recipe_yaml_uses_its_encoding_under_a_non_utf8_locale(recipe_config, tmp_path):
    path = tmp_path / "recipe.yaml"
    path.write_text("# 中文配置\n" + yaml.safe_dump(recipe_config), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8=0",
            "-c",
            "import sys; from corsi.kernel.recipe import load_recipe; load_recipe(sys.argv[1], components=False)",
            str(path),
        ],
        env=dict(os.environ, LC_ALL="C", PYTHONCOERCECLOCALE="0"),
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")


@pytest.mark.parametrize("content", ["a: 1\na: 2", "true: x", "[]", "a: !!python/object:abc {}", "a: &x [*x]"])
def test_invalid_yaml_without_side_effects(tmp_path, content):
    path = tmp_path / "recipe.yaml"
    path.write_text(content)
    with pytest.raises(RecipeError):
        load_recipe(path)
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "path,value",
    [
        (("loop", "max_attempts"), True),
        (("schema_version",), 2),
        (("loop", "total_timeout"), float("inf")),
        (("loop", "stage_timeout"), 0),
        (("loop", "typo"), 1),
        (("evaluation", "repetitions"), False),
        (("scope", "editable"), ["../escape"]),
        (("worker", "api_key"), "sensitive-value"),
    ],
)
def test_invalid_fields_are_located(recipe_config, tmp_path, path, value):
    parent = recipe_config
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    with pytest.raises(RecipeError) as raised:
        resolve(recipe_config, tmp_path)
    assert raised.value.errors
    assert "sensitive-value" not in str(raised.value)
    assert not (tmp_path / "prepare.log").exists()


@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
def test_independent_errors_and_plugin_path(recipe_config, tmp_path):
    recipe_config["loop"]["max_attempts"] = -1
    recipe_config["evaluation"]["repetitions"] = 0
    recipe_config["observability"] = {"log_level": "unknown"}
    with pytest.raises(RecipeError) as raised:
        resolve(recipe_config, tmp_path)
    assert [e["path"] for e in raised.value.errors] == [
        "observability.log_level",
        "loop.max_attempts",
        "evaluation.repetitions",
    ]
    recipe_config.pop("observability")
    recipe_config["loop"]["max_attempts"] = 1
    recipe_config["evaluation"]["repetitions"] = 1
    recipe_config["orchestrator"]["operators"]["optimize"]["config"]["objective"] = ""
    with pytest.raises(RecipeError, match="operators.optimize.config.objective"):
        resolve(recipe_config, tmp_path)


def test_checker_reports_timeout_at_the_bound_component(recipe_config, tmp_path):
    recipe_config["target"]["adapter"].update(module=__name__, name="SlowTarget")
    with pytest.raises(RecipeError) as raised:
        normalize_recipe(recipe_config, base_dir=tmp_path, validation_timeout=0.5)
    assert any(e["path"] == "target.adapter" and "timed out" in e["reason"] for e in raised.value.errors)


@pytest.mark.usefixtures("configuration_checks")
def test_capabilities_require_worker_only_for_evolution(recipe_config, tmp_path):
    recipe_config["worker"] = None
    with pytest.raises(RecipeError, match="Required capabilities"):
        resolve(recipe_config, tmp_path)
    recipe_config["loop"]["max_attempts"] = 0
    assert resolve(recipe_config, tmp_path).config["worker"] is None


def test_uncertain_checker_preserves_evidence(recipe_config, tmp_path, monkeypatch):
    from corsi.kernel import recipe as loader

    temporary = tmp_path / "checker"
    temporary.mkdir()
    marker = temporary / "evidence.json"
    marker.write_text('{"state":"uncertain"}')

    def uncertain(*args, **kwargs):
        raise loader.ExecutionUncertain("termination unconfirmed")

    monkeypatch.setattr(loader.tempfile, "mkdtemp", lambda **kwargs: str(temporary))
    monkeypatch.setattr(loader.ProcessExecutor, "execute", uncertain)
    monkeypatch.setattr(loader.ProcessExecutor, "reconcile", uncertain)
    with pytest.raises(loader.ExecutionUncertain, match="evidence"):
        resolve(recipe_config, tmp_path)
    assert marker.read_text() == '{"state":"uncertain"}'


@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
def test_baseline_cannot_enable_unsupported_capabilities(recipe_config, tmp_path):
    recipe_config["loop"]["max_attempts"] = 0
    recipe_config["orchestrator"]["operators"]["diagnose"] = dict(
        module="tests.unit_tests.kernel.recipe_checks", name="UnsupportedDiagnose"
    )
    with pytest.raises(RecipeError, match="operators.diagnose"):
        resolve(recipe_config, tmp_path)


@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
def test_builtin_parameter_boundaries_match_constructors(recipe_config, tmp_path):
    recipe_config["orchestrator"]["operators"]["optimize"]["config"]["evidence_chars"] = 0
    recipe = resolve(recipe_config, tmp_path)
    assert recipe.config["orchestrator"]["operators"]["optimize"]["config"]["evidence_chars"] == 0
    recipe_config["orchestrator"]["operators"]["filter"]["config"]["python_version"] = [
        sys.version_info.major,
        sys.version_info.minor + 1,
    ]
    with pytest.raises(RecipeError, match="operators.filter.config.python_version"):
        resolve(recipe_config, tmp_path)


def test_removed_pricing_profile_is_rejected(recipe_config, tmp_path):
    recipe_config["loop"].setdefault("budget", {})["pricing_profile"] = "standard"
    with pytest.raises(RecipeError, match="pricing_profile"):
        resolve(recipe_config, tmp_path)


def test_runtime_preflight_failure_stops_before_component_checks(recipe_config, tmp_path, monkeypatch):
    from corsi.kernel import recipe
    from corsi.kernel.dispatch import preflight

    def unavailable(**kwargs):
        raise recipe.ExecutionUncertain("scope termination unconfirmed")

    def unexpected_executor(*args, **kwargs):
        pytest.fail("Components must not run after runtime preflight failed")

    monkeypatch.setattr(preflight, "scope_self_check", unavailable)
    monkeypatch.setattr(recipe, "ProcessExecutor", unexpected_executor)
    with pytest.raises(recipe.ExecutionUncertain, match="scope termination unconfirmed"):
        resolve(recipe_config, tmp_path)
    assert not (tmp_path / "prepare.log").exists()


@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
@pytest.mark.parametrize(
    ("guardrail", "components"),
    [
        ("resource_guard", False),
        ("resource_guard", True),
        ("gepa_minibatch_guard", False),
    ],
)
def test_removed_probe_gate_role_is_rejected_before_preparation(recipe_config, tmp_path, guardrail, components):
    operators = recipe_config["orchestrator"]["operators"]
    operators["filter"] = dict(use=guardrail)
    operators["probe_gate"] = dict(use="simple_hillclimb_gate")
    with pytest.raises(RecipeError) as raised:
        normalize_recipe(recipe_config, base_dir=tmp_path, components=components)
    assert raised.value.errors == [dict(path="orchestrator.operators.probe_gate", reason="Unknown field")]
    assert not (tmp_path / "prepare.log").exists()
    assert not (tmp_path / "model.jsonl").exists()


@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
def test_scheduling_canonical_quotas_resolve(recipe_config, tmp_path):
    recipe_config["loop"]["scheduling"] = dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=3)))
    result = resolve(recipe_config, tmp_path)
    assert result.config["loop"]["scheduling"]["quotas"]["search"]["frontier"] == 2
    assert result.config["loop"]["scheduling"]["quotas"]["compute"]["slots"] == 3


@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
@pytest.mark.parametrize(
    "value",
    [
        dict(max_operator_calls=2, max_active_workers=3),
        dict(calls=2, executions=3),
        dict(quotas=dict(search=dict(frontier=True))),
        dict(quotas=dict(compute=dict(slots=0))),
    ],
)
def test_scheduling_rejects_invalid_limits_or_legacy_keys(recipe_config, tmp_path, value):
    recipe_config["loop"]["scheduling"] = value
    with pytest.raises(RecipeError):
        resolve(recipe_config, tmp_path)


class SlowTarget(Target):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        time.sleep(60)
        return {}


@pytest.mark.unit
def test_retired_batch_recipe_is_rejected(recipe_config, tmp_path):
    recipe_config["orchestrator"]["use"] = "batch"
    with pytest.raises(RecipeError, match="batch orchestrator was retired"):
        normalize_recipe(recipe_config, base_dir=tmp_path, frozen=True)


@pytest.mark.parametrize(
    "module, error",
    (
        ("corsi.adapters.benchmark.context_qa.nq", "ModuleNotFoundError"),
        ("corsi.adapters.benchmark.nq", "ValueError"),
    ),
)
def test_retired_grader_is_rejected_when_wrapped(tmp_path, module, error):
    from corsi.kernel.recipe import ComponentCheck

    binding = dict(
        module="corsi.algorithm.ace.reflection_grading",
        name="ACEReflectionBenchmark",
        config=dict(
            benchmark=dict(
                module=module,
                name="NaturalQuestions",
                config={"manifest": "dataset/manifest.json"},
            )
        ),
    )
    result = ComponentCheck().check(binding, "benchmark", tmp_path)
    assert result["error"]["reason"] == f"Component check failed ({error})"
