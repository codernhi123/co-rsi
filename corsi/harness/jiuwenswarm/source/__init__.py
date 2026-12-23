# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit source Target for the pinned JiuwenSwarm Process CLI entry."""

import shutil
from functools import cache
from pathlib import Path

from corsi.harness.jiuwenswarm import (
    SWEBENCH_RESOURCE_PROFILE,
    _seed_skills,
)
from corsi.harness.jiuwenswarm import normalize_options as normalize_fixed
from corsi.harness.project_source import materialize_project, project_files, snapshot_source_root
from corsi.harness.source_artifact import artifact_mounts, source_options

ARTIFACT = Path("/opt/corsi-source/jiuwenswarm-runtime.tar.gz")
BEHAVIOR_LAYOUT = "harness-behavior"
TREE_LAYOUT = "harness-subtrees"
NATIVE_LAYOUTS = {
    "native-normal": ("normal", "sources/jiuwenswarm/jiuwenswarm/agents/harness/minimal/prompt.py"),
    "native-code": ("code", "sources/jiuwenswarm/jiuwenswarm/agents/harness/code/prompt/code_prompt_builder.py"),
}
SWEBENCH_SOURCE_PROFILE = "swebench_source"
SWEBENCH_SKILL = "skills/repository_repair/SKILL.md"


@cache
def _resource_manifest(filename):
    from corsi.harness.components import read_yaml, rules

    manifest = Path(__file__).with_name(filename)
    return {kind: tuple(paths) for kind, paths in rules(read_yaml(manifest.read_bytes())).items()}


def _source_rules():
    return _resource_manifest("layouts.yaml")["code"]


CORE_FILE, IO_FILE = _source_rules()[:2]
(SYSTEM_PROMPT,) = _resource_manifest("layouts.yaml")["prompt"]
SOURCE_ROOT = Path(*Path(CORE_FILE).parts[:2])


def subtree_exclusions():
    """Return the Harness rules that remain fixed inside its broader subtrees."""
    return _resource_manifest("exclusions.yaml")["code"]


def declared_behavior_sources():
    """Read the exact upstream paths supported by the original behavior layout."""
    return tuple(path for path in _source_rules() if not path.endswith("/**"))


def subtree_layout(identity):
    layout = identity.get("source_layout")
    return layout if isinstance(layout, dict) and layout.get("name") == TREE_LAYOUT else None


def subtree_guard(layout):
    from corsi.contracts.models import ScopeSpec
    from corsi.substrate.storage.scope_guard import ScopeGuard

    return ScopeGuard(ScopeSpec(layout["include"], [], layout["exclude"]))


def _python_source(path, guard):
    return (
        isinstance(path, str)
        and path.endswith(".py")
        and "*" not in path
        and "__pycache__" not in path.split("/")
        and guard.resolve(path) == "editable"
    )


def resource_components(profile="text", *, source_identity=None):
    if profile not in ("text", "joint", SWEBENCH_SOURCE_PROFILE):
        raise ValueError("Unknown JiuwenSwarm source resource profile")
    layout = (source_identity or {}).get("source_layout")
    if layout == TREE_LAYOUT:
        code = _source_rules()
    elif subtree_layout(source_identity or {}) is not None:
        source_paths(source_identity)
        code = layout["include"]
    elif isinstance(layout, dict) or layout in (BEHAVIOR_LAYOUT, *NATIVE_LAYOUTS):
        code = source_paths(source_identity)
    else:
        code = (CORE_FILE, IO_FILE)
    result = {"code": list(code)}
    if profile == "joint":
        manifest = _resource_manifest("layouts.yaml")
        result.update(prompt=list(manifest["prompt"]), skill=list(manifest["skill"]))
    elif profile == SWEBENCH_SOURCE_PROFILE:
        result.update(prompt=[SYSTEM_PROMPT], skill=[SWEBENCH_SKILL])
    return result


def validate_experiment_profile(profile, task_kind, scope, *, strategy=None):
    """Check that source evolution edits the resources staged by the selected profile."""
    if profile == SWEBENCH_SOURCE_PROFILE and task_kind != "repository_patch":
        raise ValueError("The swebench_source JiuwenSwarm profile requires a repository patch Benchmark")
    if profile != SWEBENCH_SOURCE_PROFILE or scope is None:
        return
    if not isinstance(scope, dict):
        raise ValueError("SWE-bench source evolution requires a scope mapping")
    editable = scope.get("editable")
    readonly = scope.get("readonly", [])
    joint = strategy == "ahe" and editable == ["code", "prompt", "skill"] and readonly == []
    code_only = (
        editable == ["code"]
        and isinstance(readonly, list)
        and all(component in readonly for component in ("prompt", "skill"))
    )
    component_scopes = (
        (["code", "prompt", "skill"], []),
        (["prompt", "skill"], ["code"]),
    )
    valid_editable = isinstance(editable, list) and all(isinstance(name, str) for name in editable)
    if strategy == "component_rca" and valid_editable and (sorted(editable), readonly) in component_scopes:
        return
    if not (joint or code_only) or not scope.get("modules"):
        raise ValueError("SWE-bench source evolution requires explicit modules for code or joint AHE resources")


