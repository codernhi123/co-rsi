# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""FilterOperator screening Wallace RSI LiteAgent candidate packages before evaluation."""

from __future__ import annotations

from corsi.algorithm.wallace.checks import package_checks
from corsi.algorithm.wallace.surfaces import LAYOUTS, SURFACE_NAMES, SurfaceError, read_surfaces
from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision
from corsi.substrate.configuration import ConfigurationError, fields
from corsi.substrate.storage.scope_guard import ScopeGuard

POLICIES = ("declarative", "code")


def normalize_guard_options(config):
    result = fields(config, dict(package_root="", resource_policy="code", layout="auto", role="candidate"))
    if result.get("resource_policy") not in POLICIES:
        raise ConfigurationError("resource_policy", f"Expected one of {', '.join(POLICIES)}")
    if result.get("layout") not in LAYOUTS:
        raise ConfigurationError("layout", f"Expected one of {', '.join(LAYOUTS)}")
    if not str(result.get("role") or "").strip():
        raise ConfigurationError("role", "Expected a nonempty role name")
    return result


class WallacePackageGuard(FilterOperator):
    """Screen a Wallace RSI LiteAgent candidate package before formal Train evaluation."""

    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return normalize_guard_options(config)

    def __init__(
        self,
        package_root: str = "",
        resource_policy: str = "code",
        layout: str = "auto",
        role: str = "candidate",
    ) -> None:
        normalize_guard_options(
            dict(package_root=package_root, resource_policy=resource_policy, layout=layout, role=role)
        )
        self.package_root = package_root
        self.resource_policy = resource_policy
        self.layout = layout
        self.role = role

    def check(self, parent, candidate, diff, rollout, ctx):
        scope_spec = getattr(ctx, "scope", None)
        if scope_spec is None:
            scope_spec = getattr(getattr(ctx, "state", None), "scope_spec", None)
        if scope_spec is not None:
            guard = ScopeGuard(scope_spec)
            if isinstance(diff, (list, tuple)):
                for violation in guard.violations(diff):
                    reason = f"scope_violation: Scope forbids {violation.kind} of {violation.path}: {violation.access}"
                    self._record(ctx, dict(accepted=False, stage="scope", reason=reason))
                    return Decision(False, reason)
            parent_files_for_scope = getattr(parent, "files", None)
            if isinstance(parent_files_for_scope, dict) or hasattr(parent_files_for_scope, "get"):
                for path in sorted(set(parent_files_for_scope) | set(candidate.files)):
                    if parent_files_for_scope.get(path) == candidate.files.get(path):
                        continue
                    access = guard.resolve(path)
                    if access != "editable":
                        reason = f"scope_violation: Scope forbids modifying {path}: {access}"
                        self._record(ctx, dict(accepted=False, stage="scope", reason=reason))
                        return Decision(False, reason)

        try:
            surfaces = read_surfaces(candidate.files, package_root=self.package_root, layout=self.layout)
        except SurfaceError as exc:
            self._record(ctx, dict(accepted=False, stage="surfaces", reason=str(exc)))
            return Decision(False, f"unreadable_harness_items: {exc}")

        parent_files = getattr(parent, "files", None)
        changed_rails: set[str] | None = None
        if isinstance(parent_files, dict) or hasattr(parent_files, "get"):
            prefix = f"{self.package_root.strip('/')}/" if self.package_root.strip("/") else ""
            prefix_len = len(prefix)
            changed_rails = set()
            for path, raw in candidate.files.items():
                if path.endswith(".py") and parent_files.get(path) != raw:
                    rel = path[prefix_len:] if prefix and path.startswith(prefix) else path
                    changed_rails.add(rel)

        checks = package_checks(
            self.role,
            candidate.files,
            package_root=self.package_root,
            layout=surfaces.layout,
            policy=self.resource_policy,
            changed_rails=changed_rails,
        )
        failures = [check for check in checks if check.status == "failed"]
        counts = {surface: len(surfaces.names(surface)) for surface in SURFACE_NAMES}
        self._record(
            ctx,
            dict(
                accepted=not failures,
                layout=surfaces.layout,
                items=counts,
                failed=[dict(name=check.name, error=check.error) for check in failures],
            ),
        )
        if failures:
            reasons = "; ".join(f"{check.name}: {check.error}" for check in failures)
            return Decision(False, f"failed_package_checks: {reasons}")
        return Decision(True, f"package checks passed ({surfaces.layout}); items={counts}")

    @staticmethod
    def _record(ctx, value):
        recorder = getattr(ctx, "record", None)
        if recorder is not None:
            recorder("wallace-package-checks", value)
