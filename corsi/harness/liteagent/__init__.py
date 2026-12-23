# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CO-RSI's built-in LiteAgent. No external evolution framework is required."""

import shutil
from pathlib import Path

RESOURCES = Path(__file__).with_name("resources")
RESOURCE_PROFILE = "resources"
FULL_RESOURCE_PROFILE = "resources-full"
NATIVE_PROFILES = (RESOURCE_PROFILE, FULL_RESOURCE_PROFILE, "benchmark-initial", "benchmark-evolution")
IMPLEMENTATION = "corsi-builtin-liteagent-v4"


def require_chat_completions(llm):
    if llm.get("model_api", "auto") not in ("auto", "chat_completions"):
        raise ValueError("LiteAgent requires chat_completions")


def resource_components(profile="text"):
    if profile == "text":
        return {"prompt": ["prompts/**"]}
    if profile == RESOURCE_PROFILE:
        return {"prompt": ["prompts/**"], "skill": ["skills/**"]}
    if profile == FULL_RESOURCE_PROFILE:
        return {
            "prompt": ["prompts/**"],
            "skill": ["skills/**"],
            "tool": ["tools/**"],
            "code": ["rails/**"],
            "config": ["agent.yaml"],
        }
    if profile in ("benchmark-initial", "benchmark-evolution"):
        from corsi.harness.components import rules

        return rules()
    raise ValueError("Unknown liteagent resource profile")


def validate_components(declarations, profile="text"):
    from corsi.harness.components import _covers, rules

    value = rules(declarations)
    if profile in (RESOURCE_PROFILE, FULL_RESOURCE_PROFILE):
        upper = resource_components(profile)
        disallowed = set(value) - set(upper)
        if disallowed and profile == RESOURCE_PROFILE:
            raise ValueError(
                "LiteAgent resources profile permits only prompt and skill components; "
                "use benchmark-evolution with an isolated container for code, tool, or config"
            )
        for kind, paths in value.items():
            allowed = upper.get(kind, ())
            for path in paths:
                if not any(_covers(bound, path) for bound in allowed):
                    raise ValueError(f"Resource {kind}: {path} exceeds LiteAgent {profile} profile")
    return value


def materialize(destination: Path, source: Path | None = None) -> Path:
    from corsi.harness.assets import copy_seed

    root = copy_seed(destination, RESOURCES if source is None else source)
    if source is None or Path(source) == RESOURCES:
        from corsi.harness.components import freeze_declaration, rules

        freeze_declaration(root, rules())
    return root


def benchmark_files(profile):
    """List the paths produced by materialize_benchmark without copying resources."""
    from corsi.harness.components import resource_files

    if profile != "text" and profile not in NATIVE_PROFILES:
        raise ValueError("Unknown liteagent resource profile")
    return sorted(
        path
        for path in [*resource_files(RESOURCES), "components.yaml"]
        if profile not in ("text", RESOURCE_PROFILE, FULL_RESOURCE_PROFILE) or not path.startswith("skills/")
    )


def materialize_benchmark(destination, *, profile="text"):
    """Copy the built-in candidate for the selected task profile."""
    if profile != "text" and profile not in NATIVE_PROFILES:
        raise ValueError("Unknown liteagent resource profile")
    root = materialize(destination)
    if profile in ("text", RESOURCE_PROFILE, FULL_RESOURCE_PROFILE):
        shutil.rmtree(root / "skills")
        (root / "agent.yaml").write_text(
            "prompts: {system: prompts/system.md}\ntools: []\nskills: []\nrails: []\nsub_agents: []\n",
            encoding="utf-8",
        )
    return root


def sync_seed_overlay(source_dir):
    """Synchronize agent.yaml skills list and validate a LiteAgent candidate after seed overlay."""
    import yaml

    from corsi.harness.components import read_yaml
    from corsi.harness.liteagent.runner import validate_directory

    root = Path(source_dir)
    agent_path = root / "agent.yaml"
    if not agent_path.is_file():
        return
    skills_dir = root / "skills"
    skills = sorted(p.parent.name for p in skills_dir.glob("*/SKILL.md")) if skills_dir.is_dir() else []
    agent = read_yaml(agent_path.read_bytes())
    agent["skills"] = skills
    agent_path.write_text(yaml.safe_dump(agent, sort_keys=False), encoding="utf-8")
    validate_directory(root)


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
    from corsi.harness.liteagent.runner import validate_directory

    validate_directory(root)
