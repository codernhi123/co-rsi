# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Scoped read-only FastMCP stdio server for RSI Lab experiment planning.

Exposes only the four read-only planning tools confined to the task workspace:
``read_skill``, ``list_templates``, ``inspect_template``, and ``check_plan``.
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from corsi.lab.tools.rsi_lab_experiment_assistant import validate_plan

SKILLS = ("corsi-experiment", "corsi-adapter")
_CATALOG_INDEX_FIELDS = (
    "path",
    "benchmark",
    "backend",
    "method",
    "frozen_only",
    "optimization_objects",
    "max_attempts",
    "counts",
)
_SKILL_REF_RE = re.compile(r"(?:SKILL\.md|references/[\w./-]+\.md)")
_MAX_SKILL_CHARS = 12000


class PlannerWorkspaceTools:
    """Pure read-only planning tool backend bound to a single task workspace."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()

    def _load_catalog(self) -> dict[str, Any]:
        catalog_path = self.workspace / "catalog.json"
        if catalog_path.is_symlink() or not catalog_path.resolve().is_relative_to(self.workspace):
            raise ValueError("模板清单路径越界")
        if not catalog_path.is_file():
            raise ValueError("缺少模板清单 catalog.json")
        raw = json.loads(catalog_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("模板清单格式无效")
        return raw

    def read_skill(self, skill: str, reference: str = "") -> str:
        """Read a Markdown document from an allowed planning skill in the workspace."""
        if skill not in SKILLS or not isinstance(reference, str):
            raise ValueError("未知技能")
        relative = reference or "SKILL.md"
        if not _SKILL_REF_RE.fullmatch(relative) or ".." in relative:
            raise ValueError("只可读取技能及其 Markdown 参考文档")
        folder = self.workspace / ".agents" / "skills" / skill
        if folder.is_symlink():
            raise ValueError("技能目录不能为符号链接")
        resolved_folder = folder.resolve()
        if not resolved_folder.is_relative_to(self.workspace):
            raise ValueError("技能目录越界")
        target = folder / relative
        if target.is_symlink():
            raise ValueError("技能文档不能为符号链接")
        resolved_target = target.resolve()
        if not resolved_target.is_relative_to(resolved_folder) or not resolved_target.is_file():
            raise ValueError("技能文档不存在")
        with resolved_target.open(encoding="utf-8") as stream:
            return stream.read(_MAX_SKILL_CHARS)

    def list_templates(self) -> dict[str, Any]:
        """Return compact metadata for all templates and methods in catalog.json."""
        catalog = self._load_catalog()
        templates = catalog.get("templates") if isinstance(catalog.get("templates"), list) else []
        methods = catalog.get("methods") if isinstance(catalog.get("methods"), list) else []
        compact = [
            {key: row[key] for key in _CATALOG_INDEX_FIELDS if key in row}
            for row in templates
            if isinstance(row, Mapping)
        ]
        return {"templates": compact, "methods": methods}

    def inspect_template(self, path: str) -> dict[str, Any]:
        """Return full metadata for a single registered template path."""
        catalog = self._load_catalog()
        templates = catalog.get("templates") if isinstance(catalog.get("templates"), list) else []
        for row in templates:
            if isinstance(row, Mapping) and row.get("path") == path:
                return dict(row)
        raise ValueError("找不到指定的任务模板")

    def check_plan(self, plan: dict[str, Any]) -> dict[str, Any]:
        """Validate a candidate plan object against catalog.json and method IDs."""
        catalog = self._load_catalog()
        templates = catalog.get("templates") if isinstance(catalog.get("templates"), list) else []
        methods = catalog.get("methods") if isinstance(catalog.get("methods"), list) else []
        by_path = {
            row["path"]: dict(row)
            for row in templates
            if isinstance(row, Mapping) and isinstance(row.get("path"), str)
        }
        try:
            form, row = validate_plan(plan, by_path, methods, "0" * 32)
        except ValueError as exc:
            return {"valid": False, "error": str(exc)}
        return {"valid": True, "form": form, "template": row.get("path")}


def build_planner_mcp_server(workspace: Path) -> FastMCP:
    """Build the FastMCP server exposing the four read-only planning tools."""
    tools = PlannerWorkspaceTools(workspace)
    server = FastMCP("corsi-lab-planner")
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False)

    @server.tool(
        name="read_skill",
        description="Read SKILL.md or references/*.md from corsi-experiment or corsi-adapter.",
        annotations=read_only,
    )
    def read_skill(skill: str, reference: str = "") -> str:
        return tools.read_skill(skill, reference=reference)

    @server.tool(
        name="list_templates",
        description="List registered experiment templates and methods from workspace catalog.json.",
        annotations=read_only,
    )
    def list_templates() -> dict[str, Any]:
        return tools.list_templates()

    @server.tool(
        name="inspect_template",
        description="Inspect full metadata for a single template path from catalog.json.",
        annotations=read_only,
    )
    def inspect_template(path: str) -> dict[str, Any]:
        return tools.inspect_template(path)

    @server.tool(
        name="check_plan",
        description="Validate a candidate experiment plan JSON object without starting any run.",
        annotations=read_only,
    )
    def check_plan(plan: dict[str, Any]) -> dict[str, Any]:
        return tools.check_plan(plan)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the read-only RSI Lab planning MCP server over stdio.")
    parser.add_argument("--workspace", required=True, type=Path)
    args = parser.parse_args()
    build_planner_mcp_server(args.workspace).run(transport="stdio")


if __name__ == "__main__":
    main()
