# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""YAML scopes and actual native resource selection, independent of Skill names."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from corsi.algorithm.ahe.operators.filter.ahe_manifest_filter import AHEManifestFilter
from corsi.contracts.models import OperatorContext, ScopeSpec
from corsi.harness.jiuwenswarm.runtime.skill_tools import checked_skill, skill_identity
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard


@pytest.fixture
def skill_data(tmp_path):
    data = tmp_path / "data"
    skill = data / "agent/workspace/skills/format_rules/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: format_rules\ndescription: Format.\n---\nPUBLIC_SKILL\n")
    return data, skill


def test_selected_multiple_skill_resources_are_frozen_and_readable(skill_data):
    data, skill = skill_data
    second = skill.parents[1] / "reasoning_notes/reference.txt"
    second.parent.mkdir()
    second.write_text("PUBLIC_REASONING")
    manifest = dict(data_dir=str(data), skill_files=skill_identity(data))
    assert checked_skill(manifest, dict(file_path=str(skill)))["relative"].startswith("skills/")
    assert checked_skill(manifest, dict(file_path=str(second)))["relative"].startswith("skills/")
    second.write_text("CHANGED")
    with pytest.raises(ValueError, match="identity"):
        checked_skill(manifest, dict(file_path=str(skill)))


@pytest.mark.parametrize(
    "bad_path",
    [
        "../private",
        "skills/format_rules/SKILL.md",
        "{data}/private",
        "{skill_parent}/../format_rules/SKILL.md",
    ],
)
def test_checked_skill_rejects_invalid_paths(skill_data, bad_path):
    data, skill = skill_data
    second = skill.parents[1] / "reasoning_notes/reference.txt"
    second.parent.mkdir()
    second.write_text("PUBLIC_REASONING")
    manifest = dict(data_dir=str(data), skill_files=skill_identity(data))
    resolved = bad_path.format(data=data, skill_parent=skill.parent)
    with pytest.raises((ValueError, OSError)):
        checked_skill(manifest, dict(file_path=resolved))


def test_skill_symlink_is_rejected(skill_data):
    data, skill = skill_data
    manifest = dict(data_dir=str(data), skill_files=skill_identity(data))
    alias = skill.parent / "alias"
    alias.symlink_to(skill)
    with pytest.raises(ValueError, match="symbolic"):
        checked_skill(manifest, dict(file_path=str(alias)))


def test_native_library_metadata_is_not_a_readable_skill(skill_data):
    data, skill = skill_data
    manifest = dict(data_dir=str(data), skill_files=skill_identity(data))
    state = skill.parents[1] / "skills_state.json"
    state.write_text("{}")
    assert checked_skill(manifest) == manifest["skill_files"]
    with pytest.raises(ValueError, match="Only selected"):
        checked_skill(manifest, dict(file_path=str(state)))


@pytest.mark.parametrize("newline", [b"\r\n"])
def test_named_skill_accepts_native_frontmatter_newlines(skill_data, newline):
    _, skill = skill_data
    files = {
        "prompts/system.md": b"Prompt",
        "skills/format_rules/SKILL.md": skill.read_bytes().replace(b"\n", newline),
    }
    source = SimpleNamespace(files=files)
    ctx = OperatorContext(
        call_id="filter",
        state=SimpleNamespace(scope_spec=ScopeSpec(("skills/**",))),
    )
    assert (
        ResourceGuard(backend="jiuwenswarm")
        .check(source, source, [], None, ctx, candidate_values=files, reference_values=[])
        .accepted
    )


@pytest.mark.parametrize("failure", ["ahe_manifest"])
def test_invalid_native_resources_do_not_reach_task(skill_data, failure):
    _, skill = skill_data
    selected = "skills/format_rules/SKILL.md"
    files = {"prompts/system.md": b"Prompt", selected: skill.read_bytes()}
    parent = SimpleNamespace(files=deepcopy(files))
    change = SimpleNamespace(path=selected, kind="modified")
    if failure == "name":
        files[selected] = files[selected].replace(b"format_rules", b"other")
    if failure == "empty":
        files[selected] = b"---\nname: format_rules\ndescription: Format\n---\n"
    if failure == "unsafe_config":
        files["agent.yaml"] = b"mode: agent.work.normal\ntools: []\nskills: []\nmodels: {}\n"
    ctx = OperatorContext(
        call_id="filter",
        state=SimpleNamespace(scope_spec=ScopeSpec(("skills/**", "agent.yaml"))),
    )
    guard = AHEManifestFilter if failure == "ahe_manifest" else ResourceGuard
    kwargs = dict(candidate_values=files, reference_values=[])
    if failure == "ahe_manifest":
        kwargs["declared_paths"] = []
    verdict = guard(backend="jiuwenswarm").check(parent, SimpleNamespace(files=files), [change], None, ctx, **kwargs)
    expected = {
        "name": "Invalid native Skill metadata or body",
        "empty": "Invalid native Skill metadata or body",
        "unsafe_config": "agent.yaml permits native resource selections only",
        "ahe_manifest": "AHE manifest paths differ from actual diff",
    }
    assert not verdict.accepted and expected[failure] in verdict.reason
