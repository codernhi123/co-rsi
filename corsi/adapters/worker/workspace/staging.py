# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Temporary Worker staging using the public ScopeGuard permission matcher.

Only file selection, staged editing and writeback audit live here. Agent execution
and model accounting remain in each backend; this is not an OS sandbox or transaction.
"""

import asyncio
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.worker.workspace.writeback import writeback_existing
from corsi.contracts.models import ScopeSpec as FrozenScopeSpec
from corsi.substrate.sandbox.workspace_paths import checked_directory
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.telemetry.log_redaction import redact


@dataclass
class ScopeSpec:
    editable_globs: list[str]
    readonly_globs: list[str]
    no_access_globs: list[str]
    allow_executable_agent_config: list[str] = field(default_factory=list)


def tree(root, *, allow_readonly_hardlink=None):
    root = checked_directory(root, reject_hardlinks=True, allow_readonly_hardlink=allow_readonly_hardlink)
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("Symlinks are not supported in Worker workspaces")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def selected(root, patterns):
    paths = set()
    for pattern in patterns:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ValueError("Scope patterns must be relative")
        # A directory glob such as prompts/** selects its descendants too.
        for path in root.glob(pattern):
            if path.is_dir():
                paths.update(p.relative_to(root).as_posix() for p in path.rglob("*") if p.is_file())
            elif path.is_file():
                paths.add(path.relative_to(root).as_posix())
    return paths


def checked_changes(before, after, editable):
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    if set(changed) - editable:
        raise ValueError("Worker changed files outside editable scope")
    return changed


def scope_guard(scope):
    """Use the public permission matcher for existing and future paths alike."""
    if scope.allow_executable_agent_config:
        raise ValueError("Editable executable Agent configuration requires a sandbox-only Worker")
    return ScopeGuard(
        FrozenScopeSpec(
            scope.editable_globs,
            scope.readonly_globs,
            scope.no_access_globs,
            scope.allow_executable_agent_config,
        )
    )


def scoped_changes(before, after, scope):
    guard = scope_guard(scope)
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    if any(guard.resolve(name) != "editable" for name in changed):
        raise ValueError("Worker changed files outside editable scope")
    return changed


def _runtime_artifact(path):
    parts = path.split("/")
    transient = {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".cache",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
    return (
        any(
            part in transient
            or part == ".env"
            or (part.startswith(".env.") and part not in {".env.example", ".env.template"})
            for part in parts
        )
        or parts[0] in {"logs", "runs"}
        or path.endswith((".pyc", ".pyo", ".log"))
    )


async def edit_scoped(checkout_dir, instruction, scope, record, invoke, secrets):
    """Stage a trusted Scope, including authorized creation and deletion."""
    try:
        guard = scope_guard(scope)
        root = checked_directory(
            checkout_dir,
            reject_hardlinks=True,
            allow_readonly_hardlink=lambda rel: guard.resolve(rel) == "readonly",
        )
        before = tree(root, allow_readonly_hardlink=lambda rel: guard.resolve(rel) == "readonly")
        if not scope.editable_globs:
            raise ValueError("No editable scope selected")
        record["editable_rules"] = dict(
            editable_globs=list(scope.editable_globs),
            readonly_globs=list(scope.readonly_globs),
            no_access_globs=list(scope.no_access_globs),
        )
        visible = {name: value for name, value in before.items() if guard.resolve(name) in ("editable", "readonly")}
        with TemporaryDirectory(prefix="corsi-worker-edit-") as temporary:
            stage = Path(temporary)
            for name, value in visible.items():
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            try:
                await invoke(stage, instruction)
                after = tree(stage)
                discarded = {name for name in after if name not in visible and _runtime_artifact(name)}
                record["discarded_runtime_paths"] = sorted(discarded)
                after = {name: value for name, value in after.items() if name not in discarded}
                changed = scoped_changes(visible, after, scope)
                if tree(root, allow_readonly_hardlink=lambda rel: guard.resolve(rel) == "readonly") != before:
                    raise ValueError("Checkout changed concurrently; refusing to overwrite")
                for name in changed:
                    record.setdefault("write_attempted_paths", []).append(name)
                    path = root / name
                    try:
                        if name not in after:
                            path.unlink()
                        else:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_bytes(after[name])
                    except BaseException:
                        try:
                            if name not in after:
                                changed_on_disk = not path.exists()
                            else:
                                changed_on_disk = (path.read_bytes() if path.exists() else None) != before.get(name)
                            if changed_on_disk:
                                record.setdefault("partial_write_paths", []).append(name)
                                record["partial_writeback"] = True
                        except (OSError, ValueError) as audit_error:
                            record["writeback_uncertain"] = True
                            record["writeback_audit_error_type"] = type(audit_error).__name__
                        if record["written_paths"]:
                            record["partial_writeback"] = True
                        raise
                    record["written_paths"].append(name)
                record.update(
                    committed=True,
                    changed_paths=changed,
                    changed_sha256={
                        name: hashlib.sha256(after[name]).hexdigest() if name in after else None for name in changed
                    },
                )
                return changed
            finally:
                try:
                    after = tree(stage)
                    record["staged_changed_paths"] = sorted(
                        name for name in visible.keys() | after.keys() if visible.get(name) != after.get(name)
                    )
                except (OSError, ValueError) as error:
                    record["staging_audit_error_type"] = type(error).__name__
    except asyncio.CancelledError:
        record.update(cancelled=True, error="CancelledError: caller cancelled Worker")
        record["usage"].usage_unknown = True
        raise
    except Exception as error:
        record["validation_error_type"] = type(error).__name__
        record["error"] = redact(f"{type(error).__name__}: {error}", secrets())
        if record["written_paths"]:
            record["partial_writeback"] = True
        if isinstance(error, ValueError):
            raise ValueError(record["error"]) from None
        raise RuntimeError(record["error"]) from None


async def edit_existing(checkout_dir, instruction, scope, record, invoke, secrets):
    try:
        guard = scope_guard(scope)
        root = checked_directory(
            checkout_dir,
            reject_hardlinks=True,
            allow_readonly_hardlink=lambda rel: guard.resolve(rel) == "readonly",
        )
        before = tree(root, allow_readonly_hardlink=lambda rel: guard.resolve(rel) == "readonly")
        no_access = selected(root, scope.no_access_globs)
        readonly = selected(root, scope.readonly_globs)
        editable = selected(root, scope.editable_globs) - no_access - readonly
        record["editable_paths"] = sorted(editable)
        visible = (editable | readonly) - no_access
        if not editable:
            raise ValueError("No existing editable files selected")
        with TemporaryDirectory(prefix="corsi-worker-edit-") as temporary:
            stage = Path(temporary)
            for name in visible:
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(before[name])
            staged_before = tree(stage)
            try:
                await invoke(
                    stage,
                    instruction
                    + "\nOnly edit these existing paths: "
                    + ", ".join(sorted(editable))
                    + ". Do not create or delete files.",
                )
                after = tree(stage)
                changed = checked_changes(staged_before, after, editable)
                if set(after) != set(staged_before):
                    raise ValueError("This prototype does not allow creating/deleting files")
                if tree(root, allow_readonly_hardlink=lambda rel: guard.resolve(rel) == "readonly") != before:
                    raise ValueError("Checkout changed concurrently; refusing to overwrite")
                writeback_existing(root, before, after, changed, record)
                record.update(
                    committed=True,
                    changed_paths=changed,
                    changed_sha256={name: hashlib.sha256(after[name]).hexdigest() for name in changed},
                )
                return changed
            finally:
                # Retain staged partial edits before the temporary copy is removed.
                try:
                    after = tree(stage)
                    record["staged_changed_paths"] = sorted(
                        name
                        for name in staged_before.keys() | after.keys()
                        if staged_before.get(name) != after.get(name)
                    )
                except (OSError, ValueError) as error:
                    record["staging_audit_error_type"] = type(error).__name__
    except asyncio.CancelledError:
        record.update(cancelled=True, error="CancelledError: caller cancelled Worker")
        record["usage"].usage_unknown = True
        raise
    except Exception as error:
        record["validation_error_type"] = type(error).__name__
        record["error"] = redact(f"{type(error).__name__}: {error}", secrets())
        if record["written_paths"]:
            record["partial_writeback"] = True
        # Keep scope violations distinguishable; suppress raw exception chains.
        if isinstance(error, ValueError):
            raise ValueError(record["error"]) from None
        raise RuntimeError(record["error"]) from None


SurfaceSpec = ScopeSpec
