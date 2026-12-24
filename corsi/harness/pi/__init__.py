# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Official Pi CLI release and editable perimeter."""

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
    expected = release_identity()
    if config.pop("runtime_identity", expected) != expected:
        raise ValueError("Frozen Pi CLI release differs from the supported release")
    if config.get("model_api", "chat_completions") != "chat_completions":
        raise ValueError("Pi uses the trusted Chat Completions route")
    if "max_turns" in config or "llm_max_retries" in config or "enable_file_tools" in config:
        raise ValueError("Pi uses native tools and turns; bound execution with max_calls and timeout")
    config.setdefault("provider", "pi-chat")
    options = shared(dict(config, model_api="chat_completions"), base_dir=base_dir)
    if options.get("container_image") and not all(
        options.get(key) for key in ("model_only_network", "trusted_model_gateway", "upstream_stream")
    ):
        raise ValueError("Pi container execution requires the trusted streaming Chat Completions gateway")
    if "max_calls" in options:
        integer(options["max_calls"], "max_calls", 1)
    options.pop("max_turns")
    return dict(options, runtime_identity=expected)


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
        name not in {"AGENTS.md", "components.yaml"} and not re.fullmatch(r"extensions/[a-z0-9][a-z0-9_-]*\.mjs", name)
        for name in names
    ):
        raise ValueError("Pi snapshots require AGENTS.md and may contain local extensions/*.mjs")


def validate_resources(root):
    root = Path(root)
    validate_layout(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def validate_candidate(files, config):
    validate_layout(files)
