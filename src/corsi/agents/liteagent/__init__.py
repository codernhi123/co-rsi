# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CO-RSI's built-in LiteAgent. No external evolution framework is required."""

import shutil
from pathlib import Path

RESOURCES = Path(__file__).with_name("resources")
NATIVE_PROFILES = ("benchmark-initial", "benchmark-evolution", "spreadsheetbench")
IMPLEMENTATION = "corsi-builtin-liteagent-v4"


def require_chat_completions(llm):
    if llm.get("model_api", "auto") not in ("auto", "chat_completions"):
        raise ValueError("LiteAgent requires chat_completions")


def materialize(destination: Path, source: Path | None = None) -> Path:
    from corsi.agents.assets import copy_seed

    root = copy_seed(destination, RESOURCES if source is None else source)
    if source is None or Path(source) == RESOURCES:
        from corsi.agents.components import freeze_declaration, rules

        freeze_declaration(root, rules())
    return root


def benchmark_files(profile):
    """List the paths produced by materialize_benchmark without copying resources."""
    from corsi.agents.components import resource_files

    if profile != "text" and profile not in NATIVE_PROFILES:
        raise ValueError("Unknown liteagent resource profile")
    if profile == "spreadsheetbench":
        return sorted([*benchmark_files("text"), "skills/spreadsheetbench/SKILL.md"])
    return sorted(
        path
        for path in [*resource_files(RESOURCES), "components.yaml"]
        if profile != "text" or not path.startswith("skills/")
    )


def materialize_benchmark(destination, *, profile="text"):
    """Copy the built-in candidate for the selected task profile."""
    if profile != "text" and profile not in NATIVE_PROFILES:
        raise ValueError("Unknown liteagent resource profile")
    if profile == "spreadsheetbench":
        root = materialize_benchmark(destination, profile="text")
        skill = root / "skills/spreadsheetbench/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_bytes(Path(__file__).with_name("spreadsheetbench.md").read_bytes())
        return root
    root = materialize(destination)
    if profile == "text":
        shutil.rmtree(root / "skills")
        (root / "agent.yaml").write_text(
            "prompts: {system: prompts/system.md}\ntools: []\nskills: []\nrails: []\nsub_agents: []\n",
            encoding="utf-8",
        )
    return root


def check_resources():
    return [] if (RESOURCES / "runtime/agent.py").is_file() else ["Built-in liteagent resources are missing"]


def __getattr__(name):
    if name == "LiteAgent":
        from .sdk import LiteAgent

        return LiteAgent
    if name == "AgentResult":
        from .runtime.process import AgentResult

        return AgentResult
    raise AttributeError(f"{__name__!r} has no attribute {name!r}")


def validate_container_resources(root):
    from corsi.agents.liteagent.runner import validate_directory

    validate_directory(root)
