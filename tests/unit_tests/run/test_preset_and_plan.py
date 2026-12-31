# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for PR04 orchestrator.preset, scope_limit pre-run validation, and corsi plan."""

import json

import pytest
import yaml

from corsi.application.experiment import load_experiment, prepare_experiment
from corsi.application.plan import build_plan
from corsi.cli import main as cli_main

pytestmark = pytest.mark.unit


def _minimal_gepa_doc() -> dict:
    return {
        "name": "searchqa-gepa",
        "target": {"kind": "agent", "backend": "liteagent"},
        "orchestrator": {"preset": "gepa"},
        "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
    }


def test_minimal_15_line_searchqa_gepa_plan_outputs_all_8_items_via_cli(tmp_path, capsys):
    cfg = tmp_path / "recipe.yaml"
    cfg.write_text(yaml.safe_dump(_minimal_gepa_doc(), sort_keys=False), encoding="utf-8")

    code_json = cli_main(["plan", "--config", str(cfg), "--format", "json"])
    assert code_json == 0
    payload = json.loads(capsys.readouterr().out)

    expected_keys = {
        "algorithm",
        "orchestrator",
        "target",
        "scope",
        "evaluation",
        "environment",
        "model_and_budget",
        "provenance",
    }
    assert expected_keys <= set(payload)
    assert payload["status"] == "planned"
    assert payload["model_calls"] == 0
    assert payload["algorithm"] == {"preset": "gepa", "strategy": "gepa", "maturity": "GA"}
    assert payload["orchestrator"]["use"] == "population"
    assert payload["scope"]["editable"] == ["prompts/system.md"]
    assert payload["evaluation"]["benchmark"] == "searchqa"
    assert payload["evaluation"]["variant"] == "skillopt-hard-f1"
    assert payload["evaluation"]["profile"] == "smoke"
    assert payload["evaluation"]["counts"] == {"train": 6, "val": 3, "test": 3}
    assert payload["environment"]["harness"] == "liteagent"
    assert payload["environment"]["broker_required"] is False
    assert payload["provenance"]["target.backend"] == "user"
    assert payload["provenance"]["orchestrator.preset"] == "user"
    assert payload["provenance"]["orchestrator.use"] == "preset:gepa"
    assert payload["provenance"]["evaluation.benchmark.config.source"] == "profile:smoke"
    assert payload["provenance"]["target.system_prompt"] == "default:harness"

    code_text = cli_main(["plan", "--config", str(cfg), "--format", "text"])
    assert code_text == 0
    text_out = capsys.readouterr().out
    for marker in (
        "1. Algorithm:",
        "2. Orchestrator:",
        "3. Target:",
        "4. Scope:",
        "5. Evaluation:",
        "6. Environment:",
        "7. Model & Budget:",
        "8. Field Provenance:",
        "Model calls: 0",
    ):
        assert marker in text_out


@pytest.mark.parametrize(
    ("preset", "expected_use", "expected_editable"),
    [
        ("gepa", "population", ["prompts/system.md"]),
        ("ace", "ace", ["prompts/system.md"]),
        (
            "ahe",
            "ahe",
            ["prompts/**", "skills/**"],
        ),
        ("opro", "opro", ["prompts/system.md"]),
        ("rrsi", "rrsi", ["prompts/**"]),
        ("skillopt", "skillopt", ["skills/**"]),
    ],
)
def test_all_six_ga_presets_expand_with_matching_orchestrator_and_scope(
    tmp_path,
    preset,
    expected_use,
    expected_editable,
):
    cfg = tmp_path / f"{preset}.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "name": f"searchqa-{preset}",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": preset},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    loaded = load_experiment(cfg)
    plan = build_plan(cfg)
    assert loaded["config"]["orchestrator"]["use"] == expected_use
    assert "preset" not in loaded["config"]["orchestrator"]
    assert plan["algorithm"] == {"preset": preset, "strategy": preset, "maturity": "GA"}
    assert plan["scope"]["editable"] == expected_editable
    if preset == "ahe":
        assert loaded["config"]["orchestrator"]["operators"]["optimize"]["use"] == "ahe_liteagent_mutator"
        assert loaded["config"]["worker"]["backend"] == "liteagent"


