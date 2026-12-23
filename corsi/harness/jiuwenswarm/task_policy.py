# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read the policy shipped with the JiuwenSwarm Task image."""

import json
from hashlib import sha256

from corsi.contracts.models import validate_relative_path
from corsi.substrate.configuration import fields, integer, text
from corsi.substrate.yaml_config import load_builtin_defaults

_policy = fields(
    load_builtin_defaults("jiuwenswarm_task"),
    {},
    required=("environment_response_bytes", "resources", "workspace"),
)
_resources = fields(_policy["resources"], {}, required=("declaration", "default_system_prompt"))
_workspace = fields(_policy["workspace"], {}, required=("mode", "tools", "skill_instruction_bytes"))
TASK_POLICY_SHA256 = sha256(json.dumps(_policy, sort_keys=True).encode("utf-8")).hexdigest()
ENVIRONMENT_RESPONSE_BYTES = integer(_policy["environment_response_bytes"], "environment_response_bytes", 1)
AGENT_DECLARATION = text(_resources["declaration"], "resources.declaration")
DEFAULT_SYSTEM_PROMPT = text(_resources["default_system_prompt"], "resources.default_system_prompt")
validate_relative_path(AGENT_DECLARATION)
validate_relative_path(DEFAULT_SYSTEM_PROMPT)
WORKSPACE_MODE = text(_workspace["mode"], "workspace.mode")
_tools = _workspace["tools"]
if not isinstance(_tools, list) or not _tools:
    raise ValueError("workspace.tools must list distinct native tools")
WORKSPACE_TOOLS = tuple(text(tool, "workspace.tools") for tool in _tools)
if len(WORKSPACE_TOOLS) != len(set(WORKSPACE_TOOLS)):
    raise ValueError("workspace.tools must list distinct native tools")
WORKSPACE_SKILL_INSTRUCTION_BYTES = integer(
    _workspace["skill_instruction_bytes"], "workspace.skill_instruction_bytes", 1
)


def system_prompt_path(selection):
    return selection.get("prompts", {}).get("system", DEFAULT_SYSTEM_PROMPT)


def skill_path(name):
    return f"skills/{name}/SKILL.md"
