# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed official Codex and its versioned peripheral resources."""

import json
import shutil
from pathlib import Path

from tomllib import loads as load_toml

SEED = Path(__file__).with_name("seed")
RESOURCES = SEED  # Compatibility for callers of the initial integration.
REQUIRED_RESOURCES = ("config.toml", "AGENTS.md")
LEGACY_ERROR = (
    "Python-core Codex snapshots are retired. Use the original CO-RSI revision to resume "
    "the archived run, or start a new official Codex run with peripheral resources."
)


def validate_layout(files):
    if any(path.startswith("python_core/") for path in files):
        raise ValueError(LEGACY_ERROR)
    from corsi.contracts.models import ScopeSpec
    from corsi.harness.components import backend_rules
    from corsi.harness.registry import harness
    from corsi.substrate.storage.scope_guard import ScopeGuard

    rules = backend_rules(harness("codex"))
    guard = ScopeGuard(ScopeSpec([path for paths in rules.values() for path in paths]))
    for path in files:
        if path != "components.yaml" and guard.resolve(path) != "editable":
            raise ValueError("Unsupported official Codex resource: " + path)


def normalize_options(config, *, base_dir=None):
    from corsi.harness.registry import normalize_options as shared
    from corsi.substrate.configuration import integer

    config = dict(config)
    expected = release_identity()
    if config.pop("runtime_identity", expected) != expected:
        raise ValueError("Frozen official Codex runtime identity differs from this CO-RSI release")
    allow_web_search = config.pop("allow_web_search", False)
    if not isinstance(allow_web_search, bool):
        raise ValueError("allow_web_search must be boolean")
    if "max_turns" in config or "enable_file_tools" in config or "llm_max_retries" in config:
        raise ValueError("Codex keeps its native loop/retries; use timeout and max_calls")
    if config.get("model_api", "responses") != "responses":
        raise ValueError("Codex requires Responses API")
    # Reuse common scalar validation without imposing the chat transport.
    options = shared(dict(config, model_api="chat_completions"), base_dir=base_dir)
    options.pop("max_turns")
    options["model_api"] = "responses"
    options["allow_web_search"] = allow_web_search
    options["runtime_identity"] = expected
    if options.get("container_image") and not (
        options.get("trusted_model_gateway") and options.get("upstream_stream")
    ):
        raise ValueError("Codex container execution requires the trusted container Responses gateway")
    if "max_calls" in options:
        integer(options["max_calls"], "max_calls", 1)
    return options


def execution_options(config):
    fields = (
        "timeout",
        "container_image",
        "model_only_network",
        "trusted_model_gateway",
        "upstream_stream",
        "max_calls",
        "allow_web_search",
        "runtime_identity",
    )
    return {key: config[key] for key in fields if key in config}


def validate_worker(adapter):
    """Enforce disabled web search for Codex Workers."""
    if adapter.allow_web_search:
        raise ValueError("Codex Worker requires disabled web search")


def materialize_benchmark(destination):
    from corsi.harness.assets import copy_seed
    from corsi.harness.components import backend_rules, freeze_declaration
    from corsi.harness.registry import harness

    root = copy_seed(destination, RESOURCES)
    freeze_declaration(root, backend_rules(harness("codex")))
    return root


def validate_resources(root):
    root = Path(root)
    validate_layout([p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()])
    for path in REQUIRED_RESOURCES:
        if not (root / path).is_file():
            raise ValueError("Codex snapshot missing " + path)
    validate_config((root / "config.toml").read_text())


def validate_config(content):
    config = load_toml(content)
    if config.keys() - {"plugins"}:
        raise ValueError("Codex candidate config may only activate local plugins")
    plugins = config.get("plugins", {})
    if not isinstance(plugins, dict) or any(
        not isinstance(entry, dict) or set(entry) != {"enabled"} or not isinstance(entry["enabled"], bool)
        for entry in plugins.values()
    ):
        raise ValueError("Invalid Codex plugin activation")


def release_identity():
    return json.loads(Path(__file__).with_name("upstream.json").read_bytes())


def validate_candidate(files, config):
    del config
    validate_layout(files)
    for path in REQUIRED_RESOURCES:
        if path not in files:
            raise ValueError("Codex snapshot missing " + path)
    validate_config(files["config.toml"].content.decode("utf-8"))


def check_resources():
    try:
        validate_resources(RESOURCES)
        if shutil.which("codex-acp") is None:
            return ["ACP adapter 'codex-acp' not found on PATH"]
    except (ValueError, FileNotFoundError) as error:
        return [str(error)]
    return []


def benchmark_files(profile="text"):
    if profile != "text":
        raise ValueError("Unknown Codex resource profile: " + profile)
    from corsi.harness.components import resource_files

    return sorted([*resource_files(SEED), "components.yaml"])


def validate_scoped_resources(files, changed, *, parent=None, editable=None):
    validate_layout(files)
    if "config.toml" in files:
        validate_config(files["config.toml"].decode("utf-8"))
