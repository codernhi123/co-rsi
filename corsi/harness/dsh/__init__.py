# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DeepSeek Harness official release and candidate resource policy."""

import json
import re
from pathlib import Path

SEED = Path(__file__).with_name("seed")


def release_identity():
    return json.loads(Path(__file__).with_name("upstream.json").read_bytes())


def normalize_options(config, *, base_dir=None):
    from corsi.harness.registry import normalize_options as shared
    from corsi.substrate.configuration import integer

    config = dict(config)
    release = release_identity()
    if config.pop("runtime_identity", release) != release:
        raise ValueError("Frozen DSH runtime identity differs from this CO-RSI release")
    if config.pop("model_api", "messages") != "messages":
        raise ValueError("DSH requires the Messages API")
    if {"max_turns", "llm_max_retries", "enable_file_tools"} & config.keys():
        raise ValueError("DSH uses native tools and turns; bound execution with max_calls and timeout")
    effort = config.pop("reasoning_effort", None)
    if effort is not None and effort not in ("off", "low", "high", "max"):
        raise ValueError("Unsupported DSH reasoning_effort")
    config.setdefault("provider", "deepseek-messages")
    options = shared(dict(config, model_api="chat_completions"), base_dir=base_dir)
    if effort is not None:
        options["reasoning_effort"] = effort
    if options.get("container_image") and not all(
        options.get(key) for key in ("model_only_network", "trusted_model_gateway", "upstream_stream")
    ):
        raise ValueError("DSH container execution requires the trusted streaming Messages gateway")
    if "max_calls" in options:
        integer(options["max_calls"], "max_calls", 1)
    options.pop("max_turns")
    return dict(options, model_api="messages", runtime_identity=release)


def execution_options(config):
    fields = (
        "timeout",
        "container_image",
        "upstream_stream",
        "max_calls",
        "runtime_identity",
    )
    return {key: config[key] for key in fields if key in config}


def materialize_benchmark(destination):
    from corsi.harness.assets import copy_seed

    return copy_seed(destination, SEED)


def benchmark_files():
    return tuple(path.relative_to(SEED).as_posix() for path in SEED.rglob("*") if path.is_file())


def validate_layout(names):
    names = set(names)
    if "AGENTS.md" not in names or any(
        name not in {"AGENTS.md", "components.yaml"} and not re.fullmatch(r"plugins/[a-z0-9][a-z0-9_-]*\.mjs", name)
        for name in names
    ):
        raise ValueError("DSH snapshots require AGENTS.md and may contain local plugins/*.mjs")


def validate_resources(root):
    root = Path(root)
    validate_layout(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def validate_candidate(files, config):
    validate_layout(files)
