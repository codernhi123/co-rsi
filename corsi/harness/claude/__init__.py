# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed official Claude Code CLI, controlled by its official Python SDK."""

import json
import os
import re
from importlib.metadata import distribution
from pathlib import Path

from corsi.substrate.json_io import load_json_strict

SEED = Path(__file__).with_name("seed")
SOURCE_UNAVAILABLE = (
    "Claude Code kernel source evolution is unavailable: Anthropic distributes the CLI "
    "and Agent SDK without the Claude Code kernel source."
)


def release_identity():
    return json.loads(Path(__file__).with_name("upstream.json").read_bytes())


def normalize_options(config, *, base_dir=None):
    from corsi.harness.registry import normalize_options as shared
    from corsi.substrate.configuration import integer

    config = dict(config)
    if {"source_environment", "source_build_identity"} & config.keys():
        raise ValueError(SOURCE_UNAVAILABLE)
    expected = release_identity()
    if config.pop("runtime_identity", expected) != expected:
        raise ValueError("Frozen Claude Code runtime identity differs from this release")
    if config.get("model_api", "messages") != "messages":
        raise ValueError("Claude Code requires the Messages API")
    if {"max_turns", "llm_max_retries", "enable_file_tools"} & config.keys():
        raise ValueError("Bound Claude Code through the Broker max_calls and timeout")
    if config.get("reasoning_effort") not in (None, "none", "low", "medium", "high", "xhigh"):
        raise ValueError("Unsupported trusted Claude reasoning effort")
    config.setdefault("provider", "anthropic-messages")
    options = shared(dict(config, model_api="chat_completions"), base_dir=base_dir)
    gateway_options = ("container_image", "model_only_network", "trusted_model_gateway", "upstream_stream")
    if not all(options.get(key) for key in gateway_options):
        raise ValueError("Claude Code requires the trusted streaming Messages gateway")
    integer(options.get("max_calls"), "max_calls", 1)
    options.pop("max_turns")
    return dict(options, model_api="messages", runtime_identity=expected)


def execution_options(config):
    fields = ("timeout", "container_image", "upstream_stream", "max_calls", "runtime_identity")
    return {key: config[key] for key in fields}


def materialize_benchmark(destination):
    from corsi.harness.assets import copy_seed

    return copy_seed(destination, SEED)


def benchmark_files():
    return tuple(path.relative_to(SEED).as_posix() for path in SEED.rglob("*") if path.is_file())


def _plugins(files):
    manifests, skills = set(), {}
    identifier = r"[a-z0-9][a-z0-9-]*"
    for name, content in files.items():
        if name in ("AGENTS.md", "components.yaml"):
            continue
        manifest = re.fullmatch(rf"plugins/({identifier})/\.claude-plugin/plugin\.json", name)
        skill = re.fullmatch(rf"plugins/({identifier})/skills/({identifier})/SKILL\.md", name)
        if manifest:
            plugin = manifest[1]
            value = load_json_strict(content)
            if (
                not isinstance(value, dict)
                or value.get("name") != plugin
                or any(
                    key not in ("name", "version", "description") or not isinstance(item, str)
                    for key, item in value.items()
                )
            ):
                raise ValueError("Claude plugin manifest may only declare its local name and metadata")
            manifests.add(plugin)
        elif skill and content.decode("utf-8").strip():
            skills.setdefault(skill[1], []).append(f"{skill[1]}:{skill[2]}")
        else:
            raise ValueError(f"Unsupported Claude Code candidate resource: {name}")
    if set(skills) != manifests:
        raise ValueError("Each local Claude plugin requires a manifest and at least one Skill")
    return skills


def validate_candidate(files, config):
    if "AGENTS.md" not in files:
        raise ValueError("Claude Code snapshot requires AGENTS.md")
    _plugins({name: value.content for name, value in files.items()})


def validate_resources(root):
    root = Path(root)
    files = {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    if "AGENTS.md" not in files:
        raise ValueError("Claude Code snapshot requires AGENTS.md")
    return _plugins(files)


def bundled_cli(expected):
    installed = distribution(expected["sdk_package"])
    if installed.version != expected["sdk_version"]:
        raise ValueError("Claude Agent SDK differs from frozen release")
    cli = Path(installed.locate_file("claude_agent_sdk/_bundled/claude")).absolute()
    if cli.is_symlink() or not cli.is_file() or not os.access(cli, os.X_OK):
        raise ValueError("Bundled Claude Code CLI is missing")
    return cli


def check_resources():
    try:
        validate_resources(SEED)
        bundled_cli(release_identity())
    except (ValueError, FileNotFoundError, ImportError) as exc:
        return [str(exc)]
    return []
