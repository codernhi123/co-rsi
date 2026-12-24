# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bundled seed for the independent JiuwenSwarm runtime."""

import shutil
from pathlib import Path

SEED = Path(__file__).with_name("seed")
SMOKE = Path(__file__).with_name("smoke")
SKILL_PROFILE = "resources"
SWEBENCH_RESOURCE_PROFILE = "swebench_resources"
SWEBENCH_PREDEFINED_TEAM_PROFILE = "swebench_predefined_team"
SWEBENCH_PROFILES = (SWEBENCH_RESOURCE_PROFILE, SWEBENCH_PREDEFINED_TEAM_PROFILE)


def validate_experiment_profile(profile, task_kind, target):
    """Validate the resource profile against the fixed Target's execution mode."""
    if "workspace_transport" in target and profile != SWEBENCH_RESOURCE_PROFILE:
        raise ValueError("Jiuwen workspace_mode requires SWE-bench resources")
    prompt_profile = target.get("prompt_profile")
    if profile in SWEBENCH_PROFILES:
        if task_kind != "repository_patch" or prompt_profile not in (None, "native"):
            raise ValueError("SWE-bench resources require a repository patch Target")
    if (profile == SKILL_PROFILE) != (prompt_profile == "qa_skill_v1"):
        raise ValueError("Jiuwen native Skill resources and qa_skill_v1 must be selected together")


def _seed_skills(profile):
    if profile == SKILL_PROFILE:
        return SMOKE / "skills"
    if profile in SWEBENCH_PROFILES:
        return Path(__file__).with_name("swebench") / "skills"
    return None


def release_identity():
    """Identity of trusted sources, dependencies and the shipped Task runtime."""
    import hashlib

    from corsi.harness.assets import asset
    from corsi.harness.jiuwenswarm.task_policy import TASK_POLICY_SHA256

    return dict(
        sources=hashlib.sha256(asset("sources").read_bytes()).hexdigest(),
        dependency_lock=hashlib.sha256(asset("jiuwen-lock").read_bytes()).hexdigest(),
        task_policy_sha256=TASK_POLICY_SHA256,
        platform="linux-x86_64-py312",
        runtime_version="4",
    )


def benchmark_files(profile):
    from corsi.harness.components import resource_files

    paths = set(resource_files(SEED))
    paths.add("agent.yaml")
    skills = _seed_skills(profile)
    if skills is not None:
        paths.add("components.yaml")
        paths.update(f"skills/{path}" for path in resource_files(skills))
    if profile == SWEBENCH_PREDEFINED_TEAM_PROFILE:
        paths.add("team.yaml")
    return sorted(paths)


def _validate_prompt_profile_identity(profile, identity):
    from .runtime.profile import prompt_profile_identity

    if identity != prompt_profile_identity(profile):
        raise ValueError("Jiuwen prompt profile runtime identity changed")


def execution_options(config):
    from corsi.harness.harness_options import default_execution_options

    options = default_execution_options(config)
    if "workspace_transport" in config:
        options["workspace_transport"] = config["workspace_transport"]
        options["workspace_mode"] = config.get("workspace_mode", "code")
    if "prompt_profile" in config:
        profile = options["prompt_profile"] = config["prompt_profile"]
        if profile in ("qa_text_v1", "qa_skill_v1"):
            identity = config.get("prompt_profile_identity")
            _validate_prompt_profile_identity(profile, identity)
            options["frozen_prompt_profile_identity"] = identity
            options["allowed_tools"] = ("read_file",) if profile == "qa_skill_v1" else ()
    return options


