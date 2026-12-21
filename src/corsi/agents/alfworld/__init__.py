# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One mutable Skill, a frozen interaction tool and the standard LiteAgent gateway."""

from pathlib import Path

from corsi.agents.liteagent import materialize_benchmark as liteagent_resources
from corsi.agents.registry import normalize_liteagent

SKILL = "skills/alfworld/SKILL.md"


def normalize(config, *, base_dir):
    options = normalize_liteagent(dict({"max_turns": 51, "max_calls": 51}, **config), base_dir=base_dir)
    if any(options.get(k) for k in ("container_image", "enable_file_tools", "model_only_network", "upstream_stream")):
        raise ValueError("ALFWorld requires host execution and its fixed action tool")
    if options["failure_policy"] != "stop":
        raise ValueError("ALFWorld infrastructure failures must stop evaluation")
    return options


def execution_options(config):
    return {key: config[key] for key in ("max_turns", "max_calls", "timeout")}


def materialize_benchmark(destination, *, profile="text"):
    if profile != "text":
        raise ValueError("ALFWorld requires the text resource profile")
    root = liteagent_resources(destination, profile="text")
    (root / "tools/alfworld.py").write_bytes(Path(__file__).with_name("tool.py").read_bytes())
    (root / "agent.yaml").write_text(
        "prompts: {system: prompts/system.md}\ntools: [alfworld_step]\nskills: [alfworld]\nrails: []\nsub_agents: []\n",
        encoding="utf-8",
    )
    (root / SKILL).parent.mkdir(parents=True)
    (root / SKILL).write_text(
        "---\nname: alfworld\ndescription: Plan household tasks from observations and track progress.\n---\n\n"
        "Identify the target object, its required state and destination. Track visited places and inventory. "
        "Choose one admissible command, observe the outcome, and update your plan before acting again.\n",
        encoding="utf-8",
    )
    return root
