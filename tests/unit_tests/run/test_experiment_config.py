# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Strict, source-tracked YAML composition independent of model credentials."""

import pytest
import yaml

from corsi.application.experiment import ExperimentError, load_experiment
from tests.unit_tests.run.experiment_profiles import write_experiment_profile

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("section", "field", "value", "reason"),
    [
        ((), "name", "duplicate", "YAML mapping keys must be unique strings"),
        (("target",), "api_key", "fixture", "Use credential environment references"),
        (("loop", "budget"), "tokens", 4, r"budget\.tokens=4"),
        (("evaluation", "benchmark"), "variant", "unknown", "requires a variant from"),
        (("evaluation", "benchmark"), "scoring", "text_em_f1", "requires either use/variant or module/name"),
        (("target", "runtime"), "max_tokens", True, "max_tokens: Invalid integer or range"),
        ((), "typo_field", 4, r"experiment\.typo_field=4"),
        ((), "audit_initial_version", "false", "audit_initial_version must be a boolean"),
        (
            ("orchestrator", "operators", "gate"),
            "use",
            7,
            r"orchestrator\.operators\.gate\.use"
            r": Expected nonempty text",
        ),
        (
            ("orchestrator", "operators", "gate"),
            "use",
            "",
            r"orchestrator\.operators\.gate\.use"
            r": Expected nonempty text",
        ),
    ],
)
def test_invalid_yaml_is_rejected_before_data_or_models(tmp_path, section, field, value, reason):
    path = write_experiment_profile(tmp_path / "invalid.yaml", "searchqa")
    document = yaml.safe_load(path.read_text())
    if field == "use":
        gate = document["orchestrator"]["operators"]["gate"]
        gate.clear()
        gate["use"] = "simple_hillclimb_gate"
        path.write_text(yaml.safe_dump(document))
    assert load_experiment(path)["config"]["target"]["kind"] == "agent"
    if value == "duplicate":
        path.write_text(path.read_text() + "name: duplicate\n")
    else:
        owner = document
        for key in section:
            owner = owner[key]
        owner[field] = value
        path.write_text(yaml.safe_dump(document))
    with pytest.raises(ExperimentError, match=reason):
        load_experiment(path)


def test_source_hash_detects_semantically_equal_file_changes(tmp_path):
    path = write_experiment_profile(tmp_path / "config.yaml", "searchqa")
    before = load_experiment(path)
    path.write_text(path.read_text() + "# comment\n")
    after = load_experiment(path)
    assert before["sha256"] == after["sha256"]
    assert before["sources"] != after["sources"]


def test_standalone_configuration_requires_all_six_operator_bindings(tmp_path):
    path = write_experiment_profile(tmp_path / "missing-gate.yaml", "searchqa")
    config = yaml.safe_load(path.read_text())
    del config["orchestrator"]["operators"]["gate"]
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ExperimentError, match=r"orchestrator\.operators\.gate: Required"):
        load_experiment(path)


@pytest.mark.parametrize(
    "scheduling",
    [
        dict(parallelism=2),
        dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=3))),
    ],
)
def test_experiment_concurrency_reaches_compiled_recipe(tmp_path, scheduling):
    from corsi.application.experiment import plan_experiment
    from tests.unit_tests.run.experiment_configurations import configuration, write_single_config

    config = tmp_path / "scheduling.yaml"
    value = configuration(benchmark="aime", mode="baseline", dataset="sampled")
    value["loop"]["scheduling"] = scheduling
    write_single_config(config, value)
    plan = plan_experiment(config, tmp_path / "output")
    assert plan["recipe"]["loop"]["scheduling"] == scheduling


@pytest.mark.parametrize(
    "value",
    [
        dict(parallelism=0),
        dict(parallelism=True),
        dict(max_operator_calls=2, max_active_workers=3),
        dict(typo=2),
    ],
)
def test_experiment_rejects_invalid_concurrency(tmp_path, value):
    import yaml

    from tests.unit_tests.run.experiment_configurations import write_config

    config = write_config(tmp_path / "invalid.yaml", benchmark="aime", mode="baseline", dataset="sampled")
    document = yaml.safe_load(config.read_text())
    document["loop"]["scheduling"] = value
    config.write_text(yaml.safe_dump(document))
    with pytest.raises(ValueError):
        load_experiment(config)
