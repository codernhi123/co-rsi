# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-scoped planning tools. Only validated drafts can be submitted, never executed."""

from __future__ import annotations

import argparse
import http.client
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from corsi.lab.planner_context import RunSection, bound_run_facts, validate_query
from corsi.lab.tools.rsi_lab_experiment_assistant import validate_plan

SKILLS = ("corsi-experiment", "corsi-adapter", "corsi-lab")
LAB_SKILL = Path(__file__).with_name("skills") / "corsi-lab" / "SKILL.md"
Control = Literal["start", "stop", "resume"]
_CATALOG_INDEX_FIELDS = (
    "path",
    "benchmark",
    "backend",
    "method",
    "frozen_only",
    "optimization_objects",
    "execution_mode",
    "max_attempts",
    "counts",
)
_SKILL_REF_RE = re.compile(r"(?:SKILL\.md|references/[\w./-]+\.md)")
_MAX_SKILL_CHARS = 12000


class PlannerWorkspaceTools:
    """Scoped planning tool backend bound to a single task workspace."""

    def __init__(self, workspace: Path, root: Path | None = None, lab_port: int = 0) -> None:
        self.lab_port = lab_port
        self.root = root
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
        if skill == "corsi-lab" and reference in ("", "SKILL.md"):
            return LAB_SKILL.read_text(encoding="utf-8")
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

    def _turn(self, revision: int) -> dict:
        marker = self.workspace / "turn.json"
        if marker.is_symlink() or not marker.is_file():
            raise ValueError("没有可用的会话轮次")
        turn = json.loads(marker.read_text(encoding="utf-8"))
        if type(revision) is not int or turn.get("revision") != revision:
            raise ValueError("会话轮次已过期")
        return turn

    def _inspect(self, path, revision, **fields):
        query = urlencode(dict(root=str(self.root), id=self.workspace.parent.name, revision=revision, **fields))
        connection = http.client.HTTPConnection("127.0.0.1", self.lab_port, timeout=15)
        try:
            connection.request("GET", path + "?" + query)
            response = connection.getresponse()
            if response.status == 200:
                return json.load(response)["facts"]
            raise ValueError("查询失败，请核对当前对话和轮次")
        finally:
            connection.close()

    def check_case(self, revision: int, template: str, execution_mode: str = "") -> dict:
        self._turn(revision)
        self.inspect_template(template)
        if not self.lab_port or not self.root:
            raise ValueError("当前无可用的案例预检服务")
        return self._inspect("/api/assistant/preflight", revision, template=template, execution_mode=execution_mode)

    def inspect_run(self, revision: int, section: RunSection, offset: int = 0) -> dict:
        """Read the binding from Lab, never from model arguments."""
        validate_query(section, offset)
        if not self._turn(revision).get("readonly") or not self.root:
            raise ValueError("当前会话未关联实验")
        if self.lab_port:
            # Only the Lab process owns the active host process and pipeline registries.
            return self._inspect("/api/experiment-assistant/inspect", revision, section=section, offset=offset)
        from corsi.lab.server import load_api

        core = load_api().load_core()
        directory = self.workspace.parent
        parent = core.lab_state_dir(self.root) / "experiment-assistant"
        if directory.parent != parent.resolve() or not re.fullmatch("[a-f0-9]{32}", directory.name):
            raise ValueError("会话目录不匹配")
        assistant = load_api().load_experiment_assistant()
        return bound_run_facts(assistant, core, self.root, directory.name, revision, section, offset)

    def propose_control(self, revision: int, action: Control) -> dict:
        turn = self._turn(revision)
        if action not in turn.get("actions", []):
            raise ValueError("当前状态不支持该操作")
        with (self.workspace / f"proposal-v{revision}.json").open("x", encoding="utf-8") as stream:
            json.dump({"action": action, "revision": revision}, stream)
        return {"pending_confirmation": action, "executed": False}

    def submit_plan(self, revision: int, plan: dict[str, Any]) -> dict[str, Any]:
        """Accept one validated candidate for the current writable turn only."""
        if self._turn(revision).get("readonly") is not False:
            raise ValueError("当前实验只允许查询")
        content = json.dumps(plan, ensure_ascii=False)
        if len(content.encode()) > 32768:
            raise ValueError("方案超过 32 KiB")
        checked = self.check_plan(plan)
        if not checked["valid"]:
            return checked
        target = self.workspace / ("plan.json" if revision == 1 else f"plan-v{revision}.json")
        with target.open("x", encoding="utf-8") as stream:
            stream.write(content)
        return {"submitted": True, "revision": revision}


def build_planner_mcp_server(workspace: Path, root: Path | None = None, lab_port: int = 0) -> FastMCP:
    """Build the FastMCP server exposing planning tools."""
    tools = PlannerWorkspaceTools(workspace, root, lab_port)
    server = FastMCP("corsi-lab-planner")
    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False)

    @server.tool(
        name="read_skill",
        description="Read SKILL.md or references/*.md from corsi-lab, corsi-experiment or corsi-adapter.",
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

    @server.tool(description="Check registered case dependencies without installing.", annotations=read_only)
    def check_case(revision: int, template: str, execution_mode: str = "") -> dict:
        return tools.check_case(revision, template, execution_mode)

    @server.tool(
        name="check_plan",
        description="Validate a candidate experiment plan JSON object without starting any run.",
        annotations=read_only,
    )
    def check_plan(plan: dict[str, Any]) -> dict[str, Any]:
        return tools.check_plan(plan)

    @server.tool(
        description="Validate and submit the draft for this revision to Lab for user review. Never runs it.",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False),
    )
    def submit_plan(revision: int, plan: dict[str, Any]) -> dict[str, Any]:
        return tools.submit_plan(revision, plan)

    @server.tool(
        description=(
            "Read the bound experiment. status, metrics, logs and config are summaries. "
            "For attempts, evaluations, batches, versions, calls and events, use zero-based offset "
            "in archive order and follow page.next_offset until null."
        ),
        annotations=read_only,
    )
    def inspect_run(revision: int, section: RunSection = "status", offset: int = 0) -> dict:
        return tools.inspect_run(revision, section, offset)

    @server.tool(
        description="Propose an action for explicit user confirmation in Lab. Does not execute it.",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False),
    )
    def propose_control(revision: int, action: Control) -> dict:
        return tools.propose_control(revision, action)

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the RSI Lab planning MCP server over stdio.")
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--lab-port", type=int, default=0)
    args = parser.parse_args()
    build_planner_mcp_server(args.workspace, args.root, args.lab_port).run(transport="stdio")


if __name__ == "__main__":
    main()
