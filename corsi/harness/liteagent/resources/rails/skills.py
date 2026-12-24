# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Discover and register directory Skills for one LiteAgent."""

import re

try:
    from runtime.rail_base import AgentRail
except ImportError:
    from corsi.harness.liteagent.resources.runtime.rail_base import AgentRail

SCHEMA = {
    "name": "read_skill",
    "description": "Open the instructions for a Skill listed in the system message.",
    "parameters": {
        "type": "object",
        "properties": {"skill": {"type": "string"}},
        "required": ["skill"],
        "additionalProperties": False,
    },
}


def _workspace():
    try:
        from runtime import workspace
    except ImportError:
        from corsi.harness.liteagent.resources.runtime import workspace
    return workspace


def _skill_path(root, name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("Expected the name of an available directory Skill")
    return _workspace().resource_path(root, f"skills/{name}/SKILL.md")


def read_skill(root, name):
    with _skill_path(root, name).open(encoding="utf-8") as stream:
        _workspace().skill_description(stream, name)
        return stream.read().strip()


def _skills(root, selected):
    ws = _workspace()
    folder = ws.resource_path(root, "skills")
    found = {}
    for path in sorted(folder.glob("*/SKILL.md")):
        name = path.parent.name
        with _skill_path(root, name).open(encoding="utf-8") as stream:
            found[name] = ws.skill_description(stream, name)
    if set(selected) - found.keys():
        name = sorted(set(selected) - found.keys())[0]
        raise ValueError(f"Skill {name} requires skills/{name}/SKILL.md")
    return found


class Rail(AgentRail):
    def __init__(self, root, config):
        self.root = root
        self.skills = _skills(root, config.get("skills", []))

    def init(self, agent):
        if not self.skills:
            return
        catalog = "\n".join(f"- {name}: {summary}" for name, summary in self.skills.items())
        bundle = agent.config["context"].workspace
        bundle.system_prompt += "\n\n## Available skills\nUse read_skill to open a relevant procedure.\n" + catalog
        bundle.register_tool(SCHEMA, self.read)

    async def read(self, args, _invocation):
        name = args.get("skill")
        if not isinstance(name, str) or name not in self.skills:
            raise ValueError("Choose a Skill from the current catalog")
        return read_skill(self.root, name)