def normalize_options(config, *, base_dir=None):
    """Separate the fixed native model API from C's trusted transport policy."""
    from corsi.harness.registry import normalize_options as shared_options
    from corsi.substrate.configuration import fields, integer, text

    if not isinstance(config, dict):
        fields(config, {})
    bridge_keys = (
        "runtime_identity",
        "container_image",
        "model_only_network",
        "trusted_model_gateway",
        "upstream_stream",
        "max_calls",
        "reasoning_effort",
        "prompt_profile",
        "prompt_profile_identity",
        "allowed_tools",
        "workspace_mode",
        "workspace_transport",
    )
    bridge = {key: config[key] for key in bridge_keys if key in config}
    if any(key in config for key in ("enable_file_tools", "llm_max_retries")):
        raise ValueError("Selected harness does not expose these native model/container options")
    result = shared_options({key: value for key, value in config.items() if key not in bridge}, base_dir=base_dir)
    if result["model_api"] != "auto":
        raise ValueError("Selected harness does not expose model_api")
    for key in ("model_only_network", "trusted_model_gateway", "upstream_stream"):
        if key in bridge and not isinstance(bridge[key], bool):
            raise ValueError(key + " must be boolean")
    if "container_image" in bridge:
        text(bridge["container_image"], "container_image")
        if not bridge.get("model_only_network") or not bridge.get("trusted_model_gateway"):
            raise ValueError("Jiuwen Task image requires isolated trusted model gateway")
    if "workspace_mode" in bridge or "workspace_transport" in bridge:
        transport = bridge.get("workspace_transport", "cli")
        if transport not in ("cli", "agentos"):
            raise ValueError("Jiuwen workspace_transport must be cli or agentos")
        if bridge.get("workspace_mode") == "normal" and transport != "agentos":
            raise ValueError("Jiuwen standalone normal requires workspace_transport=agentos")
        bridge["workspace_transport"] = transport
        bridge.setdefault("workspace_mode", "code")
        if bridge["workspace_mode"] not in ("normal", "code"):
            raise ValueError("Jiuwen workspace_mode requires normal or code")
        if bridge.get("prompt_profile") not in (None, "native"):
            raise ValueError("Jiuwen workspace_mode requires the native profile")
    if "allowed_tools" in bridge:
        if "workspace_transport" in bridge:
            raise ValueError("Jiuwen workspace tools are fixed by the repository Task, omit allowed_tools")
        tools = bridge["allowed_tools"]
        tools_error = "allowed_tools must list distinct JiuwenSwarm file tools"
        if not isinstance(tools, list) or any(not isinstance(name, str) for name in tools):
            raise ValueError(tools_error)
        unique_tools = set(tools)
        if len(unique_tools) != len(tools) or not unique_tools <= {"read_file", "write_file", "list_files"}:
            raise ValueError(tools_error)
        required = {"qa_text_v1": set(), "qa_skill_v1": {"read_file"}}.get(bridge.get("prompt_profile"))
        if required is not None and set(tools) != required:
            raise ValueError("allowed_tools conflicts with the Jiuwen prompt profile")
    if "max_calls" in bridge:
        integer(bridge["max_calls"], "max_calls", 1)
    if "reasoning_effort" in bridge:
        if bridge["reasoning_effort"] not in ("none", "minimal", "low", "medium", "high", "xhigh"):
            raise ValueError("Unsupported reasoning_effort")
    if "prompt_profile" in bridge and bridge["prompt_profile"] not in (
        "native",
        "qa_text_v1",
        "qa_skill_v1",
    ):
        raise ValueError("Unsupported Jiuwen Target prompt_profile")
    if bridge.get("prompt_profile") in ("qa_text_v1", "qa_skill_v1"):
        from corsi.harness.jiuwenswarm.runtime.profile import prompt_profile_identity

        profile = bridge["prompt_profile"]
        identity = bridge.get("prompt_profile_identity", prompt_profile_identity(profile))
        _validate_prompt_profile_identity(profile, identity)
        bridge["prompt_profile_identity"] = identity
    elif "prompt_profile_identity" in bridge:
        raise ValueError("Native Jiuwen profile has no text profile identity")
    if "runtime_identity" in bridge or bridge.get("container_image"):
        expected = release_identity()
        identity = bridge.get("runtime_identity", expected)
        if identity != expected:
            raise ValueError("Frozen JiuwenSwarm runtime identity changed")
        bridge["runtime_identity"] = identity
    return dict(result, **bridge)


def resource_components(profile="text"):
    if profile == "text":
        return {"prompt": ["prompts/system.md"]}
    if profile == SKILL_PROFILE:
        return {"prompt": ["prompts/**"], "skill": ["skills/**"], "config": ["agent.yaml"]}
    if profile in SWEBENCH_PROFILES:
        return {"prompt": ["prompts/system.md"], "skill": ["skills/*/SKILL.md"]}
    raise ValueError("Unknown Jiuwen resource profile")