def validate_experiment_instruction(profile, instruction):
    if profile != SWEBENCH_SOURCE_PROFILE and instruction:
        raise ValueError("JiuwenSwarm source Target keeps its fixed system prompt; use system_prompt: ''")


def experiment_resource_profile(policy):
    """Infer new Experiment staging before its choice is frozen in a Recipe.

    Source-only Recipes never call this function. Explicit historical profiles
    also retain their selection rather than being reinterpreted on resume.
    """
    from corsi.harness.components import component_for

    if not isinstance(policy, dict):
        return "text"
    modules = policy.get("modules", {})
    if not isinstance(modules, dict):
        raise ValueError("scope.modules must be a mapping")
    declarations = resource_components("joint")
    for paths in modules.values():
        if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
            raise ValueError("scope.modules must contain lists of resource paths")
        if any(component_for(path, declarations) in ("prompt", "skill") for path in paths):
            return "joint"
    for item in policy.get("editable", []):
        if item in ("prompt", "skill") or (isinstance(item, str) and item.startswith(("prompts/", "skills/"))):
            return "joint"
    readonly = policy.get("readonly", [])
    if isinstance(readonly, list) and any(
        name in ("prompt", "skill") or (isinstance(name, str) and name.startswith(("prompts/", "skills/")))
        for name in readonly
    ):
        return "joint"
    return "text"


def source_paths(identity):
    """Return the candidate paths, using frozen identities without expanding them."""
    layout = identity.get("source_layout", "entry")
    if isinstance(layout, str) and layout in NATIVE_LAYOUTS:
        return (NATIVE_LAYOUTS[layout][1],)
    if layout == "entry":
        return (CORE_FILE,)
    if layout == "process-cli":
        return (CORE_FILE, IO_FILE)
    if layout == BEHAVIOR_LAYOUT:
        return declared_behavior_sources()
    if subtree_layout(identity) is not None:
        from corsi.harness.components import rules

        if set(layout) != {"name", "include", "exclude", "paths"}:
            raise ValueError("Invalid frozen JiuwenSwarm subtree layout")
        include = rules({"code": layout["include"]})["code"]
        exclude = layout["exclude"]
        paths = layout["paths"]
        if not isinstance(exclude, list) or not isinstance(paths, list):
            raise ValueError("Invalid frozen JiuwenSwarm subtree paths")
        guard = subtree_guard(layout)
        if not set(include) <= set(_source_rules()) or not set(subtree_exclusions()) <= set(exclude):
            raise ValueError("Frozen JiuwenSwarm subtree layout exceeds the Harness declaration")
        if (
            any(not isinstance(path, str) or not _python_source(path, guard) for path in paths)
            or len(paths) != len(set(paths))
            or not {CORE_FILE, IO_FILE} <= set(paths)
        ):
            raise ValueError("Invalid frozen JiuwenSwarm subtree paths")
        return tuple(paths)
    if isinstance(layout, dict) and set(layout) == {"name", "paths"}:
        from corsi.contracts.models import validate_relative_path

        paths = layout["paths"]
        invalid_layout = "Invalid frozen JiuwenSwarm source layout"
        if layout["name"] != BEHAVIOR_LAYOUT or not isinstance(paths, list):
            raise ValueError(invalid_layout)
        if any(not isinstance(path, str) for path in paths):
            raise ValueError(invalid_layout)
        path_set = set(paths)
        if len(paths) != len(path_set) or not {CORE_FILE, IO_FILE} <= path_set:
            raise ValueError(invalid_layout)
        for path in paths:
            validate_relative_path(path)
            if "*" in path or not path.endswith(".py"):
                raise ValueError(f"Invalid frozen JiuwenSwarm source path: {path}")
        if not path_set <= set(declared_behavior_sources()):
            raise ValueError("Frozen JiuwenSwarm source layout exceeds the Harness declaration")
        return tuple(paths)
    raise ValueError("Unknown JiuwenSwarm source layout")


def load_environment(directory):
    from .build import load_environment as load

    return load(directory)


