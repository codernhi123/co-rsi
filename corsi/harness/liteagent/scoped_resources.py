# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate visible LiteAgent resources during candidate filtering."""

from corsi.harness.components import validate_agent
from corsi.harness.liteagent.resources.runtime.workspace import (
    RESERVED_RAILS,
    parse_role,
    selected_tools,
)


def validate_scoped_resources(files, changed, *, parent=None, editable=None):
    selected = {}
    has_config = "agent.yaml" in files
    if has_config:
        selected = validate_agent(files["agent.yaml"])
        if RESERVED_RAILS.intersection(selected.get("rails", [])):
            raise ValueError("Agent configuration cannot explicitly select built-in Rails")
    # The Guard receives a Scope view. A selected tool may be in a
    # fixed file that is visible only to full snapshot validation.
    paths = files.keys()
    if not has_config:
        paths = changed & paths
    selected_tools(files.__getitem__, paths, selected.get("tools", []), complete=False)
    for path, content in files.items():
        if path.startswith("sub_agents/") and path.endswith(".md"):
            parse_role(content.decode("utf-8"), path.rsplit("/", 1)[-1][:-3])
    if editable is not None:
        if "agent.yaml" in parent and "agent.yaml" not in files:
            raise ValueError("Agent resource configuration cannot be deleted")
        if "agent.yaml" in files:
            selections = selected
            prompts = dict(system="prompts/system.md")
            prompts.update(selections.get("prompts", {}))
            for path in prompts.values():
                # Hidden fixed files are not part of this Guardrail's view.
                # Resolved editable and readonly paths count even when absent.
                visible = path in parent or path in files or editable(path) in ("editable", "readonly")
                if visible and not files.get(path):
                    raise ValueError("Selected prompt missing or empty: " + path)
