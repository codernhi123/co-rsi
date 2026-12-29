# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit low-priority workspace pythonpath resolution and scoped sys.modules isolation."""

from __future__ import annotations

import importlib
import os
import sys
import sysconfig
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from functools import cache
from pathlib import Path
from typing import Any

from corsi.contracts.recipe import (
    normalize_pythonpath as normalize_pythonpath,
)
from corsi.contracts.recipe import (
    suggest_pythonpath_hint as suggest_pythonpath_hint,
)

_active_workspace_roots: ContextVar[tuple[str, ...]] = ContextVar("corsi_workspace_pythonpath", default=())
_override_workspace_roots: ContextVar[tuple[str, ...] | None] = ContextVar("corsi_pythonpath_override", default=None)
_known_workspace_roots: set[Path] = set()
_active_root_refcounts: dict[Path, int] = {}
_managed_sys_path_roots: set[str] = set()
_worker_workspace_roots: set[Path] = set()
_scope_lock = threading.RLock()


def _resolve_root(entry: str | Path) -> str | None:
    try:
        return str(Path(entry).expanduser().resolve())
    except OSError:
        return None


@cache
def _protected_roots() -> tuple[Path, ...]:
    candidates: list[str | None] = [sys.prefix, sys.base_prefix]
    for scheme_key in ("stdlib", "platstdlib", "purelib", "platlib"):
        candidates.append(sysconfig.get_path(scheme_key))
    corsi_mod = sys.modules.get("corsi")
    corsi_file = getattr(corsi_mod, "__file__", None) if corsi_mod is not None else None
    if isinstance(corsi_file, str) and corsi_file:
        candidates.append(str(Path(corsi_file).parent))
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in candidates:
        if not raw:
            continue
        resolved = _resolve_root(raw)
        if resolved is None:
            continue
        path = Path(resolved)
        if path == path.parent or path in seen:
            continue
        seen.add(path)
        roots.append(path)
    return tuple(roots)


@cache
def _protected_root_pairs() -> tuple[tuple[str, str], ...]:
    return tuple((str(root), str(root) + os.sep) for root in _protected_roots())


def _root_pairs(roots: set[Path] | frozenset[Path] | tuple[Path, ...]) -> tuple[tuple[str, str], ...]:
    return tuple((str(root), str(root) + os.sep) for root in roots)


def _str_under_any(path_str: str, pairs: tuple[tuple[str, str], ...]) -> bool:
    return any(path_str == root or path_str.startswith(prefix) for root, prefix in pairs)


def _module_path_strings(module: Any) -> tuple[str, ...]:
    paths: list[str] = []
    raw_file = getattr(module, "__file__", None)
    if isinstance(raw_file, str) and raw_file:
        try:
            paths.append(os.path.realpath(raw_file))
        except OSError:
            pass
    raw_paths = getattr(module, "__path__", None)
    if raw_paths is not None:
        for candidate in raw_paths:
            if isinstance(candidate, str) and candidate:
                try:
                    paths.append(os.path.realpath(candidate))
                except OSError:
                    pass
    return tuple(paths)


def _module_matches_root_pairs(
    mod_name: str,
    module: Any,
    target_pairs: tuple[tuple[str, str], ...],
    protected_pairs: tuple[tuple[str, str], ...],
) -> bool:
    if mod_name == "corsi" or mod_name.startswith("corsi."):
        return False
    paths = _module_path_strings(module)
    if not paths or any(_str_under_any(path, protected_pairs) for path in paths):
        return False
    return any(_str_under_any(path, target_pairs) for path in paths)


def _module_paths(module: Any) -> tuple[Path, ...]:
    return tuple(Path(path) for path in _module_path_strings(module))


def _is_under_any(path: Path, roots: set[Path] | frozenset[Path] | tuple[Path, ...]) -> bool:
    return _str_under_any(str(path), _root_pairs(roots))


def _is_protected_module(mod_name: str, paths: tuple[Path, ...]) -> bool:
    if mod_name == "corsi" or mod_name.startswith("corsi."):
        return True
    protected_pairs = _protected_root_pairs()
    return any(_str_under_any(str(path), protected_pairs) for path in paths)


def _existing_sys_path_set() -> set[str]:
    result: set[str] = set()
    for entry in sys.path:
        if not entry:
            continue
        resolved = _resolve_root(entry)
        if resolved is not None:
            result.add(resolved)
    return result


