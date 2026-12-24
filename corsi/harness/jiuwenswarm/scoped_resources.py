# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate visible native Skill resources."""

import yaml

from corsi.harness.jiuwenswarm import validate_agent


def validate_scoped_resources(files, changed, *, parent=None, editable=None):
    if "agent.yaml" in files:
        agent = validate_agent(files["agent.yaml"])
        if set(agent["tools"]) - {"read_file"} or agent["skills"] and "read_file" not in agent["tools"]:
            raise ValueError("Native Skill selection requires the supported read_file capability")
    if "team.yaml" in files:
        from corsi.harness.jiuwenswarm.team_policy import validate_team

        validate_team(files["team.yaml"])
    for path, content in files.items():
        if not path.startswith("skills/") or not path.endswith("/SKILL.md"):
            continue
        parts = path.split("/")
        if len(parts) != 3:
            raise ValueError("Native Skill entry must be skills/<name>/SKILL.md")
        raw = content.decode("utf-8").replace("\r\n", "\n")
        if not raw.startswith("---\n") or "\n---\n" not in raw[4:]:
            raise ValueError("Missing Skill frontmatter")
        header, body = raw[4:].split("\n---\n", 1)
        metadata = yaml.safe_load(header)
        if not isinstance(metadata, dict):
            raise ValueError("Invalid native Skill metadata or body")
        description = metadata.get("description")
        valid_description = isinstance(description, str) and bool(description.strip())
        if metadata.get("name") != parts[1] or not valid_description or not body.strip():
            raise ValueError("Invalid native Skill metadata or body")
