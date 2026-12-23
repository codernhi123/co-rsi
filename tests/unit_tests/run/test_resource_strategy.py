# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resource policy, edits, Train projection and frozen resource integrity."""

import pytest
import yaml

from corsi.application.evolution import compile_policy
from corsi.application.experiment import _merge, load_experiment
from corsi.application.resource_transfer import install_resources
from corsi.contracts.models import FileState
from corsi.harness.liteagent import materialize_benchmark
from tests.support.paths import PROJECT

SKILL = dict(editable=["skill"], readonly=[])


def test_profiles_and_strategy_replacement_preserve_seed(tmp_path):
    configs = [
        load_experiment(PROJECT / f"tests/fixtures/evolution/{kind}.yaml")["config"] for kind in ("skill", "joint")
    ]
    for config in configs:
        scope, operators = compile_policy(config, ["runtime/**", "tools/**", "agent.yaml", "components.yaml"])
        assert operators["optimize"]["name"] == "BoundedPatchOptimize"
        assert "skills/**" in scope["editable"]
        assert config["worker"]["max_turns"] == 1
        assert config["loop"]["max_attempts"] == 1
    assert "reflection_minibatch_size" not in configs[1]["orchestrator"]["config"]
    left = materialize_benchmark(tmp_path / "left", profile="benchmark-initial")
    right = materialize_benchmark(tmp_path / "right", profile="benchmark-evolution")

    def tree(root):
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    assert tree(left) == tree(right)
    frozen = tmp_path / "frozen.yaml"
    frozen.write_text(yaml.safe_dump(configs[0]))
    assert load_experiment(frozen)["config"] == configs[0]


@pytest.mark.parametrize(
    "override",
    [
        {"scope": dict(SKILL, editable=["unknown"])},
        {"target": {"runtime": {"model_only_network": False}}},
    ],
)
def test_unsupported_or_conflicting_policy_rejected_before_execution(tmp_path, override):
    base = yaml.safe_load((PROJECT / "tests/fixtures/evolution/skill.yaml").read_text())
    path = tmp_path / "bad.yaml"
    path.write_text(yaml.safe_dump(_merge(base, override)))
    with pytest.raises(ValueError):
        load_experiment(path)


def test_transfer_replaces_skill_tree_and_checks_fixed_harness(tmp_path):
    source = {
        "prompts/system.md": FileState(b"fixed"),
        "runtime/a.py": FileState(b"code"),
        "skills/removed.md": FileState(b"old"),
    }
    for path, state in source.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(state.content)
        target.chmod(0o644)
    selected = {"skills/main.md": FileState(b"learned"), "skills/new/SKILL.md": FileState(b"new")}
    install_resources(tmp_path, selected, source, ["skill"])
    assert not (tmp_path / "skills/removed.md").exists()
    assert (tmp_path / "skills/main.md").read_bytes() == b"learned"
    (tmp_path / "runtime/a.py").write_bytes(b"different")
    with pytest.raises(ValueError, match="fixed harness"):
        install_resources(tmp_path, selected, source, ["skill"])


def test_archived_source_export_rebases_only_the_destination_tree(tmp_path):
    from corsi.application.resource_transfer import rebase_source_export
    from corsi.harness.components import freeze_declaration

    frozen = {
        "components.yaml": FileState(b"code: [project/**]\nprompt: [AGENTS.md]\n"),
        "AGENTS.md": FileState(b"outside"),
        "project/AGENTS.md": FileState(b"inside"),
        "project/obsolete.md": FileState(b"remove"),
    }
    selected = {"project/AGENTS.md": FileState(b"edited", executable=True)}
    original_removed = ["project/obsolete.md"]
    files, root, removed = rebase_source_export(selected, frozen, original_removed, "codex-source")
    assert list(selected) == ["project/AGENTS.md"]
    assert original_removed == ["project/obsolete.md"]
    assert removed == ["codex/obsolete.md"]
    freeze_declaration(tmp_path, {"code": ["codex/**"], "prompt": ["AGENTS.md"]})
    for name, state in root.items():
        if name != "components.yaml":
            path = tmp_path / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(state.content)
    install_resources(tmp_path, files, root, ["code"])
    assert (tmp_path / "AGENTS.md").read_bytes() == b"outside"
    assert (tmp_path / "codex/AGENTS.md").read_bytes() == b"edited"
    assert (tmp_path / "codex/AGENTS.md").stat().st_mode & 0o111
    assert not (tmp_path / "codex/obsolete.md").exists()
    chosen = dict(frozen, **selected)
    del chosen["project/obsolete.md"]
    complete, _, _ = rebase_source_export(chosen, frozen, original_removed, "codex-source")
    assert set(complete) == {"components.yaml", "AGENTS.md", "codex/AGENTS.md"}
    assert complete["components.yaml"].content == (tmp_path / "components.yaml").read_bytes()
