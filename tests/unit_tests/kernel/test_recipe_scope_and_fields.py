# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contracts for CATEGORIES, algorithm scope_limit, round max_attempts, seeds, artifact_group, and WARN channel."""

import importlib.util
from copy import deepcopy

import pytest
import yaml

from corsi.harness.components import CATEGORIES, rules
from corsi.kernel.recipe import RecipeError, normalize_recipe
from corsi.orchestration.assembly import load
from corsi.orchestration.orchestrator import BUILTINS
from corsi.orchestration.scope_limit import load_scope_limit, validate_scope_limit_declaration
from tests.support.paths import PROJECT
from tests.support.recipe import offline_recipe

pytestmark = pytest.mark.unit


def _load_lint_module():
    spec = importlib.util.spec_from_file_location("agent_lint_check", PROJECT / "scripts/agent_lint/check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _group_recipe(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir(parents=True, exist_ok=True)
    for role in ("alpha", "beta"):
        (seed / f"{role}.py").write_text("x = 1\n", encoding="utf-8")
    doc = yaml.safe_load((PROJECT / "examples/tetris_group/recipe-container.yaml").read_text(encoding="utf-8"))
    doc["target"]["source"] = str(seed)
    return doc


def _method_recipe(tmp_path, orchestrator_use, *, operators=None, scope=None, extra_config=None):
    seed = tmp_path / "seed"
    seed.mkdir(parents=True, exist_ok=True)
    (seed / "prompts").mkdir(exist_ok=True)
    (seed / "prompts/system.md").write_text("base system prompt\n", encoding="utf-8")
    (seed / "skills/main").mkdir(parents=True, exist_ok=True)
    (seed / "skills/main/SKILL.md").write_text("---\nname: main\ndescription: skill\n---\nbody\n", encoding="utf-8")
    (seed / "solver.py").write_text("def solve():\n    return 1\n", encoding="utf-8")
    doc = offline_recipe()
    doc["scope"] = scope or {"editable": ["prompts/system.md"], "readonly": [], "no_access": []}
    doc["orchestrator"] = {
        "use": orchestrator_use,
        "config": extra_config or {},
        "operators": operators
        or {
            "select": {"use": "greedy_best"},
            "rollout": {"use": "full_or_random_sampler"},
            "diagnose": {"use": "gepa_reflection"},
            "optimize": {"use": "gepa_instruction"},
            "filter": {"use": "gepa_minibatch_guard"},
            "gate": {"use": "population_admission_gate"},
        },
    }
    return doc


def test_categories_closed_vocabulary_and_lint_checks(tmp_path):
    assert CATEGORIES == frozenset({"prompt", "skill", "tool", "plugin", "code", "config"})
    with pytest.raises(ValueError, match="Unknown component category"):
        rules({"instruction": ["prompts/**"]})

    lint = _load_lint_module()
    assert lint.resource_manifest_diagnostics(PROJECT) == []
    assert lint.algorithm_recipe_diagnostics(PROJECT) == []

    bad_manifest = tmp_path / "corsi/harness/custom"
    bad_manifest.mkdir(parents=True)
    (bad_manifest / "resources.yaml").write_text("custom:\n  instruction:\n  - prompts/**\n", encoding="utf-8")
    assert any("RESOURCE_CATEGORY" in item for item in lint.resource_manifest_diagnostics(tmp_path))

    bad_algo = tmp_path / "corsi/algorithm/custom"
    bad_algo.mkdir(parents=True)
    (bad_algo / "recipe.yaml").write_text("name: custom\n", encoding="utf-8")
    assert any("ALGORITHM_SCOPE_LIMIT" in item for item in lint.algorithm_recipe_diagnostics(tmp_path))

    with pytest.raises(ValueError, match="Unknown field"):
        validate_scope_limit_declaration({"editable": ["prompt"], "readonly": [], "max_files": 1})


def test_algorithm_scope_limit_enforcement_full_recipe_rejection_and_frozen_bypass(tmp_path):
    assert load_scope_limit("population") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("ace") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("opro") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("skillopt") == {"editable": ["skill"], "readonly": []}
    assert load_scope_limit("skilladam") == {"editable": ["skill"], "readonly": "any"}
    assert load_scope_limit("evo_harness") == {"editable": ["skill"], "readonly": []}
    assert load_scope_limit("evoprompt") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("textgrad") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("miprov2") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("dynamic_cheatsheet") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("memevolve") == {"editable": ["code", "config"], "readonly": "any"}
    open_algos = (
        "ahe",
        "arbor",
        "dgm",
        "hyperagents",
        "meta_harness",
        "hgm",
        "rrsi",
        "adas",
        "modular_rsi",
        "darwinx",
        "autosaddler",
        "harness2",
    )
    for open_algo in open_algos:
        assert load_scope_limit(open_algo) == {"editable": "any", "readonly": "any"}
    assert load_scope_limit("default") is None

    # Full Recipe rejects top-level scope_limit declaration
    doc = _method_recipe(tmp_path, "default", operators={
        "select": {"use": "greedy_best"},
        "rollout": {"use": "full_or_random_sampler"},
        "diagnose": {"use": "raw_passthrough"},
        "optimize": {
            "use": "targeted_component_mutator",
            "config": {"objective": "improve"},
        },
        "filter": {"use": "resource_guard"},
        "gate": {"use": "simple_hillclimb_gate"},
    })
    doc["scope_limit"] = {"editable": ["prompt"], "readonly": []}
    with pytest.raises(RecipeError, match="scope_limit: .*cannot be set in a Recipe"):
        normalize_recipe(doc, base_dir=tmp_path, components=False)

    # Direct Recipe: SkillOpt rejects non-skill editable or readonly paths, bypasses when frozen=True
    skillopt_doc = _method_recipe(
        tmp_path,
        "skillopt",
        scope={"editable": ["prompts/system.md"], "readonly": [], "no_access": []},
        operators={
            "diagnose": {"use": "skillopt_reflection"},
            "optimize": {"use": "skillopt_update"},
            "filter": {"use": "resource_guard"},
        },
    )
    with pytest.raises(RecipeError, match="SkillOpt observes and edits only skills/"):
        normalize_recipe(skillopt_doc, base_dir=tmp_path, components=False)
    frozen_skillopt = normalize_recipe(skillopt_doc, base_dir=tmp_path, components=False, frozen=True)
    assert frozen_skillopt.config["scope"]["editable"] == ["prompts/system.md"]

    # Direct Recipe: population rejects readonly entries unless frozen=True
    pop_doc = _method_recipe(
        tmp_path,
        "population",
        scope={"editable": ["prompts/system.md"], "readonly": ["skills/main/SKILL.md"], "no_access": []},
    )
    with pytest.raises(RecipeError, match="scope.readonly: population does not permit readonly"):
        normalize_recipe(pop_doc, base_dir=tmp_path, components=False)
    assert normalize_recipe(pop_doc, base_dir=tmp_path, components=False, frozen=True)


def test_legacy_round_limit_rejected_and_rrsi_divisibility_removed(tmp_path):
    legacy_doc = _method_recipe(
        tmp_path,
        "population",
        extra_config={"max_iterations": 4},
    )
    with pytest.raises(RecipeError, match="orchestrator.config.max_iterations: Unknown field"):
        normalize_recipe(legacy_doc, base_dir=tmp_path, components=False)

    # RRSI interprets max_attempts as rounds (3 rounds with candidates_per_round=2 is valid)
    rrsi_doc = _method_recipe(
        tmp_path,
        "rrsi",
        operators={
            "select": {"use": "latest_accepted"},
            "rollout": {"use": "full_or_random_sampler"},
            "diagnose": {"use": "raw_passthrough"},
            "optimize": {"use": "rrsi_patch", "config": {"objective": "improve"}},
            "filter": {"use": "rrsi_critic"},
            "gate": {"use": "rrsi_gate"},
        },
        extra_config={"candidates_per_round": 2, "feedback_scope": "val_aggregates"},
    )
    rrsi_doc["loop"]["max_attempts"] = 3
    resolved_rrsi = normalize_recipe(rrsi_doc, base_dir=tmp_path, components=False)
    assert resolved_rrsi.config["loop"]["max_attempts"] == 3


def test_orchestrator_seed_retirement_and_frozen_exception(tmp_path):
    retired = frozenset(use for use in BUILTINS if load(use).retires_orchestrator_seed)
    assert retired == frozenset(
        {
            "population",
            "ace",
            "skillopt",
            "evo_harness",
            "evoprompt",
            "dgm",
            "hyperagents",
            "meta_harness",
            "arbor",
            "adas",
            "modular_rsi",
            "darwinx",
            "autosaddler",
            "harness2",
            "textgrad",
            "miprov2",
            "skilladam",
            "dynamic_cheatsheet",
            "memevolve",
            "artifact_group",
        }
    )
    doc = _method_recipe(tmp_path, "population", extra_config={"seed": 42})
    with pytest.raises(RecipeError, match="Use loop.run_seed instead of orchestrator.config.seed"):
        normalize_recipe(doc, base_dir=tmp_path, components=False)
    frozen = normalize_recipe(doc, base_dir=tmp_path, components=False, frozen=True)
    assert frozen.config["orchestrator"]["config"]["seed"] == 42


@pytest.mark.parametrize(
    "method",
    [
        "arbor",
        "evoprompt",
        "adas",
        "modular_rsi",
        "darwinx",
        "autosaddler",
        "harness2",
        "textgrad",
        "miprov2",
        "skilladam",
        "dynamic_cheatsheet",
        "memevolve",
    ],
)
def test_unified_experiment_plan_and_normalize_idempotent(tmp_path, method):
    from corsi.application.experiment import plan_experiment

    cfg_doc = {
        "name": f"searchqa-{method}",
        "target": {"kind": "agent", "backend": "liteagent", "runtime": {"trusted_model_gateway": True}},
        "orchestrator": {"preset": method},
        "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
    }
    if method in {"adas", "modular_rsi", "darwinx", "autosaddler", "harness2"}:
        cfg_doc["scope"] = {
            "editable": ["prompt", "code"],
            "readonly": [],
            "modules": {"instruction": ["prompts/system.md"], "core": ["runtime/agent.py"]},
        }
    elif method == "skilladam":
        cfg_doc["scope"] = {"editable": ["skill"], "readonly": ["prompt"]}
    elif method == "memevolve":
        cfg_doc["scope"] = {"editable": ["code", "config"], "readonly": ["prompt"]}
    cfg_path = tmp_path / f"{method}.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_doc, sort_keys=False), encoding="utf-8")
    plan_dir = tmp_path / f"plan-{method}"
    planned = plan_experiment(cfg_path, plan_dir)
    assert "seed" not in planned["recipe"]["orchestrator"]["config"]
    normalize_recipe(planned["recipe"], base_dir=plan_dir, components=False)


def test_artifact_group_three_stages_and_legacy_six_stages(tmp_path):
    doc = _group_recipe(tmp_path)
    resolved = normalize_recipe(doc, base_dir=tmp_path, components=False)
    assert set(resolved.config["orchestrator"]["operators"]) == {"optimize", "filter", "gate"}
    assert resolved.warnings == ()

    # evaluation_seed is preserved as domain seed
    with_eval_seed = deepcopy(doc)
    with_eval_seed["orchestrator"]["config"] = {"evaluation_seed": 7}
    assert normalize_recipe(with_eval_seed, base_dir=tmp_path, components=False).config["orchestrator"]["config"][
        "evaluation_seed"
    ] == 7

    # Legacy 6-stage group placeholders are rejected (both live and frozen)
    legacy = deepcopy(doc)
    legacy["orchestrator"]["operators"].update(
        {
            "select": {"use": "greedy_best"},
            "rollout": {"use": "full_or_random_sampler"},
            "diagnose": {"use": "raw_passthrough"},
        }
    )
    with pytest.raises(RecipeError, match="Stage is not called by this orchestrator"):
        normalize_recipe(legacy, base_dir=tmp_path, components=False)
    with pytest.raises(RecipeError, match="Stage is not called by this orchestrator"):
        normalize_recipe(legacy, base_dir=tmp_path, components=False, frozen=True)


def test_retired_experiments_directory_lint_rejects_files(tmp_path):
    check = _load_lint_module()

    assert check.retired_directory_diagnostics(tmp_path) == []
    rogue = tmp_path / "experiments/demo/pilot.yaml"
    rogue.parent.mkdir(parents=True)
    rogue.write_text("target:\n  kind: agent\n", encoding="utf-8")
    issues = check.retired_directory_diagnostics(tmp_path)
    assert len(issues) == 1
    assert "RETIRED_DIRECTORY" in issues[0]

    research = tmp_path / "docs/research/demo/README.md"
    research.parent.mkdir(parents=True)
    research.write_text("# retired\n", encoding="utf-8")
    issues = check.retired_directory_diagnostics(tmp_path)
    assert len(issues) == 2
    assert all("RETIRED_DIRECTORY" in item for item in issues)
    assert any(item.startswith("docs/research/") for item in issues)


def test_named_worker_models_recipe_validation_and_shared_meter(tmp_path, monkeypatch):
    from corsi.contracts.models import OperatorContext
    from corsi.kernel.dispatch.worker_model import build_models

    assert dict(OperatorContext(call_id="d1", config={}).models) == {}

    legacy = offline_recipe()
    legacy["target"]["source"] = str((tmp_path / "seed").resolve())
    (tmp_path / "seed").mkdir(exist_ok=True)
    legacy["worker"] = {
        "provider": "openai-compatible",
        "model_name": "main-model",
        "client": {"module": "corsi.substrate.metering.model_client", "name": "AgentCoreClient", "config": {}},
    }
    legacy_resolved = normalize_recipe(deepcopy(legacy), components=False, base_dir=tmp_path)
    assert "models" not in legacy_resolved.config["worker"]

    with_models = deepcopy(legacy)
    with_models["worker"]["models"] = {
        "research": {
            "provider": "openai-compatible",
            "model_name": "gpt-5-mini",
            "client": {
                "module": "corsi.substrate.metering.model_client",
                "name": "AgentCoreClient",
                "config": {"model": "gpt-5-mini"},
            },
        }
    }
    resolved = normalize_recipe(with_models, components=False, base_dir=tmp_path)
    assert set(resolved.config["worker"]["models"]) == {"research"}

    bad_empty = deepcopy(legacy)
    bad_empty["worker"]["models"] = {}
    with pytest.raises(RecipeError, match="nonempty mapping"):
        normalize_recipe(bad_empty, components=False, base_dir=tmp_path)

    bad_name = deepcopy(legacy)
    bad_name["worker"]["models"] = {"BadName": deepcopy(with_models["worker"]["models"]["research"])}
    with pytest.raises(RecipeError, match="lowercase letters"):
        normalize_recipe(bad_name, components=False, base_dir=tmp_path)

    from corsi.substrate.execution.supervisor import encode

    monkeypatch.setattr("corsi.kernel.dispatch.preflight.scope_self_check", lambda **_kw: None)

    class _FakeExecutor:
        def __init__(self, _temp):
            pass

        def execute(self, _path, _ref, _method, args, **_kw):
            return {
                "status": "completed",
                "value": encode(
                    {
                        "config": args[0].get("config", {}),
                        "implementation": {
                            "metering": "external",
                            "required_capabilities": [],
                            "execution_timeout": 30,
                            "grading_timeout": 30,
                        },
                        "input_resources": [],
                    }
                ),
            }

        def reconcile(self):
            return None

    monkeypatch.setattr("corsi.kernel.recipe.ProcessExecutor", _FakeExecutor)

    resolved_full = normalize_recipe(deepcopy(with_models), components=True, base_dir=tmp_path)
    assert resolved_full.config["worker"]["models"]["research"]["model_name"] == "gpt-5-mini"

    bad_mismatch = deepcopy(with_models)
    bad_mismatch["worker"]["models"]["research"]["model_name"] = "wrong-model"
    with pytest.raises(RecipeError, match=r"worker\.models\.research\.model_name"):
        normalize_recipe(bad_mismatch, components=True, base_dir=tmp_path)

    class _FakeMeterClient:
        metering = "external"

        def __init__(self, tag="main"):
            self.tag = tag
            self.model_name = f"model-{tag}"

    class _FakeExternalAgentClient:
        usage_protocol = "corsi.external-agent.v1"

    monkeypatch.setattr(
        "corsi.kernel.dispatch.worker_model.construct",
        lambda ref: _FakeExternalAgentClient() if ref.get("external") else _FakeMeterClient(ref.get("tag", "main")),
    )
    exec_dir = tmp_path / "exec"
    exec_dir.mkdir()
    primary, named = build_models(
        exec_dir,
        {
            "model": {
                "provider": "openai-compatible",
                "model_name": "main-model",
                "client": {"tag": "main"},
                "models": {
                    "research": {
                        "provider": "openai-compatible",
                        "model_name": "gpt-5-mini",
                        "client": {"tag": "research"},
                    }
                },
            },
            "meter": {},
            "facts": [],
            "context": {"run_id": "run-1", "purpose": "worker_usage", "stage": "optimize", "attempt_id": "a1"},
        },
    )
    assert set(named) == {"research"}
    assert named["research"]._model.meter is primary._model.meter

    with pytest.raises(ValueError, match="Named Worker models require a metered model Worker"):
        build_models(
            exec_dir,
            {
                "model": {
                    "provider": "openai-compatible",
                    "model_name": "ext",
                    "client": {"external": True},
                    "models": {
                        "research": {"provider": "openai-compatible", "model_name": "r", "client": {"tag": "research"}}
                    },
                },
                "meter": {},
                "facts": [],
                "context": {"run_id": "run-1", "purpose": "worker_usage", "stage": "optimize", "attempt_id": "a1"},
            },
        )


def test_h2_load_experiment_wallace_worker_recipe_model_env_and_cost_policy(tmp_path, monkeypatch):
    from pathlib import Path

    from corsi.application.experiment import ExperimentError, load_experiment

    # 1. load_experiment validates Wallace AgentCoreClient fields & rejects invalid worker.models.
    ex_path = PROJECT / "examples/searchqa/variants/liteagent-searchqa-wallace.yaml"
    base_doc = yaml.safe_load(ex_path.read_text(encoding="utf-8"))

    ok_doc = deepcopy(base_doc)
    ok_doc["worker"]["temperature"] = 0.2
    ok_doc["worker"]["max_tokens"] = None
    ok_file = tmp_path / "ok.yaml"
    ok_file.write_text(yaml.safe_dump(ok_doc), encoding="utf-8")
    loaded = load_experiment(ok_file)
    assert loaded["config"]["worker"]["temperature"] == 0.2
    assert loaded["config"]["worker"]["max_tokens"] is None

    bad_doc = deepcopy(base_doc)
    bad_doc["worker"]["models"] = "NOT_A_DICT"
    bad_file = tmp_path / "bad.yaml"
    bad_file.write_text(yaml.safe_dump(bad_doc), encoding="utf-8")
    with pytest.raises(ExperimentError, match="worker.models"):
        load_experiment(bad_file)

    # 2. normalize_recipe(..., components=True) accepts experience.model with model_env (no KeyError: 'model').
    rec = offline_recipe()
    (tmp_path / "seed").mkdir(exist_ok=True)
    (tmp_path / "seed" / "solver.py").write_text("x = 1\n", encoding="utf-8")
    rec["target"]["source"] = str(tmp_path / "seed")
    rec["experience"] = {
        "operator": {"module": "corsi.orchestration.experience.summary", "name": "ModelExperience", "config": {}},
        "model": {
            "client": {
                "module": "corsi.substrate.metering.model_client",
                "name": "AgentCoreClient",
                "config": {
                    "client_provider": "OpenAI",
                    "api_key_env": "DUMMY_EXP_KEY",
                    "model_env": "DUMMY_EXP_MODEL",
                    "api_base_env": "DUMMY_EXP_BASE",
                },
            },
            "provider": "openai-compatible",
            "model_name": "environment-selected-agent",
        },
    }
    monkeypatch.setenv("DUMMY_EXP_KEY", "k")
    monkeypatch.setenv("DUMMY_EXP_MODEL", "gpt-4o")
    monkeypatch.setenv("DUMMY_EXP_BASE", "https://api.example.com/v1")
    normalized = normalize_recipe(rec, base_dir=tmp_path, components=True)
    assert normalized.config["experience"]["model"]["model_name"] == "environment-selected-agent"

    # 3. assembly cost-policy resolves model_env and checks worker.models against prices.yaml.
    from corsi.kernel.assembly import create_run

    monkeypatch.setenv("REPRO_COST_MODEL", "gpt-4o")
    monkeypatch.setenv("REPRO_COST_RESEARCH_MODEL", "gpt-4o")
    monkeypatch.setenv("REPRO_COST_KEY", "k")
    monkeypatch.setenv("REPRO_COST_BASE", "https://api.example.com/v1")
    prices_dir = tmp_path / "corsi"
    prices_dir.mkdir(exist_ok=True)
    prices_file = prices_dir / "model_prices.yaml"
    prices_file.write_text(
        yaml.safe_dump(
            {
                "unit": "per_million_tokens",
                "providers": {
                    "openai-compatible": {
                        "models": {
                            "gpt-4o": {
                                "currency": "USD",
                                "pricing": {
                                    "mode": "fixed",
                                    "rates": {
                                        "input": "2.5",
                                        "cache_read": "1.25",
                                        "cache_write": "2.5",
                                        "output": "10.0",
                                    },
                                },
                            }
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cost_rec = offline_recipe()
    cost_rec["target"]["source"] = str(tmp_path / "seed")
    cost_rec["loop"]["budget"] = {"token_limit": None, "cost_limit": "5.0"}
    cost_rec["worker"] = {
        "client": {
            "module": "corsi.substrate.metering.model_client",
            "name": "AgentCoreClient",
            "config": {
                "client_provider": "OpenAI",
                "api_key_env": "REPRO_COST_KEY",
                "model_env": "REPRO_COST_MODEL",
                "api_base_env": "REPRO_COST_BASE",
            },
        },
        "provider": "openai-compatible",
        "model_name": "environment-selected-agent",
        "models": {
            "research": {
                "client": {
                    "module": "corsi.substrate.metering.model_client",
                    "name": "AgentCoreClient",
                    "config": {
                        "client_provider": "OpenAI",
                        "api_key_env": "REPRO_COST_KEY",
                        "model_env": "REPRO_COST_RESEARCH_MODEL",
                        "api_base_env": "REPRO_COST_BASE",
                    },
                },
                "provider": "openai-compatible",
                "model_name": "environment-selected-agent",
            }
        },
    }
    from tests.support.recipe import journal

    run_dir = tmp_path / "cost_run"
    with create_run(normalize_recipe(cost_rec, base_dir=tmp_path), run_dir=Path(run_dir)) as run:
        policy = journal(Path(run_dir), run.run_id).get("recipe:cost-policy")
    assert policy is not None
    assert policy["cost_limit_ignored_reason"] is None

    monkeypatch.setenv("REPRO_COST_RESEARCH_MODEL", "unpriced-model")
    unpriced_run_dir = tmp_path / "cost_run_unpriced"
    with create_run(normalize_recipe(cost_rec, base_dir=tmp_path), run_dir=Path(unpriced_run_dir)) as run:
        unpriced_policy = journal(Path(unpriced_run_dir), run.run_id).get("recipe:cost-policy")
    assert unpriced_policy is not None
    assert unpriced_policy["cost_limit_ignored_reason"] == "Required model price or budget currency is unavailable"

    # 4. Low-level Recipe with declared placeholder model_name still resolves model_env (H2).
    monkeypatch.setenv("REPRO_COST_RESEARCH_MODEL", "gpt-4o")
    cost_rec["worker"]["model_name"] = "placeholder-unpriced"
    env_override_dir = tmp_path / "cost_run_env_override"
    with create_run(normalize_recipe(cost_rec, base_dir=tmp_path), run_dir=Path(env_override_dir)) as run:
        env_policy = journal(Path(env_override_dir), run.run_id).get("recipe:cost-policy")
    assert env_policy is not None
    assert env_policy["cost_limit_ignored_reason"] is None


def test_build_models_tags_named_worker_models_with_role_in_call_context(tmp_path):
    import json

    from corsi.kernel.dispatch.worker_model import build_models
    from corsi.substrate.metering.llm_meter import serialize_call_context

    configuration = {
        "model": {
            "provider": "openai-compatible",
            "model_name": "main-m",
            "client": {
                "module": "tests.support.recipe_components",
                "name": "OfflineModel",
                "config": {"log": str(tmp_path / "main.jsonl")},
            },
            "models": {
                "research": {
                    "provider": "openai-compatible",
                    "model_name": "res-m",
                    "client": {
                        "module": "tests.support.recipe_components",
                        "name": "OfflineModel",
                        "config": {"log": str(tmp_path / "research.jsonl")},
                    },
                }
            },
        },
        "context": {"run_id": "run-role", "purpose": "worker_usage", "stage": "optimize"},
        "meter": {"currency": "USD", "cost_basis": "estimate"},
        "facts": [],
    }
    primary, named = build_models(tmp_path / "exec", configuration)
    assert primary._context.worker_model_role is None
    assert "worker_model_role" not in serialize_call_context(primary._context)
    assert named["research"]._context.worker_model_role == "research"
    assert serialize_call_context(named["research"]._context)["worker_model_role"] == "research"
    _ = json.dumps(serialize_call_context(named["research"]._context))
