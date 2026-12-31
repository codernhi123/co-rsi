# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Domain tool surface exposed by the top-level corsi/mcp/ entry shell."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from corsi.application.assistant_recipes import propose_recipe, recipe_request, review_recipe
from corsi.application.assistant_store import corsi_home, legacy_host_archive, run_directory, run_parent
from corsi.application.catalog.catalog import get_example, list_examples
from corsi.application.doctor import diagnose
from corsi.application.plan import format_plan_text, preview_plan_isolated, review_sections
from corsi.application.recipe.composition import read_document
from corsi.application.recipe.editable import (
    RecipeHashConflictError,
    read_editable_recipe,
    update_editable_recipe,
    verify_confirmed_recipe_hash,
)
from corsi.contracts.acp import ToolSideEffect
from corsi.mcp.runs import legacy_status, log_tail
from corsi.report import records
from corsi.substrate.storage.scope_guard import advisory_high_risk_editable_patterns


@dataclass(frozen=True)
class ToolSpec:
    """Declarative metadata for a single MCP tool exposed by corsi-mcp."""

    name: str
    side_effect: ToolSideEffect
    description: str


_TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("catalog_list_examples", ToolSideEffect.READ_ONLY, "List official CO-RSI examples from catalog.yaml."),
    ToolSpec("catalog_get_example", ToolSideEffect.READ_ONLY, "Read metadata for a single official example."),
    ToolSpec("recipe_read", ToolSideEffect.READ_ONLY, "Read an unfrozen recipe YAML file and its current sha256."),
    ToolSpec("recipe_plan", ToolSideEffect.READ_ONLY, "Build a read-only 8-item execution plan for a recipe."),
    ToolSpec("doctor_check", ToolSideEffect.READ_ONLY, "Run read-only environment and optional config diagnostics."),
    ToolSpec("report_read_records", ToolSideEffect.READ_ONLY, "Read paginated archive or observation records."),
    ToolSpec(
        "recipe_patch",
        ToolSideEffect.WRITE_CONFIG,
        "Conditionally update an unfrozen recipe YAML file with expected_sha256 CAS.",
    ),
    ToolSpec(
        "run_prepare",
        ToolSideEffect.READ_ONLY,
        "Preview the plan and risks only. Preparation runs after human approval in standalone Lab.",
    ),
    ToolSpec(
        "run_start",
        ToolSideEffect.WRITE_CONFIG,
        "Propose a run in local_runs/<name>. Return a pending Lab card and run_id, never execute.",
    ),
    ToolSpec(
        "run_status",
        ToolSideEffect.READ_ONLY,
        "Inspect lifecycle status, exit_code, and redacted log tail for a background MCP run.",
    ),
    ToolSpec(
        "run_stop",
        ToolSideEffect.WRITE_CONFIG,
        "Request a human-approved stop of a run proposed by this MCP project.",
    ),
    ToolSpec("run_resume", ToolSideEffect.WRITE_CONFIG, "Request a human-approved resume in the original Lab project."),
)


