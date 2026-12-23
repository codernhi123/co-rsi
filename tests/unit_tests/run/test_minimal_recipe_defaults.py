# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for PR03 component defaults, benchmark profiles, and provenance."""

import pytest
import yaml

from corsi.adapters.benchmark.profiles import expand_benchmark_reference
from corsi.application.experiment import ExperimentError, load_experiment, prepare_experiment
from corsi.application.recipe.loader import load_config
from corsi.contracts.recipe import ResolvedRecipe

pytestmark = pytest.mark.unit


def _assert_no_plaintext_secrets(payload) -> None:
    if isinstance(payload, dict):
        for key, value in payload.items():
            assert str(key).lower() not in {
                "api_key",
                "base_url",
                "password",
                "authorization",
                "access_token",
                "secret",
            }, key
            _assert_no_plaintext_secrets(value)
    elif isinstance(payload, list):
        for item in payload:
            _assert_no_plaintext_secrets(item)


def test_resolved_recipe_provenance_round_trip_and_isolation():
    provenance = {"target.kind": "user", "loop.run_seed": "default:framework"}
    resolved = ResolvedRecipe({"target": {"kind": "workspace"}}, {}, provenance=provenance)

    provenance["target.kind"] = "mutated"
    assert resolved.provenance == {"target.kind": "user", "loop.run_seed": "default:framework"}

    exported = resolved.provenance
    exported["loop.run_seed"] = "mutated"
    assert resolved.provenance["loop.run_seed"] == "default:framework"


def test_benchmark_profile_smoke_expands_offline_and_preserves_user_overrides():
    ref, provenance, profile = expand_benchmark_reference({"use": "searchqa", "profile": "smoke"})
    assert profile == "smoke"
    assert ref["variant"] == "skillopt-hard-f1"
    assert "profile" not in ref
    assert ref["config"]["source"] == "local"
    assert ref["config"]["counts"] == {"train": 6, "val": 3, "test": 3}
    assert set(ref["config"]["splits"]) == {"train", "val", "test"}
    assert provenance["evaluation.benchmark.use"] == "user"
    assert provenance["evaluation.benchmark.profile"] == "user"
    assert provenance["evaluation.benchmark.variant"] == "default:benchmark"
    assert provenance["evaluation.benchmark.config.source"] == "profile:smoke"
    assert provenance["evaluation.benchmark.config.counts"] == "profile:smoke"

    custom, custom_prov, _ = expand_benchmark_reference(
        {
            "use": "searchqa",
            "variant": "text-em-f1",
            "profile": "standard",
            "config": {"counts": {"train": 10}},
        }
    )
    assert custom["variant"] == "text-em-f1"
    assert custom["config"]["counts"] == {"train": 10, "val": 16, "test": 32}
    assert custom_prov["evaluation.benchmark.variant"] == "user"
    assert custom_prov["evaluation.benchmark.config.counts"] == "user"
    assert custom_prov["evaluation.benchmark.config.seed"] == "profile:standard"


def test_unknown_benchmark_profile_is_rejected():
    with pytest.raises(ValueError, match="unknown profile 'missing'"):
        expand_benchmark_reference({"use": "searchqa", "profile": "missing"})


def test_minimal_agent_eval_config_fills_defaults_with_provenance_and_no_secrets(tmp_path):
    path = tmp_path / "minimal-eval.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "minimal-eval",
                "target": {"kind": "agent"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    loaded = load_config(path)
    assert loaded.kind == "agent"
    assert loaded.config["target"]["backend"] == "liteagent"
    assert loaded.config["target"]["system_prompt"]
    assert loaded.config["target"]["runtime"]["api_key_env"] == "OPENAI_API_KEY"
    assert loaded.config["orchestrator"]["use"] == "evaluation"
    assert loaded.config["loop"]["max_attempts"] == 0
    assert loaded.provenance["target.kind"] == "user"
    assert loaded.provenance["target.backend"] == "default:harness"
    assert loaded.provenance["target.system_prompt"] == "default:harness"
    assert loaded.provenance["target.runtime.api_key_env"] == "default:harness"
    assert loaded.provenance["evaluation.benchmark.config.source"] == "profile:smoke"
    assert loaded.provenance["loop.run_seed"] == "default:framework"
    _assert_no_plaintext_secrets(loaded.config)


def test_minimal_searchqa_smoke_prepares_offline_without_network(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9999/v1")
    monkeypatch.setenv("MODEL_NAME", "test-model")
    monkeypatch.setenv("WORKER_MODEL_NAME", "test-worker")

    config_path = tmp_path / "searchqa-smoke-eval.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-smoke-eval",
                "target": {"kind": "agent", "backend": "liteagent"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    resolved = load_experiment(config_path)
    assert resolved["config"]["evaluation"]["benchmark"]["variant"] == "skillopt-hard-f1"

    input_dir = tmp_path / "run" / "input"
    prepared = prepare_experiment(config_path, input_dir, offline=True)
    assert prepared.is_file()
    assert (input_dir / "dataset" / "manifest.json").is_file()
    assert (input_dir / "dataset" / "train.jsonl").is_file()
    assert (input_dir / "dataset" / "val.jsonl").is_file()
    assert (input_dir / "dataset" / "test.jsonl").is_file()


def test_minimal_agent_rejects_unknown_profile_via_load_experiment(tmp_path):
    path = tmp_path / "bad-profile.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "bad-profile",
                "target": {"kind": "agent", "backend": "liteagent"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "unknown"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ExperimentError, match="unknown profile 'unknown'"):
        load_experiment(path)
