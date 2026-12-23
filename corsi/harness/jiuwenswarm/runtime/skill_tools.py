# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate reads against the selected native Skill resources of this Task."""

from hashlib import sha256
from pathlib import Path


def skill_identity(data):
    root = Path(data) / "agent/workspace"
    result = {}
    for path in sorted((root / "skills").rglob("*")):
        if len(path.relative_to(root / "skills").parts) < 2:
            continue  # Native library metadata is not a selected Skill resource.
        if any(p.is_symlink() for p in (path, *path.parents)):
            raise ValueError("Trusted Skill resources cannot contain symbolic links")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = dict(
                path=str(path.resolve(strict=True)), sha256=sha256(path.read_bytes()).hexdigest()
            )
    return result


def checked_skill(manifest, inputs=None):
    expected = skill_identity(manifest["data_dir"])
    if manifest.get("skill_files") != expected:
        raise ValueError("Skill resources differ from frozen Task identity")
    if inputs is None:
        return expected
    if not isinstance(inputs, dict) or not isinstance(inputs.get("file_path"), str):
        raise ValueError("Skill read requires an explicit file_path")
    selected = Path(inputs["file_path"])
    if not selected.is_absolute() or ".." in selected.parts:
        raise ValueError("Skill read requires an advertised absolute path")
    if any(p.is_symlink() for p in (selected, *selected.parents)):
        raise ValueError("Skill read cannot follow symbolic links")
    canonical = str(selected.resolve(strict=True))
    for relative, identity in expected.items():
        if canonical == identity["path"]:
            return dict(identity, relative=relative)
    raise ValueError("Only selected native Skill resources are readable")


def tool_names(tools):
    result = []
    for tool in tools or []:
        if isinstance(tool, dict):
            item = tool.get("function", tool)
            name = item.get("name") if isinstance(item, dict) else None
        else:
            name = getattr(tool, "name", None)
        result.append(name)
    return result