def validate_components(declarations, profile="text"):
    from corsi.harness.components import rules

    value = rules(declarations)
    if profile == "text":
        if value != resource_components("text"):
            raise ValueError("Jiuwen text resources permit only the system instruction")
    elif profile in SWEBENCH_PROFILES:
        if (
            any(path != "prompts/system.md" for path in value.get("prompt", ()))
            or any(
                not path.startswith("skills/") or path.count("/") != 2 or not path.endswith("/SKILL.md") or "**" in path
                for path in value.get("skill", ())
            )
            or set(value) - {"prompt", "skill"}
        ):
            raise ValueError("SWE-bench resources permit the system instruction and skill documents")
    elif profile == SKILL_PROFILE:
        if any(
            path != "agent.yaml" and not path.startswith(("prompts/", "skills/"))
            for paths in value.values()
            for path in paths
        ):
            raise ValueError("Jiuwen resource declarations require a supported native loading path")
    else:
        raise ValueError("Unknown Jiuwen resource profile")
    return value


def validate_agent(content):
    import re

    from corsi.contracts.models import validate_relative_path
    from corsi.harness.components import read_yaml

    from .task_policy import WORKSPACE_MODE

    agent = read_yaml(content)
    if (
        not isinstance(agent, dict)
        or agent.get("mode") not in ("agent.work.normal", WORKSPACE_MODE)
        or set(agent) - {"mode", "tools", "skills", "prompts"}
    ):
        raise ValueError("agent.yaml permits native resource selections only")
    for field in ("tools", "skills"):
        names = agent.get(field)
        if (
            not isinstance(names, list)
            or any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", n) for n in names)
            or len(names) != len(set(names))
        ):
            raise ValueError("Native resource selections require distinct simple names")
    prompts = agent.get("prompts", {})
    if not isinstance(prompts, dict) or set(prompts) - {"system"}:
        raise ValueError("Native prompt selection permits only the system instruction")
    for path in prompts.values():
        validate_relative_path(path)
        if not path.startswith("prompts/") or "*" in path:
            raise ValueError("Native system instruction must select a file under prompts/")
    return agent


def materialize_benchmark(destination, *, profile=None):
    target = Path(shutil.copytree(SEED, destination))
    if profile is None:
        return target
    declarations = resource_components(profile)
    seed_skills = _seed_skills(profile)
    if seed_skills is not None:
        import yaml

        from .task_policy import WORKSPACE_MODE

        mode = WORKSPACE_MODE if profile == SWEBENCH_RESOURCE_PROFILE else "agent.work.normal"
        shutil.copytree(seed_skills, target / "skills", dirs_exist_ok=True)
        skills = sorted(path.parent.name for path in (target / "skills").glob("*/SKILL.md"))
        (target / "agent.yaml").write_text(
            yaml.safe_dump(dict(mode=mode, tools=["read_file"] if skills else [], skills=skills)),
            encoding="utf-8",
        )
        (target / "components.yaml").write_text(yaml.safe_dump(declarations), encoding="utf-8")
        if profile == SWEBENCH_PREDEFINED_TEAM_PROFILE:
            from corsi.harness.jiuwenswarm.team_policy import TEAM_DECLARATION, validate_team

            content = (Path(__file__).with_name("swebench") / TEAM_DECLARATION).read_bytes()
            validate_team(content)
            (target / TEAM_DECLARATION).write_bytes(content)
    else:
        (target / "agent.yaml").write_text("mode: agent.work.normal\ntools: []\nskills: []\n", encoding="utf-8")
    return target


def sync_seed_overlay(source_dir):
    """Synchronize agent.yaml skills/tools and validate a JiuwenSwarm candidate after seed overlay."""
    import yaml

    from corsi.harness.components import read_yaml

    root = Path(source_dir)
    agent_path = root / "agent.yaml"
    if not agent_path.is_file():
        return
    skills_dir = root / "skills"
    skills = sorted(p.parent.name for p in skills_dir.glob("*/SKILL.md")) if skills_dir.is_dir() else []
    agent = read_yaml(agent_path.read_bytes())
    agent["skills"] = skills
    if skills and "read_file" not in agent.get("tools", ()):
        agent["tools"] = [*agent.get("tools", ()), "read_file"]
    raw = yaml.safe_dump(agent, sort_keys=False)
    validate_agent(raw.encode("utf-8"))
    agent_path.write_text(raw, encoding="utf-8")