@pytest.mark.parametrize(
    ("doc", "expected_error"),
    [
        (
            {
                "name": "bad-skillopt-text",
                "target": {"kind": "agent", "backend": "liteagent", "resources": "text"},
                "orchestrator": {"preset": "skillopt"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            "requires editable",
        ),
        (
            {
                "name": "bad-skillopt-prompt-only-components",
                "target": {
                    "kind": "agent",
                    "backend": "liteagent",
                    "components": {"prompt": ["prompts/system.md"]},
                },
                "orchestrator": {"preset": "skillopt"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            "requires editable",
        ),
        (
            {
                "name": "bad-skillopt-scope",
                "target": {"kind": "agent", "backend": "liteagent"},
                "scope": {"editable": ["prompt"]},
                "orchestrator": {"preset": "skillopt"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            "incompatible category",
        ),
        (
            {
                "name": "bad-gepa-code-scope",
                "target": {"kind": "agent", "backend": "liteagent"},
                "scope": {"editable": ["code"]},
                "orchestrator": {"preset": "gepa"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            "incompatible category",
        ),
        (
            {
                "name": "bad-conflicting-use",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": "gepa", "use": "ace"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            "conflicts with preset",
        ),
        (
            {
                "name": "bad-unknown-preset",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": "nonexistent"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            "unknown preset",
        ),
        (
            {
                "name": "bad-unknown-profile",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": "gepa"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "nonexistent"}},
            },
            "unknown profile",
        ),
    ],
)
def test_invalid_preset_and_scope_combinations_fail_fast_in_corsi_plan(tmp_path, capsys, doc, expected_error):
    cfg = tmp_path / "invalid.yaml"
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    code = cli_main(["plan", "--config", str(cfg), "--format", "json"])
    assert code == 2
    captured = capsys.readouterr()
    assert expected_error in captured.err


def test_workspace_recipe_supports_orchestrator_preset_and_read_only_plan(tmp_path, recipe_config):
    doc = dict(recipe_config)
    doc.pop("schema_version", None)
    doc["target"] = {**doc["target"], "kind": "workspace"}
    doc["scope"] = {"editable": ["prompt.md"], "readonly": [], "no_access": []}
    doc["orchestrator"] = {
        "preset": "gepa",
        "operators": {"rollout": {"use": "full_or_random_sampler"}},
    }
    doc["loop"] = {"max_attempts": 2, "run_seed": 42}
    cfg = tmp_path / "workspace-gepa.yaml"
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    plan = build_plan(cfg)
    assert plan["kind"] == "workspace"
    assert plan["model_calls"] == 0
    assert plan["orchestrator"]["use"] == "population"
    assert plan["provenance"]["orchestrator.preset"] == "user"
    assert plan["provenance"]["orchestrator.use"] == "preset:gepa"
    assert plan["provenance"]["orchestrator.operators.rollout"] == "user"
    assert not (tmp_path / "runs").exists()


def test_minimal_gepa_searchqa_smoke_prepares_offline_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("MODEL_NAME", "test-model")
    monkeypatch.setenv("WORKER_MODEL_NAME", "test-worker")

    cfg = tmp_path / "minimal-gepa.yaml"
    cfg.write_text(yaml.safe_dump(_minimal_gepa_doc(), sort_keys=False), encoding="utf-8")

    input_dir = tmp_path / "prepared" / "input"
    recipe_file = prepare_experiment(cfg, input_dir, offline=True)
    assert recipe_file.is_file()
    prepared_doc = yaml.safe_load(recipe_file.read_text(encoding="utf-8"))
    assert prepared_doc["orchestrator"]["use"] == "population"
    assert prepared_doc["scope"]["editable"] == ["prompts/system.md"]
    assert (input_dir / "dataset" / "manifest.json").is_file()


def test_plan_exposes_worker_models_when_declared_and_omits_when_absent(tmp_path):
    from corsi.application.experiment import ExperimentError
    from corsi.application.plan import format_plan_text

    # Without worker.models -> key omitted.
    plain_cfg = tmp_path / "plain.yaml"
    plain_cfg.write_text(yaml.safe_dump(_minimal_gepa_doc(), sort_keys=False), encoding="utf-8")
    plain_plan = build_plan(plain_cfg)
    assert "worker_models" not in plain_plan["model_and_budget"]

    # Non-metered Worker (e.g. GEPA AgentClient) rejects worker.models upfront instead of ignoring it.
    bad_gepa = _minimal_gepa_doc()
    bad_gepa["worker"] = {
        "model_env": "PRIMARY_MODEL",
        "models": {"research": {"model_env": "RESEARCH_MODEL"}},
    }
    bad_cfg = tmp_path / "bad_gepa_models.yaml"
    bad_cfg.write_text(yaml.safe_dump(bad_gepa, sort_keys=False), encoding="utf-8")
    with pytest.raises(ExperimentError, match="worker.models requires a metered model Worker"):
        load_experiment(bad_cfg)

    # With worker.models on a metered model Worker (Wallace) -> surfaced in JSON and text summary.
    doc = {
        "name": "searchqa-wallace-models",
        "target": {"kind": "agent", "backend": "liteagent", "resources": "benchmark-evolution"},
        "scope": {"editable": ["prompt"]},
        "orchestrator": {
            "use": "wallace",
            "config": {"window_size": 1, "proposal_concurrency": 1},
            "operators": {
                "select": {"use": "wallace_wrs_selector"},
                "diagnose": {"use": "wallace_digester"},
                "optimize": {"use": "wallace_agent_proposer"},
                "filter": {"use": "wallace_package_guard"},
            },
        },
        "evaluation": {"repetitions": 1, "benchmark": {"use": "searchqa", "profile": "smoke"}},
        "loop": {"max_attempts": 2},
        "worker": {
            "model_env": "PRIMARY_MODEL",
            "models": {
                "research": {"model_env": "RESEARCH_MODEL"},
                "digester": {"model_env": "DIGESTER_MODEL"},
            },
        },
    }
    models_cfg = tmp_path / "with_models.yaml"
    models_cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    models_plan = build_plan(models_cfg)
    assert models_plan["model_and_budget"]["worker_models"] == {
        "digester": {"model_env": "DIGESTER_MODEL"},
        "research": {"model_env": "RESEARCH_MODEL"},
    }
    rendered = format_plan_text(models_plan)
    assert "worker_models=[digester=DIGESTER_MODEL, research=RESEARCH_MODEL]" in rendered