def normalize_options(config, *, base_dir=None):
    config = dict(config)
    resources = config.pop("source_resources", "text")
    resource_components(resources)
    if resources == "joint":
        if config.get("prompt_profile", "qa_skill_v1") != "qa_skill_v1":
            raise ValueError("Joint JiuwenSwarm resources require qa_skill_v1")
        config["prompt_profile"] = "qa_skill_v1"
    elif resources == SWEBENCH_SOURCE_PROFILE and config.get("prompt_profile", "native") != "native":
        raise ValueError("SWE-bench source resources require the native prompt profile")
    frozen = config.get("source_build_identity")
    explicit_layout = "source_layout" in config or (isinstance(frozen, dict) and "source_layout" in frozen)
    previous_layout = frozen.get("source_layout", "entry") if isinstance(frozen, dict) else "entry"
    layout = config.pop("source_layout", previous_layout)
    if isinstance(layout, str) and layout in NATIVE_LAYOUTS:
        mode, _ = NATIVE_LAYOUTS[layout]
        if resources != "text" or config.get("prompt_profile", "native") != "native":
            raise ValueError("Native Jiuwen layouts require source-only resources and the native profile")
        transport = config.setdefault("workspace_transport", "agentos")
        if transport != "agentos" or config.setdefault("workspace_mode", mode) != mode:
            raise ValueError("Native Jiuwen layout and AgentOS workspace mode disagree")
    elif resources != SWEBENCH_SOURCE_PROFILE and {"workspace_mode", "workspace_transport"}.intersection(config):
        raise ValueError("Jiuwen workspace options require swebench_source resources or a native layout")
    if layout == BEHAVIOR_LAYOUT:
        layout = (
            previous_layout
            if isinstance(previous_layout, dict) and previous_layout.get("name") == BEHAVIOR_LAYOUT
            else {"name": BEHAVIOR_LAYOUT, "paths": list(declared_behavior_sources())}
        )
    elif layout == TREE_LAYOUT and subtree_layout({"source_layout": previous_layout}) is not None:
        layout = previous_layout
    elif isinstance(layout, dict) and layout != previous_layout:
        raise ValueError("Experiment source_layout must name a registered JiuwenSwarm layout")
    if layout != TREE_LAYOUT:
        source_paths(dict(source_layout=layout))
    if "allowed_tools" in config:
        raise ValueError("JiuwenSwarm source Target keeps its fixed peripheral tool selection")

    def environment_for_image(directory):
        identity = dict(load_environment(directory), task_image=config.get("container_image"))
        if layout == TREE_LAYOUT:
            from .build import baseline_files

            captured = dict(name=TREE_LAYOUT, include=list(_source_rules()), exclude=list(subtree_exclusions()))
            guard = subtree_guard(captured)
            captured["paths"] = sorted(
                path for path in baseline_files(directory, identity) if _python_source(path, guard)
            )
            identity["source_layout"] = captured
            source_paths(identity)
        elif explicit_layout:
            identity["source_layout"] = layout
        captured = subtree_layout(identity)
        if captured is not None and layout != TREE_LAYOUT:
            from .build import baseline_files

            guard = subtree_guard(captured)
            initial = {path for path in baseline_files(directory, identity) if _python_source(path, guard)}
            if initial != set(source_paths(identity)):
                raise ValueError("Frozen JiuwenSwarm subtree paths differ from the source baseline")
        return identity

    source = source_options(config, base_dir, backend="jiuwenswarm-source", load_environment=environment_for_image)
    result = normalize_fixed(config, base_dir=base_dir)
    if not result.get("container_image"):
        raise ValueError("JiuwenSwarm source Target requires a Broker Task image")
    if resources != "text":
        result["source_resources"] = resources
    return dict(result, **source)


def execution_options(config):
    from corsi.harness.harness_options import native_options

    fixed = dict(config, backend="jiuwenswarm")
    result = native_options(fixed)
    for key in ("source_dir", "python_executable"):
        result.pop(key, None)
    if "source_resources" in config:
        result["source_resources"] = config["source_resources"]
    return dict(
        result, source_environment=config["source_environment"], source_build_identity=config["source_build_identity"]
    )