def materialize_smoke(destination):
    root = materialize_benchmark(destination)
    shutil.copytree(Path(__file__).with_name("smoke"), root, dirs_exist_ok=True)
    return root


def _agent_selection(paths, read, allowed_tools):
    import re

    from .task_policy import AGENT_DECLARATION

    if AGENT_DECLARATION in paths:
        return validate_agent(read(AGENT_DECLARATION))
    skills = sorted(
        path.split("/")[1]
        for path in paths
        if path.startswith("skills/") and path.count("/") == 2 and path.endswith("/SKILL.md")
    )
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in skills):
        raise ValueError("Candidate skills must be explicit safe directory names")
    return dict(tools=sorted(allowed_tools), skills=skills)


def _resource_selection(paths, read, allowed_tools):
    import re

    import yaml

    from .task_policy import skill_path, system_prompt_path

    agent = _agent_selection(paths, read, allowed_tools)
    prompt = system_prompt_path(agent)
    if not read(prompt).decode("utf-8").strip():
        raise ValueError("Missing or empty selected system instruction")
    tools, skills = agent.get("tools"), agent.get("skills")
    if not isinstance(tools, list) or any(not isinstance(name, str) for name in tools):
        raise ValueError("Candidate tools must be an explicit string list")
    if set(tools) - set(allowed_tools) or len(set(tools)) != len(tools):
        raise ValueError("Candidate tools exceed adapter policy or contain duplicates")
    if not isinstance(skills, list) or any(
        not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in skills
    ):
        raise ValueError("Candidate skills must be explicit safe directory names")
    if len(set(skills)) != len(skills):
        raise ValueError("Duplicate Skill selection")
    for name in skills:
        skill = skill_path(name)
        if skill not in paths:
            raise ValueError(f"Missing selected Skill: {name}")
        text = read(skill).decode("utf-8")
        pieces = text.split("---", 2)
        metadata = yaml.safe_load(pieces[1]) if text.startswith("---") and len(pieces) == 3 else None
        invalid_skill = f"Invalid Skill front matter: {name}"
        if not isinstance(metadata, dict) or metadata.get("name") != name:
            raise ValueError(invalid_skill)
        description = metadata.get("description")
        if not isinstance(description, str) or not description.strip() or not pieces[2].strip():
            raise ValueError(invalid_skill)
    if skills and "read_file" not in tools:
        raise ValueError("Selected Skills require read_file for progressive disclosure")
    return tools, skills


def load_agent_resources(candidate, allowed_tools):
    from corsi.substrate.sandbox.workspace_paths import checked_directory

    candidate = checked_directory(candidate)

    def read(path):
        resource = candidate / path
        if not resource.is_file():
            raise ValueError(f"Missing candidate resource: {path}")
        return resource.read_bytes()

    paths = {path.relative_to(candidate).as_posix() for path in candidate.rglob("*") if path.is_file()}
    return _resource_selection(paths, read, allowed_tools)


def validate_candidate(files, config):
    import yaml

    def read(path):
        if path not in files:
            raise ValueError(f"Missing candidate resource: {path}")
        return files[path].content

    try:
        read("config/config.yaml")
        profile = config.get("prompt_profile")
        if profile in ("qa_text_v1", "qa_skill_v1"):
            read("agent.yaml")
        defaults = () if profile == "qa_text_v1" else ("read_file",)
        _resource_selection(files, read, config.get("allowed_tools", defaults))
        if "team.yaml" in files:
            from corsi.harness.jiuwenswarm.team_policy import validate_team

            validate_team(files["team.yaml"].content)
    except yaml.YAMLError as exc:
        raise ValueError("Invalid JiuwenSwarm resource YAML") from exc


def validate_container_resources(root, *, prompt_profile=None, allowed_tools=None):
    if allowed_tools is None:
        allowed_tools = ("read_file",) if prompt_profile == "qa_skill_v1" else ()
    load_agent_resources(root, allowed_tools)
    team = Path(root) / "team.yaml"
    if team.is_file():
        from corsi.harness.jiuwenswarm.team_policy import load_team

        load_team(root)