def _module_matches_roots(mod_name: str, module: Any, roots: set[Path]) -> bool:
    return _module_matches_root_pairs(mod_name, module, _root_pairs(roots), _protected_root_pairs())


def active_pythonpath() -> tuple[str, ...]:
    """Return workspace roots currently active in this execution context."""
    return _active_workspace_roots.get()


def active_pythonpath_override() -> tuple[str, ...] | None:
    """Return ambient CLI/runtime pythonpath override active in this context, if any."""
    return _override_workspace_roots.get()


@contextmanager
def override_pythonpath(paths: Sequence[str | Path] | None, *, base_dir: Path | None = None):
    """Bind a transient workspace pythonpath override for the duration of a block."""
    if paths is None:
        yield
        return
    raw_paths = [str(item) if isinstance(item, Path) else item for item in paths]
    normalized = tuple(normalize_pythonpath(raw_paths, base_dir=base_dir or Path.cwd()))
    token = _override_workspace_roots.set(normalized)
    try:
        yield normalized
    finally:
        try:
            _override_workspace_roots.reset(token)
        except ValueError:
            pass


def effective_pythonpath_override(
    override: Sequence[str | Path] | None = None,
    *,
    base_dir: Path | None = None,
) -> tuple[str, ...] | None:
    """Resolve an explicit override parameter or fall back to the ambient context override."""
    if override is not None:
        raw_paths = [str(item) if isinstance(item, Path) else item for item in override]
        return tuple(normalize_pythonpath(raw_paths, base_dir=base_dir or Path.cwd()))
    return active_pythonpath_override()


def reset_worker_pythonpath() -> None:
    """Clear worker-registered workspace roots (primarily for single-process test isolation)."""
    with _scope_lock:
        _worker_workspace_roots.clear()


def filtered_host_sys_path(exclude_roots: Sequence[str] | None = None) -> list[str]:
    """Return sys.path entries excluding active and worker workspace roots while keeping corsi/venv paths."""
    with _scope_lock:
        excluded: set[str] = {str(path) for path in _worker_workspace_roots}
    raw_excludes = active_pythonpath() if exclude_roots is None else exclude_roots
    for entry in raw_excludes:
        if not entry:
            continue
        resolved = _resolve_root(entry)
        if resolved is not None:
            excluded.add(resolved)
    if not excluded:
        return [entry for entry in sys.path if entry]
    result: list[str] = []
    for entry in sys.path:
        if not entry:
            continue
        resolved = _resolve_root(entry)
        if resolved is not None and resolved in excluded:
            continue
        result.append(entry)
    return result


def filtered_pythonpath_value(exclude_roots: Sequence[str] | None = None) -> str:
    """Return os.pathsep-joined filtered host sys.path excluding workspace roots."""
    return os.pathsep.join(filter(None, filtered_host_sys_path(exclude_roots)))