class CorsiMcpService:
    """Thin MCP adapter shell over corsi.application and corsi.report."""

    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        smoke_max_attempts: int = 1,
    ) -> None:
        self.workspace_root = (workspace_root or Path.cwd()).resolve()
        self.smoke_max_attempts = smoke_max_attempts

    @staticmethod
    def tool_specs() -> tuple[ToolSpec, ...]:
        """Return declarative tool metadata including ToolSideEffect classifications."""
        return _TOOL_SPECS

    def _resolve_path(self, raw_path: str | Path) -> Path:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = self.workspace_root / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.workspace_root):
            raise ValueError(f"Path escapes workspace_root: {raw_path}")
        return resolved

    @staticmethod
    def _reject_symlink_below(base: Path, candidate: Path) -> None:
        if base.is_symlink():
            raise ValueError(f"Managed directory cannot be a symlink: {base}")
        if not candidate.is_relative_to(base):
            return
        current = base
        for part in candidate.relative_to(base).parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"Symlink path is not allowed under managed directory: {candidate}")

    def _resolve_records_path(self, raw_path: str | Path) -> Path:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            parts = candidate.parts
            if len(parts) >= 2 and parts[0] == "local_runs" and parts[1] not in (".", ".."):
                local_parent = self.workspace_root / "local_runs"
                entry = local_parent / parts[1]
                direct = self.workspace_root / candidate
                has_symlink = any(p.is_symlink() for p in (direct, local_parent, entry))
                if not direct.exists() and not has_symlink:
                    mapped = run_directory(self.workspace_root, parts[1])
                    if len(parts) > 2:
                        mapped = mapped.joinpath(*parts[2:])
                    candidate = mapped
                else:
                    candidate = direct
            else:
                candidate = self.workspace_root / candidate
        norm = Path(os.path.normpath(str(candidate)))
        parent_resolved = norm.parent.resolve() / norm.name
        resolved = candidate.resolve()
        home = corsi_home(create=False)
        if resolved.is_relative_to(home / "config") or norm.is_relative_to(home / "config"):
            raise ValueError(f"Path escapes allowed run directories: {raw_path}")
        parent_runs = run_parent(self.workspace_root)
        local_runs = self.workspace_root / "local_runs"
        hosts_root = home / "runs" / ".hosts"
        if resolved.is_relative_to(hosts_root) or norm.is_relative_to(hosts_root):
            own_legacy = legacy_host_archive(self.workspace_root)
            if not (own_legacy.is_dir() and not own_legacy.is_symlink() and resolved.is_relative_to(own_legacy)):
                raise ValueError(f"Path escapes allowed run directories: {raw_path}")
            self._reject_symlink_below(own_legacy, norm)
            self._reject_symlink_below(own_legacy, parent_resolved)
            return resolved
        for managed in (parent_runs, local_runs):
            if norm.is_relative_to(managed):
                self._reject_symlink_below(managed, norm)
            elif parent_resolved.is_relative_to(managed):
                self._reject_symlink_below(managed, parent_resolved)
        allowed = [self.workspace_root, parent_runs]
        if any(resolved.is_relative_to(base) for base in allowed):
            for managed in (parent_runs, local_runs):
                if resolved.is_relative_to(managed):
                    if managed.is_symlink():
                        raise ValueError(f"Managed directory cannot be a symlink: {managed}")
                    self._reject_symlink_below(managed, resolved)
            return resolved
        raise ValueError(f"Path escapes allowed run directories: {raw_path}")

    def _recipe(self, path):
        resolved = self._resolve_path(path)
        home = corsi_home(create=False)
        managed = (self.workspace_root / "local_runs", home / "config", home / "runs")
        if any(resolved.is_relative_to(folder) for folder in managed):
            raise ValueError("不能通过配方工具访问受管目录")
        if resolved.suffix.lower() not in (".yaml", ".yml") or not resolved.is_file():
            raise ValueError("请选择项目中的未冻结 YAML 配置")
        return resolved

    def _name(self, destination):
        target = self._resolve_path(destination)
        if target.parent not in (self.workspace_root, self.workspace_root / "local_runs"):
            raise ValueError("请使用实验名或 local_runs/<name>")
        return target.name

    def _warnings(self, sections):
        reasons = []
        attempts = sections["model_and_budget"]["max_attempts"]
        if isinstance(attempts, int) and attempts > self.smoke_max_attempts:
            reasons.append(f"loop.max_attempts={attempts} exceeds smoke threshold ({self.smoke_max_attempts})")
        flagged = advisory_high_risk_editable_patterns(sections["scope"]["editable"] or [])
        if flagged:
            reasons.append(f"High-risk or broad editable scope patterns: {', '.join(flagged)}")
        return reasons

    @staticmethod
    def catalog_list_examples(
        *,
        distribution: str | None = None,
        maturity: str | None = None,
    ) -> dict[str, Any]:
        """List official CO-RSI examples."""
        items = list_examples(distribution=distribution, maturity=maturity)
        return {"examples": items, "count": len(items)}

    @staticmethod
    def catalog_get_example(name: str) -> dict[str, Any]:
        """Return metadata for a single official example."""
        return get_example(name)

    def recipe_read(self, path: str) -> dict[str, Any]:
        """Read an unfrozen recipe YAML file and its current SHA-256 digest."""
        snap = read_editable_recipe(self._recipe(path))
        read_document(snap.path, content=snap.content.encode("utf-8"))
        return {"path": str(snap.path), "sha256": snap.sha256, "content": snap.content}

    def recipe_plan(self, path: str) -> dict[str, Any]:
        """Resolve a recipe read-only into the 8-item plan view."""
        snapshot = read_editable_recipe(self._recipe(path))
        content = snapshot.content.encode("utf-8")
        read_document(snapshot.path, content=content)
        preview = preview_plan_isolated(snapshot.path, content=content)
        plan = preview["plan"]
        return {
            "plan": review_sections(plan),
            "summary_text": format_plan_text(plan),
            "config_sha256": preview["config_sha256"],
            "warnings": preview["warnings"],
        }

    def doctor_check(self, *, config: str | None = None, offline: bool = False) -> dict[str, Any]:
        """Run read-only environment and optional configuration diagnostics."""
        target = str(self._recipe(config)) if config else None
        return diagnose(config=target, offline=offline)

    def report_read_records(
        self,
        run_dir: str,
        *,
        stream: str = "archive",
        cursor: dict[str, Any] | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Read paginated committed archive or observation records from a run directory."""
        return records.page(self._resolve_records_path(run_dir), stream=stream, cursor=cursor, limit=limit)

    def recipe_patch(
        self,
        path: str,
        *,
        expected_sha256: str,
        content: str | None = None,
        patch: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> dict[str, Any]:
        """Conditionally update an unfrozen recipe YAML file under CAS protection."""
        resolved = self._recipe(path)
        try:
            snap = update_editable_recipe(
                resolved,
                expected_sha256=expected_sha256,
                content=content,
                patch=patch,
                validate=validate,
            )
        except RecipeHashConflictError as exc:
            return {
                "status": "hash_conflict",
                "path": str(exc.path),
                "expected_sha256": exc.expected_sha256,
                "current_sha256": exc.current_sha256,
            }
        return {"status": "updated", "path": str(snap.path), "sha256": snap.sha256, "content": snap.content}

    def _request(self, path, destination, expected_sha256, offline, *, propose):
        source = self._recipe(path)
        name = self._name(destination)
        try:
            snapshot = (
                verify_confirmed_recipe_hash(source, expected_sha256)
                if expected_sha256 is not None
                else read_editable_recipe(source)
            )
        except RecipeHashConflictError as error:
            return dict(
                status="hash_conflict", expected_sha256=error.expected_sha256, current_sha256=error.current_sha256
            )
        if propose:
            return propose_recipe(self.workspace_root, snapshot, name, offline)
        review = review_recipe(snapshot)
        return dict(
            status="preview",
            recipe_sha256=snapshot.sha256,
            destination=str(run_directory(self.workspace_root, name)),
            reasons=self._warnings(review["sections"]),
            plan_summary=review["text"],
            plan=review["sections"],
            requires_approval=True,
            offline=offline,
        )

    def run_prepare(self, path: str, destination: str, *, expected_sha256=None, offline=False):
        """Read-only preflight, including for runs under the former smoke threshold."""
        return self._request(path, destination, expected_sha256, offline, propose=False)

    def run_start(self, path: str, destination: str, *, expected_sha256=None, offline=False):
        """Offer a persistent Lab review. No command, process handle or approval flag is accepted."""
        return self._request(path, destination, expected_sha256, offline, propose=True)

    def _receipt_path(self, raw):
        if not raw:
            return None
        path = Path(raw)
        # An official or legacy host receipt can point outside the draft workspace.
        # recipe_request checks the exact directory and thread before allowing any reads.
        if path.is_absolute():
            if path.parent == run_parent(self.workspace_root):
                if path.resolve() != path:
                    raise ValueError("运行目录不能为符号链接")
                return path
            hosts_root = corsi_home(create=False) / "runs" / ".hosts"
            if path.parent.is_relative_to(hosts_root):
                legacy = legacy_host_archive(self.workspace_root)
                if path.parent == legacy and legacy.is_dir() and not legacy.is_symlink():
                    if path.resolve() != path:
                        raise ValueError("运行目录不能为符号链接")
                    return path
                raise ValueError("运行目录不在当前项目归档中")
        resolved = self._resolve_path(raw)
        if resolved.parent == self.workspace_root / "local_runs":
            return run_directory(self.workspace_root, resolved.name)
        return resolved

    def run_status(self, run_id: str, *, run_dir: str | None = None, tail_bytes: int = 4096):
        """Read project-scoped proposal and job receipts, or an explicitly located legacy receipt."""
        directory = self._receipt_path(run_dir)
        if directory and directory.is_relative_to(self.workspace_root) and (directory / "mcp-run.json").is_file():
            return legacy_status(directory, run_id, tail_bytes)
        result = recipe_request(self.workspace_root, run_id, run_dir=directory)
        if "exit_code" in result:
            run = Path(result["destination"])
            result["log_tail"] = log_tail(run, "logs/lab-run.log", tail_bytes)
        return result

    def run_stop(self, run_id: str, *, run_dir: str | None = None):
        """Request a stop without signalling any process."""
        directory = self._receipt_path(run_dir)
        return recipe_request(self.workspace_root, run_id, run_dir=directory, action="run_stop")

    def run_resume(self, run_id: str, *, run_dir: str | None = None):
        """Request a resume without starting any process."""
        directory = self._receipt_path(run_dir)
        return recipe_request(self.workspace_root, run_id, run_dir=directory, action="run_resume")

    @staticmethod
    def close() -> None:
        """No process lifecycle is owned by this transport."""
