# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Experiment-level target.seed validation, overlay, scoping and freeze round-trip."""

import pytest
import yaml

from corsi.adapters.benchmark.pinned_data import digest
from corsi.application.experiment import ExperimentError, load_experiment
from corsi.application.harness import apply_seed_overlay, collect_seed_overlay, resource_declaration
from corsi.harness.liteagent import materialize_benchmark
from corsi.harness.liteagent.runner import validate_directory
from corsi.harness.registry import harness
from tests.support.paths import PROJECT


def _skill_md(name: str, body: str = "Follow the procedure.\n") -> str:
    return f"---\nname: {name}\ndescription: Reusable {name} skill.\n---\n\n{body}"


def test_seed_overlay_validates_and_syncs_liteagent_skills(tmp_path):
    seed = tmp_path / "seed"
    (seed / "skills/helper").mkdir(parents=True)
    (seed / "skills/helper/SKILL.md").write_text(_skill_md("helper"), encoding="utf-8")
    (seed / "prompts").mkdir()
    (seed / "prompts/system.md").write_text("Custom system prompt\n", encoding="utf-8")

    selected = harness("liteagent")
    files = collect_seed_overlay(seed, selected, profile="resources")
    assert sorted(files) == ["prompts/system.md", "skills/helper/SKILL.md"]

    source = materialize_benchmark(tmp_path / "source", profile="resources")
    applied = apply_seed_overlay(source, seed, selected, backend="liteagent", profile="resources")
    assert applied == ["prompts/system.md", "skills/helper/SKILL.md"]
    assert yaml.safe_load((source / "agent.yaml").read_bytes())["skills"] == ["helper"]
    validate_directory(source)


@pytest.mark.parametrize(
    "rel,content",
    [
        ("agent.yaml", "tools: []\n"),
        ("components.yaml", "skill: []\n"),
        ("tools/evil.py", "TOOLS = []\n"),
        ("runtime/agent.py", "pass\n"),
        ("skills/helper/SKILL.md", "missing frontmatter\n"),
        ("skills/helper/SKILL.md", _skill_md("wrong_name")),
    ],
)
def test_seed_overlay_rejects_protected_or_invalid_files(tmp_path, rel, content):
    seed = tmp_path / "seed"
    target = seed / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        collect_seed_overlay(seed, harness("liteagent"), profile="resources")


def test_seed_overlay_rejects_symlink_and_empty_dir(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ValueError, match="no resource files"):
        collect_seed_overlay(empty, harness("liteagent"), profile="resources")

    seed = tmp_path / "seed"
    (seed / "prompts").mkdir(parents=True)
    outside = tmp_path / "outside.md"
    outside.write_text("escape\n", encoding="utf-8")
    (seed / "prompts/system.md").symlink_to(outside)
    with pytest.raises(ValueError, match="links"):
        collect_seed_overlay(seed, harness("liteagent"), profile="resources")


def test_liteagent_resources_profile_restricts_to_prompt_and_skill():
    selected = harness("liteagent")
    assert resource_declaration(selected, profile="resources") == {
        "prompt": ["prompts/**"],
        "skill": ["skills/**"],
    }
    narrowed = {"skill": ["skills/spreadsheetbench/SKILL.md"]}
    assert resource_declaration(selected, narrowed, profile="resources") == narrowed


@pytest.mark.parametrize(
    "forbidden",
    [{"code": ["runtime/**"]}, {"tool": ["tools/**"]}, {"config": ["agent.yaml"]}],
)
def test_liteagent_resources_profile_rejects_forbidden_components(forbidden):
    selected = harness("liteagent")
    with pytest.raises(ValueError, match="prompt and skill"):
        resource_declaration(selected, forbidden, profile="resources")


def test_spreadsheetbench_experiment_seed_roundtrip_and_rejects_protected_seed(tmp_path):
    example = PROJECT / "examples/spreadsheetbench/tsi.yaml"
    resolved = load_experiment(example)
    assert [s["path"] for s in resolved["sources"]] == [str(example)]
    frozen_path = tmp_path / "frozen.yaml"
    frozen_path.write_text(yaml.safe_dump(resolved["config"]), encoding="utf-8")
    assert load_experiment(frozen_path)["sha256"] == resolved["sha256"]

    bad_seed = tmp_path / "bad_seed"
    (bad_seed / "tools").mkdir(parents=True)
    (bad_seed / "tools/hack.py").write_text("TOOLS = []\n", encoding="utf-8")
    config = yaml.safe_load(example.read_text(encoding="utf-8"))
    config["target"]["seed"] = str(bad_seed)
    with pytest.raises(ExperimentError, match="protected"):
        load_experiment(example, content=yaml.safe_dump(config).encode("utf-8"))


def test_seed_overlay_enforces_profile_and_backend_support(tmp_path):
    seed = tmp_path / "seed"
    (seed / "skills/evil").mkdir(parents=True)
    (seed / "skills/evil/SKILL.md").write_text(_skill_md("evil"), encoding="utf-8")

    with pytest.raises(ValueError, match="prompt or skill"):
        collect_seed_overlay(seed, harness("liteagent"), profile="text")
    with pytest.raises(ValueError, match="does not support target.seed"):
        collect_seed_overlay(seed, harness("codex"), profile="text")


def test_seed_overlay_detects_post_plan_tampering(tmp_path):
    seed = tmp_path / "seed"
    (seed / "skills/helper").mkdir(parents=True)
    skill = seed / "skills/helper/SKILL.md"
    skill.write_text(_skill_md("helper", "Version 1\n"), encoding="utf-8")
    selected = harness("liteagent")

    planned = collect_seed_overlay(seed, selected, profile="resources")
    checksums = {rel: digest(content) for rel, content in sorted(planned.items())}

    skill.write_text(_skill_md("helper", "Version 2\n"), encoding="utf-8")
    source = materialize_benchmark(tmp_path / "source", profile="resources")
    with pytest.raises(ValueError, match="changed after planning"):
        apply_seed_overlay(
            source,
            seed,
            selected,
            backend="liteagent",
            profile="resources",
            expected_checksums=checksums,
        )


def test_load_experiment_rejects_interactive_env_in_container(tmp_path):
    example = PROJECT / "examples/alfworld/tsi.yaml"
    config = yaml.safe_load(example.read_text(encoding="utf-8"))
    config["target"]["seed"] = str((PROJECT / "examples/alfworld/seed").resolve())
    config["target"]["runtime"]["container_image"] = "python:3.13"
    exp = tmp_path / "exp.yaml"
    exp.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ExperimentError, match="host execution"):
        load_experiment(exp)