class WorkspaceImportScope:
    """Temporarily append workspace roots at low priority with ref-counted sys.modules isolation."""

    def __init__(self, paths: Sequence[str | Path] = ()) -> None:
        normalized: list[str] = []
        seen: set[str] = set()
        for entry in paths:
            if not entry:
                continue
            resolved = _resolve_root(entry)
            if resolved is None or resolved in seen:
                continue
            path = Path(resolved)
            if path == path.parent:
                continue
            seen.add(resolved)
            normalized.append(resolved)
        self._roots = tuple(normalized)
        self._token: Token[tuple[str, ...]] | None = None
        self._refcounted_roots: tuple[Path, ...] = ()
        self._stashed_modules: dict[str, Any] = {}

    @property
    def roots(self) -> tuple[str, ...]:
        return self._roots

    def _stash_other_workspace_modules(self, other_roots: set[Path]) -> None:
        target_pairs = _root_pairs(other_roots)
        protected_pairs = _protected_root_pairs()
        to_stash = [
            mod_name
            for mod_name, module in list(sys.modules.items())
            if _module_matches_root_pairs(mod_name, module, target_pairs, protected_pairs)
        ]
        for mod_name in to_stash:
            self._stashed_modules[mod_name] = sys.modules.pop(mod_name)

    @staticmethod
    def _remove_added_modules(added_roots: set[Path]) -> None:
        target_pairs = _root_pairs(added_roots)
        protected_pairs = _protected_root_pairs()
        to_remove = [
            mod_name
            for mod_name, module in list(sys.modules.items())
            if _module_matches_root_pairs(mod_name, module, target_pairs, protected_pairs)
        ]
        for mod_name in to_remove:
            popped = sys.modules.pop(mod_name, None)
            if popped is not None and "." in mod_name:
                parent_name, child_name = mod_name.rsplit(".", 1)
                parent_mod = sys.modules.get(parent_name)
                if parent_mod is not None and getattr(parent_mod, child_name, None) is popped:
                    try:
                        delattr(parent_mod, child_name)
                    except (AttributeError, TypeError):
                        pass

    def __enter__(self) -> WorkspaceImportScope:
        if not self._roots:
            return self
        with _scope_lock:
            try:
                parent_roots = _active_workspace_roots.get()
                merged_list: list[str] = list(parent_roots)
                for root in self._roots:
                    root_path = Path(root)
                    _known_workspace_roots.add(root_path)
                    if root not in merged_list:
                        merged_list.append(root)
                active = tuple(merged_list)
                active_paths = {Path(root) for root in active}
                other_inactive = {
                    root_path
                    for root_path in _known_workspace_roots
                    if root_path not in active_paths and _active_root_refcounts.get(root_path, 0) == 0
                }
                if other_inactive:
                    self._stash_other_workspace_modules(other_inactive)
                existing_resolved = _existing_sys_path_set()
                refcounted: list[Path] = []
                for root in self._roots:
                    root_path = Path(root)
                    _active_root_refcounts[root_path] = _active_root_refcounts.get(root_path, 0) + 1
                    refcounted.append(root_path)
                    if root not in existing_resolved:
                        sys.path.append(root)
                        _managed_sys_path_roots.add(root)
                        existing_resolved.add(root)
                self._refcounted_roots = tuple(refcounted)
                self._token = _active_workspace_roots.set(active)
                importlib.invalidate_caches()
                return self
            except BaseException:
                self.__exit__(None, None, None)
                raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if not any((self._roots, self._token is not None, self._refcounted_roots, self._stashed_modules)):
            return
        with _scope_lock:
            try:
                if self._token is not None:
                    try:
                        _active_workspace_roots.reset(self._token)
                    except ValueError:
                        pass
                    self._token = None
            finally:
                deactivated: set[Path] = set()
                for root_path in self._refcounted_roots:
                    remaining = _active_root_refcounts.get(root_path, 0) - 1
                    if remaining <= 0:
                        _active_root_refcounts.pop(root_path, None)
                        deactivated.add(root_path)
                    else:
                        _active_root_refcounts[root_path] = remaining
                self._refcounted_roots = ()
                for root_path in deactivated:
                    root_str = str(root_path)
                    if root_str in _managed_sys_path_roots:
                        while root_str in sys.path:
                            sys.path.remove(root_str)
                        _managed_sys_path_roots.discard(root_str)
                if deactivated:
                    self._remove_added_modules(deactivated)
                    remaining_sys_path = _existing_sys_path_set()
                    for root_path in deactivated:
                        if str(root_path) not in remaining_sys_path:
                            _known_workspace_roots.discard(root_path)
                if self._stashed_modules:
                    for mod_name, module in self._stashed_modules.items():
                        sys.modules.setdefault(mod_name, module)
                    self._stashed_modules.clear()
                importlib.invalidate_caches()


def append_worker_pythonpath(paths: Sequence[str] | None) -> list[str]:
    """Append request-carried workspace roots to the worker process sys.path without touching os.environ."""
    if not paths:
        return []
    with _scope_lock:
        existing = _existing_sys_path_set()
        appended: list[str] = []
        for entry in paths:
            if not isinstance(entry, str) or not entry:
                continue
            resolved = _resolve_root(entry)
            if resolved is None:
                continue
            path = Path(resolved)
            if path == path.parent:
                continue
            _worker_workspace_roots.add(path)
            if resolved not in existing:
                sys.path.append(resolved)
                existing.add(resolved)
                appended.append(resolved)
        if appended:
            importlib.invalidate_caches()
        return appended


__all__ = [
    "WorkspaceImportScope",
    "active_pythonpath",
    "active_pythonpath_override",
    "append_worker_pythonpath",
    "effective_pythonpath_override",
    "filtered_host_sys_path",
    "filtered_pythonpath_value",
    "normalize_pythonpath",
    "override_pythonpath",
    "reset_worker_pythonpath",
    "suggest_pythonpath_hint",
]
