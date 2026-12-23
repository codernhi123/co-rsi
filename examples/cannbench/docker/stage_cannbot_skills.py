"""Assemble the official perf plugin's sibling Skill layout without rewriting it."""

import json
import shutil
from pathlib import Path


def assemble(root):
    root = Path(root)
    plugin = root / "cannbot/plugins-official/ops-perf-optimize"
    target = root / "stages"
    # Real copies preserve upstream ../Skill references: directory symlinks
    # would resolve '..' in the source tree and break cross-repository siblings.
    shutil.copytree(plugin / "skills", target)
    sources = json.loads((plugin / "plugin-sources.json").read_text())
    for relative in sources["skills"]:
        source = root / "skills" / relative
        if not (source / "SKILL.md").is_file():
            raise ValueError(f"Missing official Skill dependency: {relative}")
        shutil.copytree(source, target / source.name)
    for path in target.rglob("*"):
        if not path.is_symlink():
            path.chmod(0o555 if path.is_dir() or path.stat().st_mode & 0o111 else 0o444)
    target.chmod(0o555)


if __name__ == "__main__":
    assemble("/opt/cannbot")
