# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen predefined-team contract for the JiuwenSwarm SWE-bench Target."""

from copy import deepcopy
from pathlib import Path

from corsi.harness.components import read_yaml

TEAM_DECLARATION = "team.yaml"
TEAM_TEMPLATE = "corsi_repair"
TEAM_WORKSPACE_MODE = "team.work.normal"
LEADER_MEMBER = "planner"
EDITOR_MEMBER = "editor"
REVIEWER_MEMBER = "reviewer"
SHELL_TOOLS = (
    "bash",
    "powershell",
    "mcp_exec_command",
    "create_terminal",
    "exec_command",
    "web_search",
    "web_fetch_webpage",
    "web_paid_search",
)
SPAWN_TOOLS = (
    "spawn_teammate",
    "spawn_member",
    "build_team",
)
FILE_TOOLS = (
    "read_file",
    "write_file",
    "list_files",
    "glob",
    "grep",
    "edit_file",
)
TEAM_TOOLS = (
    "create_task",
    "update_task",
    "view_task",
    "send_message",
    "member_complete_task",
    "verify_task",
    "workspace_meta",
    "clean_team",
)
ALLOWED_TOOLS = FILE_TOOLS + TEAM_TOOLS
_REQUIRED = {
    "team_mode": "predefined",
    "dispatch_mode": "scheduled",
    "bootstrap_mode": "framework",
}
_REQUIRED_AGENTS = {"leader", EDITOR_MEMBER, REVIEWER_MEMBER}


def validate_team(content):
    """Accept only the frozen Planner/Editor/Reviewer predefined roster."""
    team = read_yaml(content)
    if not isinstance(team, dict):
        raise ValueError("team.yaml must be a mapping")
    for key, expected in _REQUIRED.items():
        if team.get(key) != expected:
            raise ValueError(f"team.yaml requires {key}={expected}")
    if team.get("enable_swarmflow") not in (None, False):
        raise ValueError("team.yaml must keep enable_swarmflow disabled")
    if team.get("enable_hitt") not in (None, False):
        raise ValueError("team.yaml must keep enable_hitt disabled")
    leader = team.get("leader")
    if not isinstance(leader, dict) or leader.get("member_name") != LEADER_MEMBER:
        raise ValueError("team.yaml leader must be the frozen planner")
    members = team.get("predefined_members")
    if not isinstance(members, list) or len(members) != 2:
        raise ValueError("team.yaml requires editor and reviewer predefined_members")
    names = []
    for item in members:
        if not isinstance(item, dict):
            raise ValueError("team.yaml predefined_members must be mappings")
        name = item.get("member_name")
        names.append(name)
        expected_key = {EDITOR_MEMBER: EDITOR_MEMBER, REVIEWER_MEMBER: REVIEWER_MEMBER}.get(name)
        if expected_key is None or item.get("agent_key") != expected_key:
            raise ValueError("team.yaml predefined_members must keep the frozen editor and reviewer agents")
    if names != [EDITOR_MEMBER, REVIEWER_MEMBER]:
        raise ValueError("team.yaml predefined_members must be editor then reviewer")
    agents = team.get("agents")
    if not isinstance(agents, dict) or not _REQUIRED_AGENTS <= set(agents):
        raise ValueError("team.yaml agents must declare leader, editor and reviewer")
    if set(agents) - (_REQUIRED_AGENTS | {"teammate"}):
        raise ValueError("team.yaml agents exceed the frozen roster")
    return team


def load_team(candidate):
    path = Path(candidate) / TEAM_DECLARATION
    if not path.is_file():
        raise ValueError("Missing candidate resource: team.yaml")
    return validate_team(path.read_bytes())


def bind_team_runtime(config, team, instructions):
    """Install the frozen roster into the run-local Jiuwen config."""
    bound = deepcopy(team)
    prefix = (instructions or "").strip()
    agents = bound.setdefault("agents", {})
    for spec in agents.values():
        if isinstance(spec, dict):
            # Team members default to auto image probing. The trusted gateway
            # treats the probe's image_url 400 as a fatal model failure, so keep
            # the same explicit disable already applied to the single-agent path.
            spec["enable_read_image_multimodal"] = False
            if prefix:
                current = str(spec.get("system_prompt") or spec.get("prompt") or "").strip()
                spec["system_prompt"] = prefix + ("\n\n" + current if current else "")
    if prefix:
        leader = bound.setdefault("leader", {})
        leader["prompt"] = prefix + "\n\n" + str(leader.get("prompt") or "").strip()
        for member in bound.get("predefined_members") or ():
            if isinstance(member, dict):
                member["prompt"] = prefix + "\n\n" + str(member.get("prompt") or "").strip()
    bound["team_mode"] = "predefined"
    bound["dispatch_mode"] = "scheduled"
    bound["bootstrap_mode"] = "framework"
    bound["enable_swarmflow"] = False
    bound["enable_hitt"] = False
    config.setdefault("modes", {})["team"] = {TEAM_TEMPLATE: bound}
    permissions = config.setdefault("permissions", {})
    permissions["enabled"] = True
    permissions.setdefault("defaults", {})["*"] = "deny"
    # Replace the template allow-list so leftover host tools cannot stay allowed.
    tools = {name: "allow" for name in ALLOWED_TOOLS}
    for name in SHELL_TOOLS + SPAWN_TOOLS:
        tools[name] = "deny"
    permissions["tools"] = tools
    return config
