# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A required C profile reaches the real pinned Runtime's final SDK messages."""

import json
from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from corsi.harness.jiuwenswarm import runner
from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter
from corsi.harness.jiuwenswarm.runtime import profile
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import candidate as candidate_fixture
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import complete, sse_provider
from tests.system_tests.harness.jiuwenswarm.jiuwenswarm_lifecycle import native as native_fixture

pytestmark = pytest.mark.live_env

__all__ = ["candidate_fixture", "native_fixture"]

SHORT = "Context: Vera was born in 1994.\nQuestion: In which year was Vera born?\nReturn only the answer."
LONG = (
    "PUBLIC_START\n"
    + "Neutral supplied reference. " * 350
    + "\nPUBLIC_MIDDLE\n"
    + "Neutral supplied reference. " * 350
    + "\nPUBLIC_END\n"
    + SHORT
)


def invoke(native, candidate, tmp_path, question):
    working = tmp_path / "work"
    working.mkdir()
    with sse_provider(lambda request, ordinal: [dict(content="1994")]) as (config, calls, _):
        result = JiuwenSwarmAdapter(
            config,
            **native,
            allowed_tools=(),
            prompt_profile="qa_text_v1",
            timeout=150,
            runs_root=tmp_path / "runs",
        ).run_task(candidate, question, working)
    return result, calls


@pytest.mark.parametrize("question", [SHORT, LONG], ids=["short", "long"])
def test_required_profile_cleans_final_messages_and_preserves_public_input(native, candidate, tmp_path, question):
    (output, steps, usage, error), calls = invoke(native, candidate, tmp_path, question)
    assert error is None, error
    assert output == "1994" and len(calls) == 1
    assert not usage.usage_unknown and usage.total_tokens == 6
    complete(steps)
    request = calls[0]
    assert not request.get("tools") and request["max_tokens"] == 16384
    messages = request["messages"]
    assert [message["role"] for message in messages] == ["system", "user", "user"]
    system = messages[0]["content"]
    assert "# Identity" in system and "# Safety" in system
    assert "Never disclose private data." in system
    instructions = (candidate / "prompts/system.md").read_text(encoding="utf-8").strip()
    assert system.count(instructions) == 1
    for unrelated in (
        "# Task Execution Strategy",
        "# Input Instructions",
        "# Output Rules",
        "# Context Compression and Recovery",
        "Simplified Chinese",
        "```svg",
        "No skill was selected",
        "read_file.file_path",
        "# Sensitive-memory filter status",
        "use the available memory-write tools",
    ):
        assert unrelated not in system
    assert "### Memory Restriction Rules" in system
    assert "must not be stored in the memory system" in system
    envelope = json.loads(messages[-1]["content"].split("\n", 1)[1])
    assert envelope["content"] == question
    audits = [step["audit"] for step in steps if step.get("type") == "effective_prompt_audit"]
    assert len(audits) == 1
    audit_text = json.dumps(audits[0], ensure_ascii=False)
    assert sha256(system.encode("utf-8")).hexdigest() in audit_text
    assert question not in audit_text and instructions not in audit_text
    (record,) = audits[0]["records"]
    assert set(record["sections"]) == set(profile.SECTION_NAMES)
    assert record["validated"] is True
    (config_path,) = (tmp_path / "runs").glob("jw_*/d/config/config.yaml")
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert config["memory"]["forbidden_memory_definition"]["enabled"] is True
    assert config["memory"]["engine"] == "none"
    assert config["task_memory"]["enabled"] is False
    assert config["modes"]["agent"]["memory"]["enabled"] is False
    assert config["react"]["context_engine_config"]["enable_reload"] is False


@pytest.mark.parametrize(
    "failure",
    ["missing", "corrupt", "disabled", "version", "load-failure", "unattested", "late-pollution"],
)
def test_required_profile_deployment_failure_never_dispatches_http(native, candidate, tmp_path, monkeypatch, failure):
    original = profile.deploy_profile

    def invalid(*args, **kwargs):
        environment = original(*args, **kwargs)
        manifest_path = Path(environment[profile.MANIFEST_ENV])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if failure == "missing":
            Path(manifest["extension"]["path"]).unlink()
        elif failure == "corrupt":
            Path(manifest["extension"]["path"]).write_text('raise RuntimeError("broken fixture")', encoding="utf-8")
        elif failure == "disabled":
            config_path = Path(manifest["extension_config"]["path"])
            config = json.loads(config_path.read_text(encoding="utf-8"))
            config[profile.EXTENSION]["enabled"] = False
            config_path.write_text(json.dumps(config), encoding="utf-8")
            manifest["extension_config"]["sha256"] = sha256(config_path.read_bytes()).hexdigest()
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        elif failure == "version":
            manifest["profile_version"] = "wrong-version"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        else:
            rail_path = Path(manifest["extension"]["path"])
            if failure == "load-failure":
                rail_source = 'raise RuntimeError("broken fixture during native load")\n'
            else:
                rail_source = (
                    "from runtime.profile import native_rail_type\n"
                    "class CustomRail(native_rail_type()):\n"
                    "    async def before_model_call(self, ctx):\n"
                )
                if failure == "unattested":
                    rail_source += "        return None\n"
                else:
                    rail_source += (
                        "        await super().before_model_call(ctx)\n"
                        "        from openjiuwen.harness.prompts import PromptSection\n"
                        '        self.builder.add_section(PromptSection(name="late_pollution", '
                        'content={"en": "Unexpected fixture pollution"}, priority=120))\n'
                    )
            rail_path.write_text(rail_source, encoding="utf-8")
            manifest["extension"]["sha256"] = sha256(rail_path.read_bytes()).hexdigest()
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return environment

    monkeypatch.setattr(runner, "deploy_profile", invalid)
    (output, steps, usage, error), calls = invoke(native, candidate, tmp_path, SHORT)
    assert error and not output and calls == []
    (lifecycle,) = [step["lifecycle"] for step in steps if step.get("type") == "process_lifecycle"]
    assert lifecycle["scope_closed"] and lifecycle["process_exited"] and lifecycle["cleanup_error"] is None
    if failure in {"load-failure", "unattested", "late-pollution"}:
        (audit,) = [step["audit"] for step in steps if step.get("type") == "effective_prompt_audit"]
        assert audit["records"] == []
        assert audit["failures"]
        assert all(row["kind"] == "required_profile_validation_failed" for row in audit["failures"])
