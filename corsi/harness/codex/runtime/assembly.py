# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage candidate resources and construct a private SDK environment."""

import json
import os
import re
import shutil

import tomllib

from corsi.substrate.json_io import load_json_strict


def stage_resources(source, working, home):
    shutil.copyfile(source / "config.toml", home / "config.toml")
    for name in ("AGENTS.md", ".agents", "plugins", "skills"):
        resource = source / name
        if resource.is_dir():
            destination = working / (".agents/skills" if name == "skills" else name)
            shutil.copytree(resource, destination, dirs_exist_ok=True)
        elif resource.is_file():
            shutil.copyfile(resource, working / name)


def local_plugins(home, working):
    config = tomllib.loads((home / "config.toml").read_text())
    enabled = [name for name, entry in config.get("plugins", {}).items() if entry["enabled"]]
    if not enabled:
        return []
    marketplace = load_json_strict((working / ".agents/plugins/marketplace.json").read_bytes())
    name = marketplace["name"]
    plugin_id = r"[a-z0-9]+(?:-[a-z0-9]+)*"
    if not re.fullmatch(plugin_id, name):
        raise ValueError("Invalid local Codex marketplace name")
    available = set()
    for plugin in marketplace["plugins"]:
        source = plugin["source"]
        path = source.get("path", "")
        directory = (working / path).resolve()
        invalid_plugin = "Codex marketplace entries require local snapshot plugins"
        if not re.fullmatch(plugin_id, plugin["name"]) or source.get("source") != "local":
            raise ValueError(invalid_plugin)
        if not path.startswith("./plugins/") or working / "plugins" not in directory.parents or not directory.is_dir():
            raise ValueError(invalid_plugin)
        available.add(f"{plugin['name']}@{name}")
    if set(enabled) - available:
        raise ValueError("Enabled Codex plugins must be declared in the snapshot marketplace")
    return enabled


def sdk_request(private, working, prompt, llm, *, broker_owned, allow_web_search=False, trust_project=False):
    """Keep environment and model controls outside candidate resources."""
    home = private / "codex"
    env = {
        "HOME": str(private),
        "CODEX_HOME": str(home),
        "XDG_CONFIG_HOME": str(private / "config"),
        "XDG_DATA_HOME": str(private / "data"),
        "XDG_CACHE_HOME": str(private / "cache"),
        "PATH": os.defpath,
        "CORSI_CODEX_TOKEN": llm["api_key"],
    }
    settings = {
        "model_provider": "corsi",
        "model_providers.corsi.name": "CO-RSI",
        "model_providers.corsi.base_url": llm["base_url"],
        "model_providers.corsi.env_key": "CORSI_CODEX_TOKEN",
        "model_providers.corsi.wire_api": "responses",
        "model_providers.corsi.request_max_retries": 0,
        "model_providers.corsi.stream_max_retries": 0,
        "model_providers.corsi.supports_websockets": False,
        "cli_auth_credentials_store": "file",
        "web_search": "live" if allow_web_search else "disabled",
        "shell_environment_policy.inherit": "none",
        "shell_environment_policy.set.PATH": env["PATH"],
        "features.remote_plugin": False,
        "features.apps": False,
        f"projects.{json.dumps(str(working))}.trust_level": "trusted" if trust_project else "untrusted",
    }
    if not broker_owned:
        settings["sandbox_mode"] = "read-only"
    if llm.get("reasoning_effort"):
        settings["model_reasoning_effort"] = llm["reasoning_effort"]
    return dict(
        cwd=str(working),
        prompt=prompt,
        model=llm["model_name"],
        broker_owned=broker_owned,
        overrides=[f"{key}={json.dumps(value)}" for key, value in settings.items()],
    ), env
