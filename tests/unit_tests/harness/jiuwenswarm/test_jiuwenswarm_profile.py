# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Required text-profile deployment is explicit, immutable and outside candidate data."""

import json
from hashlib import sha256
from pathlib import Path

import pytest

from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter
from corsi.harness.jiuwenswarm.runtime import profile


@pytest.fixture
def runtime_files(tmp_path, monkeypatch):
    directory = tmp_path / "trusted_runtime"
    directory.mkdir()
    for name in ("profile.py", "prompt_guard.py", "skill_tools.py"):
        (directory / name).write_text("# trusted fixture " + name, encoding="utf-8")
    monkeypatch.setattr(profile, "__file__", str(directory / "profile.py"))
    return directory


def test_native_profile_no_side_effect_and_explicit_profile_validation(tmp_path):
    missing = tmp_path / "not-created"
    assert (
        profile.deploy_profile(missing, profile=None, instructions="rules", public_input="question", agent_id="target")
        == {}
    )
    assert (
        profile.deploy_profile(
            missing,
            profile="native",
            instructions="rules",
            public_input="question",
            agent_id="target",
        )
        == {}
    )
    assert not missing.exists()
    with pytest.raises(ValueError, match="prompt_profile"):
        profile.validate_profile("qa_text_v2")


@pytest.mark.parametrize(
    ("selected", "names"),
    [
        ("qa_skill_v1", {"profile.py", "prompt_guard.py", "skill_tools.py"}),
    ],
)
def test_deployment_binds_trusted_runtime_and_exact_public_input(tmp_path, runtime_files, selected, names):
    data = tmp_path / "data"
    data.mkdir()
    question, instructions = "Neutral context 😀\nQuestion?", "General task instructions.\n"
    environment = profile.deploy_profile(
        data,
        profile=selected,
        instructions=instructions,
        public_input=question,
        agent_id="corsi_target",
    )
    manifest_path = Path(environment[profile.MANIFEST_ENV])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["profile"] == selected and manifest["profile_version"] == "2" and manifest["enabled"] is True
    assert manifest["agent_id"] == "corsi_target" and manifest["instructions"] == instructions
    assert manifest["input_sha256"] == sha256(question.encode("utf-8")).hexdigest()
    assert manifest["input_characters"] == len(question)
    assert question not in manifest_path.read_text(encoding="utf-8")
    assert manifest["allowed_sections"] == manifest["required_sections"] == list(profile.SECTION_NAMES)
    assert set(manifest["runtime_files"]) == names
    assert profile.prompt_profile_identity(selected) == {"profile": selected, "profile_version": "2"}
    for name, item in manifest["runtime_files"].items():
        assert item["path"] == str((runtime_files / name).resolve())
        assert item["sha256"] == sha256((runtime_files / name).read_bytes()).hexdigest()
    extension = Path(manifest["extension"]["path"])
    assert extension.read_text(encoding="utf-8") == profile.RAIL_SOURCE
    config = json.loads(Path(manifest["extension_config"]["path"]).read_text(encoding="utf-8"))
    assert set(config) == {"corsi_qa_text_v1"} and config["corsi_qa_text_v1"]["enabled"] is True
    assert Path(environment[profile.AUDIT_ENV]) == data / "config/corsi_effective_prompt_audit.json"
    with pytest.raises(FileExistsError):
        profile.deploy_profile(
            data,
            profile=selected,
            instructions=instructions,
            public_input=question,
            agent_id="corsi_target",
        )


def test_profile_tool_policy_and_identity_redaction():
    config = dict(
        api_key="private-fixture-key",
        base_url="http://private-fixture.invalid/v1",
        model_name="private-fixture-model",
    )
    with pytest.raises(ValueError, match="empty tool policy"):
        JiuwenSwarmAdapter(config, prompt_profile="qa_text_v1")
    assert JiuwenSwarmAdapter(config).profile_identity is None
    assert JiuwenSwarmAdapter(config, prompt_profile="native").profile_identity is None
    adapter = JiuwenSwarmAdapter(config, allowed_tools=(), prompt_profile="qa_text_v1")
    assert adapter.prompt_profile == "qa_text_v1"
    identity = adapter.profile_identity
    assert identity == {"profile": "qa_text_v1", "profile_version": "2"}
    assert all(secret not in json.dumps(identity) for secret in config.values())
    identity.clear()
    assert adapter.profile_identity == {"profile": "qa_text_v1", "profile_version": "2"}


def test_profile_refuses_symlink_data_root(tmp_path, runtime_files):
    actual = tmp_path / "actual"
    actual.mkdir()
    link = tmp_path / "data"
    try:
        link.symlink_to(actual, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    with pytest.raises(ValueError, match="real directory"):
        profile.deploy_profile(link, profile="qa_text_v1", instructions="rules", public_input="q", agent_id="target")


def test_text_profile_denies_selected_skill_before_native_launch(tmp_path, monkeypatch):
    from corsi.harness.jiuwenswarm import materialize_smoke, runner

    candidate = materialize_smoke(tmp_path / "candidate")
    (candidate / "agent.yaml").write_text(
        "mode: agent.work.normal\ntools: []\nskills: [strict_output]\n", encoding="utf-8"
    )
    work = tmp_path / "work"
    work.mkdir()

    async def verified_source(self, source, deadline):
        assert source == tmp_path

    def forbid_launch(*args, **kwargs):
        pytest.fail("An incompatible Skill selection reached native process launch")

    monkeypatch.setattr(JiuwenSwarmAdapter, "verify_runtime_sources", verified_source)
    monkeypatch.setattr(runner, "ProcessRun", forbid_launch)
    adapter = JiuwenSwarmAdapter(
        dict(api_key="fixture", base_url="http://127.0.0.1:1/v1", model_name="fixture", max_tokens=64),
        source_dir=tmp_path,
        allowed_tools=(),
        prompt_profile="qa_text_v1",
    )
    answer, steps, usage, error = adapter.run_task(candidate, "Return 42.", work)
    assert not answer and not steps and usage.llm_calls == 0
    assert "Selected Skills require read_file for progressive disclosure" in error
