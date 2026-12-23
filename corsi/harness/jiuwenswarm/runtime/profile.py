# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted text-only prompt profile loaded through Jiuwen's native UserRail API.

The deployment path is stdlib-only. Native Core imports stay inside the Rail
factory so the controller never imports the optional backend's Core package.
"""

import json
import os
from hashlib import sha256
from pathlib import Path

PROFILE = "qa_text_v1"
SKILL_PROFILE = "qa_skill_v1"
PROFILE_VERSION = "2"
MANIFEST_ENV = "CORSI_JIUWEN_PROMPT_PROFILE_MANIFEST"
AUDIT_ENV = "CORSI_JIUWEN_PROMPT_PROFILE_AUDIT"
EXTENSION = "corsi_qa_text_v1"
SECTION_NAMES = ("identity", "safety", "output", "memory_forbidden")
RAIL_SOURCE = "from runtime.profile import native_rail_type\nCustomRail = native_rail_type()\n"
OUTPUT_POLICY = (
    "# Text Task Response\n"
    "\n"
    "- Answer directly using the supplied task and conversation. Follow the task's "
    "requested answer format and level of detail.\n"
    "- Use the language explicitly requested by the task; otherwise use the language of "
    "the task. Do not add unrelated delivery, workspace, or runtime information.\n"
    "- No tools, file operations, network access, delegates, or persistent memory are "
    "available for this Agent. Do not claim to use them.\n"
)


def validate_profile(value):
    if value == "native":
        return None
    if value is not None and value not in (PROFILE, SKILL_PROFILE):
        raise ValueError("Unsupported Jiuwen prompt_profile")
    return value


def _digest(path):
    return sha256(path.read_bytes()).hexdigest()


def profile_file_names(profile):
    if profile == SKILL_PROFILE:
        return ("profile.py", "prompt_guard.py", "skill_tools.py")
    return ("profile.py", "prompt_guard.py")


def _runtime_files(profile):
    files = {}
    for name in profile_file_names(profile):
        path = Path(__file__).with_name(name).resolve(strict=True)
        files[name] = dict(path=str(path), sha256=_digest(path))
    return files


def prompt_profile_identity(profile):
    """Describe trusted profile code without importing the optional backend."""
    if validate_profile(profile) is None:
        return None
    return dict(profile=profile, profile_version=PROFILE_VERSION)


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def deploy_profile(data_dir, *, profile, instructions, public_input, agent_id, tools=None):
    """Materialize a required immutable profile outside the candidate tree."""
    profile = validate_profile(profile)
    if profile is None:
        return {}
    if not all(isinstance(value, str) and value.strip() for value in (instructions, public_input, agent_id)):
        raise ValueError("Prompt profile requires instructions, public input and agent identity")
    supplied = Path(data_dir)
    if supplied.is_symlink():
        raise ValueError("Prompt profile data directory must be a real directory")
    data = supplied.resolve(strict=True)
    if not data.is_dir():
        raise ValueError("Prompt profile data directory must be a real directory")
    (data / "config").mkdir(exist_ok=True)
    directory = data / "agent/workspace/extensions" / EXTENSION
    directory.mkdir(parents=True)
    rail = directory / "rail.py"
    rail.write_text(RAIL_SOURCE, encoding="utf-8")
    config = directory.parent / "extensions_config.json"
    _write_json(
        config,
        {
            EXTENSION: dict(
                name=EXTENSION,
                class_name="CustomRail",
                enabled=True,
                description="Required trusted CO-RSI text-only prompt profile",
                priority=50,
            )
        },
    )
    runtime_files = _runtime_files(profile)
    skill_files = {}
    if profile == SKILL_PROFILE:
        from .skill_tools import skill_identity

        skill_files = skill_identity(data)
    sections = (*SECTION_NAMES, "skills") if skill_files else SECTION_NAMES
    manifest = dict(
        schema_version=1,
        profile=profile,
        profile_version=PROFILE_VERSION,
        enabled=True,
        agent_id=agent_id,
        instructions=instructions,
        instructions_sha256=sha256(instructions.encode("utf-8")).hexdigest(),
        input_sha256=sha256(public_input.encode("utf-8")).hexdigest(),
        input_characters=len(public_input),
        allowed_sections=list(sections),
        required_sections=list(sections),
        data_dir=str(data),
        runtime_files=runtime_files,
        extension=dict(path=str(rail), sha256=_digest(rail)),
        extension_config=dict(path=str(config), sha256=_digest(config)),
    )
    if profile == SKILL_PROFILE:
        manifest["skill_files"] = skill_files
        manifest["tools"] = list(tools if tools is not None else (["read_file"] if skill_files else []))
    manifest_path = data / "config/corsi_prompt_profile.json"
    _write_json(manifest_path, manifest)
    return {MANIFEST_ENV: str(manifest_path), AUDIT_ENV: str(data / "config/corsi_effective_prompt_audit.json")}


def native_rail_type():
    """Return the native extension class, after the pinned backend is imported."""
    from jiuwenswarm.agents.harness.common.prompt.prompt_builder import build_agent_identity_prompt
    from openjiuwen.core.single_agent.rail.base import AgentCallbackEvent
    from openjiuwen.harness.prompts import PromptSection
    from openjiuwen.harness.rails.base import DeepAgentRail

    from .prompt_guard import attest

    class CustomRail(DeepAgentRail):
        priority = 50

        def __init__(self):
            super().__init__()
            self.builder = None
            self.manifest = None
            self.agent_id = None

        def callback_priority(self, event):
            if event == AgentCallbackEvent.BEFORE_TOOL_CALL:
                return 10000
            return -1000 if event == AgentCallbackEvent.BEFORE_MODEL_CALL else self.priority

        async def before_tool_call(self, ctx):
            if self.manifest and self.manifest["profile"] == SKILL_PROFILE:
                from .prompt_guard import before_skill_tool

                before_skill_tool(ctx)

        def init(self, agent):
            self.builder = getattr(agent, "system_prompt_builder", None)
            if self.builder is None:
                raise RuntimeError("Required prompt profile has no native system prompt builder")
            path = os.environ.get(MANIFEST_ENV)
            if not path:
                raise RuntimeError("Required prompt profile manifest is unavailable")
            self.manifest = json.loads(Path(path).read_text(encoding="utf-8"))
            if (
                self.manifest.get("profile") not in (PROFILE, SKILL_PROFILE)
                or self.manifest.get("profile_version") != PROFILE_VERSION
                or self.manifest.get("enabled") is not True
            ):
                raise RuntimeError("Required prompt profile manifest is invalid")
            self.agent_id = getattr(getattr(agent, "card", None), "name", None)
            if self.agent_id != self.manifest.get("agent_id"):
                raise RuntimeError("Required prompt profile Agent identity differs")

        async def before_model_call(self, ctx):
            del ctx
            if self.builder is None or self.manifest is None or self.builder.language != "en":
                raise RuntimeError("Required English text prompt profile is not initialized")
            original = self.builder.get_all_sections()
            for name in ("safety", "memory_forbidden"):
                section = original.get(name)
                if section is None or not section.render("en").strip():
                    raise RuntimeError("Required native privacy/safety section is missing: " + name)
            # The trusted native builder has no user instructions in this value.
            # Only split that fixed output, never parse candidate-supplied text.
            native = build_agent_identity_prompt(language="en")
            identity, marker, _ = native.partition("\n\n# Task Execution Strategy\n")
            if not marker or not identity.startswith("# Identity\n\n"):
                raise RuntimeError("Unexpected pinned Jiuwen identity template")
            identity = identity.rstrip() + "\n\n# Agent Instructions\n" + self.manifest["instructions"].strip()
            skill = bool(self.manifest.get("skill_files"))
            kept = ("safety", "memory_forbidden", "skills") if skill else ("safety", "memory_forbidden")
            if skill and ("skills" not in original or not original["skills"].render("en").strip()):
                raise RuntimeError("Required native Skill section is missing")
            for name in tuple(original):
                if name not in kept:
                    self.builder.remove_section(name)
            self.builder.add_section(PromptSection(name="identity", content={"en": identity}, priority=10))
            output = (
                OUTPUT_POLICY
                if not skill
                else (
                    "# Skill Task Response\n\nFollow the task language and answer format. "
                    "Use the selected native Skill through read_file at its advertised absolute path. "
                    "Only this read-only Skill file is available; do not claim other tools or persistent memory.\n"
                    + "".join("Skill file: `" + item["path"] + "`\n" for item in self.manifest["skill_files"].values())
                )
            )
            self.builder.add_section(PromptSection(name="output", content={"en": output}, priority=65))
            sections = self.builder.get_all_sections()
            if set(sections) != set(self.manifest["required_sections"]):
                raise RuntimeError("Required text prompt section set differs")
            rendered = {name: section.render("en") for name, section in sections.items()}
            attest(self.builder.build(), sections=rendered, agent_id=self.agent_id, profile_version=PROFILE_VERSION)

    return CustomRail