def materialize_benchmark(destination, *, source_environment, source_build_identity=None, profile="text"):
    from corsi.harness.components import backend_rules, freeze_declaration
    from corsi.harness.jiuwenswarm import materialize_benchmark as materialize_peripherals
    from corsi.harness.registry import harness

    identity = load_environment(source_environment)
    if source_build_identity and "source_layout" in source_build_identity:
        root = Path(destination)
        root.mkdir(parents=True, exist_ok=False)
        if profile != "text":
            from corsi.harness.jiuwenswarm import SEED

            prompt = root / SYSTEM_PROMPT
            prompt.parent.mkdir()
            shutil.copyfile(SEED / SYSTEM_PROMPT, prompt)
        if profile == SWEBENCH_SOURCE_PROFILE:
            shutil.copytree(_seed_skills(SWEBENCH_RESOURCE_PROFILE), root / "skills")
        for relative in source_paths(source_build_identity):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(source_environment) / "upstream" / relative, target)
        return root
    destination = materialize_peripherals(destination, profile="resources")
    from .build import baseline_files

    prefix = "sources/jiuwenswarm/"
    paths = baseline_files(source_environment, identity)
    materialize_project(
        destination,
        Path(source_environment) / "upstream" / prefix,
        "jiuwenswarm",
        (path.removeprefix(prefix) for path in paths),
    )
    freeze_declaration(destination, backend_rules(harness("jiuwenswarm-source")))
    return destination


def candidate_source_paths(files, identity, resources):
    """Select the exact managed source members, rejecting foreign candidate files."""
    from corsi.harness.components import component_for

    files = set(files)
    paths = set(source_paths(identity))
    declarations = resource_components(resources, source_identity=identity)
    layout = subtree_layout(identity)
    required = paths
    if layout is not None:
        guard = subtree_guard(layout)
        paths = {path for path in files if _python_source(path, guard)}
        required = {CORE_FILE, IO_FILE}
    extra = files - paths - {"components.yaml"}
    if not required <= files or any(
        resources not in ("joint", SWEBENCH_SOURCE_PROFILE)
        or component_for(path, declarations) not in ("prompt", "skill")
        for path in extra
    ):
        raise ValueError("JiuwenSwarm source snapshot differs from its declared layout")
    return paths, required


def validate_candidate(files, config):
    from corsi.harness.jiuwenswarm.runner import validate_candidate as validate_peripherals

    identity = config.get("source_build_identity", {})
    resources = config.get("source_resources", "text")
    if "source_layout" in identity:
        paths, required = candidate_source_paths(files, identity, resources)
        for path in paths:
            body = files[path].content.decode("utf-8")
            if path in required and not body.strip():
                raise ValueError(f"JiuwenSwarm source must be nonempty: {path}")
        if resources != "text":
            peripherals = {path: files[path] for path in files if path not in paths}
            if SYSTEM_PROMPT not in peripherals or (
                resources == SWEBENCH_SOURCE_PROFILE and SWEBENCH_SKILL not in peripherals
            ):
                raise ValueError("JiuwenSwarm source snapshot lacks its required prompt or Skill")
            from corsi.harness.jiuwenswarm.runner import _resource_selection

            _resource_selection(peripherals, lambda path: peripherals.get(path).content, ("read_file",))
        return
    project = project_files(files, "jiuwenswarm")
    source_prefix = snapshot_source_root(files, "jiuwenswarm") + "/"
    if project:
        entry = CORE_FILE.removeprefix("sources/jiuwenswarm/")
        if entry not in project:
            raise ValueError("JiuwenSwarm project has no Process CLI entry")
        peripherals = {name: state for name, state in files.items() if not name.startswith(source_prefix)}
    else:
        if CORE_FILE not in files:
            raise ValueError("JiuwenSwarm source snapshot requires its declared Process CLI entry")
        if not files[CORE_FILE].content.decode("utf-8").strip():
            raise ValueError("JiuwenSwarm Process CLI source must be nonempty UTF-8")
        peripherals = {name: state for name, state in files.items() if name != CORE_FILE}
    if set(peripherals) - {"components.yaml"}:
        from corsi.contracts.models import ScopeSpec
        from corsi.substrate.storage.scope_guard import ScopeGuard

        allowed = ScopeGuard(
            ScopeSpec(["prompts/**", "skills/**", "agent.yaml", "config/config.yaml", "components.yaml"])
        )
        if any(allowed.resolve(name) != "editable" for name in peripherals):
            raise ValueError("Unsupported JiuwenSwarm source peripheral resource")
        validate_peripherals(peripherals, config)


def task_mounts(descriptor):
    return artifact_mounts(
        descriptor, environment="CORSI_JIUWENSWARM_SOURCE_ARTIFACTS", target=ARTIFACT, label="JiuwenSwarm"
    )


def task_tools(root, prompt_profile):
    if prompt_profile == "qa_skill_v1" or (
        prompt_profile in (None, "native") and (Path(root) / "agent.yaml").is_file()
    ):
        return ("read_file",)
    return ()


def validate_container_resources(root, *, prompt_profile=None, allowed_tools=None):
    from corsi.harness.jiuwenswarm.runner import load_agent_resources

    if allowed_tools is None:
        allowed_tools = task_tools(root, prompt_profile)
    load_agent_resources(root, allowed_tools)
