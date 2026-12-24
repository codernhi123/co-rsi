# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Domain tool surface exposed by the top-level corsi/mcp/ entry shell."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock

from corsi.application.catalog.catalog import get_example, list_examples
from corsi.application.doctor import diagnose
from corsi.application.experiment import prepare_experiment
from corsi.application.plan import build_plan, format_plan_text
from corsi.application.recipe.editable import (
    RecipeHashConflictError,
    read_editable_recipe,
    update_editable_recipe,
    verify_confirmed_recipe_hash,
)
from corsi.contracts.acp import ToolSideEffect
from corsi.mcp.runs import CommandBuilder, ManagedRunRegistry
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
        ToolSideEffect.EXECUTE_RUN,
        "Prepare a staging directory for an experiment, requiring confirmation above smoke thresholds.",
    ),
    ToolSpec(
        "run_start",
        ToolSideEffect.EXECUTE_RUN,
        "Prepare and launch an experiment non-blockingly in the background, returning run_id.",
    ),
    ToolSpec(
        "run_status",
        ToolSideEffect.READ_ONLY,
        "Inspect lifecycle status, exit_code, and redacted log tail for a background MCP run.",
    ),
    ToolSpec(
        "run_stop",
        ToolSideEffect.EXECUTE_RUN,
        "Stop a background MCP run process group cleanly with SIGTERM and SIGKILL escalation.",
    ),
)


class CorsiMcpService:
    """Thin MCP adapter shell over corsi.application and corsi.report."""

    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        smoke_max_attempts: int = 1,
        run_command_builder: CommandBuilder | None = None,
    ) -> None:
        self.workspace_root = workspace_root.resolve() if workspace_root is not None else None
        self.smoke_max_attempts = smoke_max_attempts
        self._runs = ManagedRunRegistry(command_builder=run_command_builder)

    @staticmethod
    def tool_specs() -> tuple[ToolSpec, ...]:
        """Return declarative tool metadata including ToolSideEffect classifications."""
        return _TOOL_SPECS

    def _resolve_path(self, raw_path: str | Path) -> Path:
        candidate = Path(raw_path)
        if not candidate.is_absolute() and self.workspace_root is not None:
            candidate = self.workspace_root / candidate
        resolved = candidate.resolve()
        if self.workspace_root is not None and not resolved.is_relative_to(self.workspace_root):
            raise ValueError(f"Path escapes workspace_root: {raw_path}")
        return resolved

    def _confirmation_reasons(self, plan: Mapping[str, Any]) -> list[str]:
        reasons: list[str] = []
        model_and_budget = plan.get("model_and_budget")
        loop = model_and_budget.get("loop") if isinstance(model_and_budget, Mapping) else None
        max_attempts = loop.get("max_attempts") if isinstance(loop, Mapping) else None
        if isinstance(max_attempts, int) and max_attempts > self.smoke_max_attempts:
            reasons.append(f"loop.max_attempts={max_attempts} exceeds smoke threshold ({self.smoke_max_attempts})")
        scope = plan.get("scope")
        editable = scope.get("editable") if isinstance(scope, Mapping) else None
        if isinstance(editable, list):
            flagged = advisory_high_risk_editable_patterns(editable)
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
        snap = read_editable_recipe(self._resolve_path(path))
        return {"path": str(snap.path), "sha256": snap.sha256, "content": snap.content}

    def recipe_plan(self, path: str) -> dict[str, Any]:
        """Resolve a recipe read-only into the 8-item plan view."""
        resolved = self._resolve_path(path)
        plan = build_plan(resolved)
        return {"plan": plan, "summary_text": format_plan_text(plan)}

    def doctor_check(self, *, config: str | None = None, offline: bool = False) -> dict[str, Any]:
        """Run read-only environment and optional configuration diagnostics."""
        target = str(self._resolve_path(config)) if config else None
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
        return records.page(self._resolve_path(run_dir), stream=stream, cursor=cursor, limit=limit)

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
        resolved = self._resolve_path(path)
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

    def run_prepare(
        self,
        path: str,
        destination: str,
        *,
        confirmed: bool = False,
        confirmed_sha256: str | None = None,
        offline: bool = False,
    ) -> dict[str, Any]:
        """Prepare a staging run directory with threshold confirmation and optional CAS check."""
        resolved_path = self._resolve_path(path)
        resolved_dest = self._resolve_path(destination)
        lock_path = str(resolved_path) + ".lock"
        with FileLock(lock_path, timeout=10.0):
            if confirmed_sha256 is not None:
                try:
                    snap = verify_confirmed_recipe_hash(resolved_path, confirmed_sha256)
                except RecipeHashConflictError as exc:
                    return {
                        "status": "hash_conflict",
                        "path": str(exc.path),
                        "expected_sha256": exc.expected_sha256,
                        "current_sha256": exc.current_sha256,
                    }
            else:
                snap = read_editable_recipe(resolved_path)
            plan = build_plan(resolved_path)
            if plan.get("target_kind") == "workspace":
                raise ValueError(
                    "run_prepare supports agent experiments; prepare workspace recipes via 'corsi prepare --recipe'"
                )
            reasons = self._confirmation_reasons(plan)
            if reasons and not confirmed:
                return {
                    "status": "confirmation_required",
                    "path": str(snap.path),
                    "recipe_sha256": snap.sha256,
                    "reasons": reasons,
                    "plan_summary": format_plan_text(plan),
                    "plan": plan,
                }
            if reasons and confirmed and confirmed_sha256 is None:
                return {
                    "status": "confirmation_required",
                    "path": str(snap.path),
                    "recipe_sha256": snap.sha256,
                    "reasons": [*reasons, "confirmed_sha256 is required when confirming above smoke thresholds"],
                    "plan_summary": format_plan_text(plan),
                    "plan": plan,
                }
            prepared_path = prepare_experiment(resolved_path, resolved_dest, offline=offline)
        return {
            "status": "prepared",
            "recipe_path": str(prepared_path),
            "recipe_sha256": snap.sha256,
        }

    def run_start(
        self,
        path: str,
        destination: str,
        *,
        confirmed: bool = False,
        confirmed_sha256: str | None = None,
        offline: bool = False,
    ) -> dict[str, Any]:
        """Prepare and launch an experiment non-blockingly in a detached process group."""
        prepared = self.run_prepare(
            path,
            destination,
            confirmed=confirmed,
            confirmed_sha256=confirmed_sha256,
            offline=offline,
        )
        if prepared["status"] != "prepared":
            return prepared
        started = self._runs.start(Path(prepared["recipe_path"]), self._resolve_path(destination))
        started["recipe_sha256"] = prepared["recipe_sha256"]
        return started

    def run_status(
        self,
        run_id: str,
        *,
        run_dir: str | None = None,
        tail_bytes: int = 4096,
    ) -> dict[str, Any]:
        """Inspect status and redacted log tail for a managed background run."""
        resolved_dir = self._resolve_path(run_dir) if run_dir is not None else None
        return self._runs.status(run_id, run_dir=resolved_dir, tail_bytes=tail_bytes)

    def run_stop(self, run_id: str, *, run_dir: str | None = None, timeout_sec: float = 5.0) -> dict[str, Any]:
        """Stop a managed background run process group."""
        resolved_dir = self._resolve_path(run_dir) if run_dir is not None else None
        return self._runs.stop(run_id, run_dir=resolved_dir, timeout_sec=timeout_sec)

    def close(self) -> None:
        """Stop any still-running managed background runs."""
        self._runs.close()
