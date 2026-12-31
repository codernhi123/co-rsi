# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fetch and safely materialize official standalone examples via Git sparse checkout or local sources."""

from __future__ import annotations

import os
import posixpath
import shutil
import subprocess
import tempfile
from pathlib import Path

from corsi import __version__
from corsi.application.catalog.catalog import get_example, load_catalog

_DEFAULT_GIT_REPOSITORY = "https://gitcode.com/openJiuwen/co-rsi.git"
_DEFAULT_BRANCH = "develop"
_GIT_URL_PREFIXES = ("http://", "https://", "ssh://", "file://", "git@")
_GIT_TIMEOUT_SECONDS = 120
_FILTER_FALLBACK_MARKERS = (
    "filter",
    "promisor",
    "unknown option",
    "not supported",
    "does not support",
    "invalid option",
    "usage: git fetch",
)
_GIT_LOCATOR_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
_SKIP_DIRS = frozenset({".git", ".paper_cache", ".pytest_cache", ".venv", "__pycache__", "local_runs", "runs"})
_SKIP_FILES = frozenset({".DS_Store", ".env"})


def default_repository_url() -> str:
    """Return the default Git repository URL, respecting CORSI_EXAMPLE_SOURCE and CORSI_EXAMPLE_BASE_URL."""
    for env_name in ("CORSI_EXAMPLE_SOURCE", "CORSI_EXAMPLE_BASE_URL"):
        override = os.environ.get(env_name, "").strip()
        if override:
            return _expand_mirror_alias(override)
    catalog = load_catalog()
    return str(catalog.get("git_repository") or _DEFAULT_GIT_REPOSITORY).strip()


def _expand_mirror_alias(source_value: str) -> str:
    catalog = load_catalog()
    mirrors = catalog.get("mirror_repositories")
    if isinstance(mirrors, dict):
        mapped = mirrors.get(source_value)
        if isinstance(mapped, str) and mapped.strip():
            return mapped.strip()
    return source_value


def resolve_fetch_ref(
    *,
    version: str | None = None,
    ref: str | None = None,
    default_branch: str | None = None,
) -> str:
    """Resolve the Git branch, tag, or commit SHA to fetch."""
    cleaned_ref = ref.strip() if ref else ""
    cleaned_ver = version.strip() if version else ""
    if cleaned_ref and cleaned_ver:
        raise ValueError("Cannot specify both --version and --ref")
    if cleaned_ref:
        if cleaned_ref.startswith("-"):
            raise ValueError(f"Invalid Git ref (must not start with '-'): {ref!r}")
        return cleaned_ref
    if cleaned_ver:
        if cleaned_ver.startswith("-"):
            raise ValueError(f"Invalid version specifier (must not start with '-'): {version!r}")
        normalized = cleaned_ver.lstrip("v")
        if not normalized:
            raise ValueError(f"Invalid version specifier: {version!r}")
        return f"v{normalized}"
    if ".dev" in __version__:
        if default_branch and default_branch.strip():
            return default_branch.strip()
        catalog = load_catalog()
        return str(catalog.get("default_branch") or _DEFAULT_BRANCH).strip()
    return f"v{__version__}"


def _safe_relative_posix_path(rel_path: str) -> str:
    normalized = rel_path.strip()
    if not normalized or "\\" in normalized or normalized.startswith("/"):
        raise ValueError(f"Unsafe example catalog path: {rel_path!r}")
    clean = posixpath.normpath(normalized)
    parts = tuple(part for part in clean.split("/") if part and part != ".")
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"Unsafe example catalog path: {rel_path!r}")
    return "/".join(parts)


def _is_bare_git_repo_dir(path: Path) -> bool:
    return (
        not (path / ".git").exists()
        and (path / "HEAD").is_file()
        and (path / "objects").is_dir()
        and (path / "refs").is_dir()
    )


def _is_git_repo_dir(path: Path) -> bool:
    return (path / ".git").exists() or _is_bare_git_repo_dir(path)


def _resolve_source(source: str | None, *, explicit_git_ref: bool = False) -> tuple[str, str]:
    """Return `(kind, resolved_source)` where kind is `'git'` or `'local_dir'`."""
    raw = source.strip() if source else default_repository_url()
    expanded = _expand_mirror_alias(raw)
    if expanded.startswith("-"):
        raise ValueError(f"Invalid example source (must not start with '-'): {raw!r}")
    if expanded.startswith(_GIT_URL_PREFIXES):
        return "git", expanded

    local_candidate = Path(expanded).expanduser()
    if local_candidate.exists():
        resolved = local_candidate.resolve()
        if resolved.is_dir():
            if _is_bare_git_repo_dir(resolved):
                return "git", resolved.as_uri()
            if explicit_git_ref and _is_git_repo_dir(resolved):
                return "git", resolved.as_uri()
            return "local_dir", str(resolved)
        raise FileNotFoundError(f"Example source is not a directory or Git repository: {expanded}")

    if expanded.endswith(".git"):
        return "git", expanded
    raise FileNotFoundError(f"Example source does not exist: {expanded}")


def _run_git(
    git_bin: str,
    args: list[str],
    *,
    cwd: Path,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for git_var in _GIT_LOCATOR_ENV_VARS:
        env.pop(git_var, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            [git_bin, *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Git command timed out after {_GIT_TIMEOUT_SECONDS}s: git {' '.join(args)}") from exc
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Git command failed ({' '.join(args)}): {detail}")
    return result


def _should_fallback_from_filter(output: str) -> bool:
    lowered = output.lower()
    return any(marker in lowered for marker in _FILTER_FALLBACK_MARKERS)


def _copy_safe_tree(src_dir: Path, dest_dir: Path) -> None:
    """Copy files from `src_dir` to `dest_dir`, skipping VCS/cache noise and rejecting symlinks."""
    resolved_root = src_dir.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    for root_str, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        current = Path(root_str)
        rel_dir = current.relative_to(resolved_root)
        dirnames[:] = sorted(name for name in dirnames if name not in _SKIP_DIRS)
        for dirname in list(dirnames):
            candidate_dir = current / dirname
            if candidate_dir.is_symlink():
                _reject_symlink(candidate_dir, resolved_root)
        for filename in sorted(filenames):
            if filename in _SKIP_FILES or filename.endswith(".pyc"):
                continue
            src_file = current / filename
            if src_file.is_symlink():
                _reject_symlink(src_file, resolved_root)
            if not src_file.is_file():
                continue
            target_file = dest_dir / rel_dir / filename
            target_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, target_file)


def _reject_symlink(link_path: Path, root_dir: Path) -> None:
    try:
        resolved = link_path.resolve(strict=False)
    except OSError as exc:
        raise ValueError(f"Unresolvable symlink in example source: {link_path}") from exc
    if resolved != root_dir and not resolved.is_relative_to(root_dir):
        raise ValueError(f"Forbidden symlink escaping example directory: {link_path}")
    raise ValueError(f"Forbidden symlink entry in example directory: {link_path}")


def _fetch_via_git_sparse(
    *,
    repo_url: str,
    target_ref: str,
    rel_path: str,
    staging_dir: Path,
    tmp_root: Path,
) -> str:
    if target_ref.startswith("-"):
        raise ValueError(f"Invalid Git ref (must not start with '-'): {target_ref!r}")
    if repo_url.startswith("-"):
        raise ValueError(f"Invalid Git repository URL (must not start with '-'): {repo_url!r}")
    git_bin = shutil.which("git")
    if git_bin is None:
        raise RuntimeError(
            "Git executable not found in PATH; install Git or pass --source <local-dir> to copy offline"
        )
    repo_dir = tmp_root / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(git_bin, ["init", "-q"], cwd=repo_dir)
    _run_git(git_bin, ["remote", "add", "--", "origin", repo_url], cwd=repo_dir)
    _run_git(git_bin, ["config", "core.sparseCheckout", "true"], cwd=repo_dir)
    sparse_file = repo_dir / ".git" / "info" / "sparse-checkout"
    sparse_file.parent.mkdir(parents=True, exist_ok=True)
    sparse_file.write_text(f"/{rel_path}/\n", encoding="utf-8")

    filtered = _run_git(
        git_bin,
        ["fetch", "--depth", "1", "--filter=blob:none", "origin", target_ref],
        cwd=repo_dir,
        check=False,
    )
    if filtered.returncode != 0:
        err_text = (filtered.stderr or filtered.stdout or "").strip()
        if not _should_fallback_from_filter(err_text):
            raise RuntimeError(f"Failed to fetch ref {target_ref!r} from {repo_url}: {err_text}")
        _run_git(git_bin, ["config", "--unset-all", "remote.origin.partialclonefilter"], cwd=repo_dir, check=False)
        _run_git(git_bin, ["config", "--unset-all", "extensions.partialclone"], cwd=repo_dir, check=False)
        plain = _run_git(git_bin, ["fetch", "--depth", "1", "origin", target_ref], cwd=repo_dir, check=False)
        if plain.returncode != 0:
            plain_err = (plain.stderr or plain.stdout or "").strip()
            raise RuntimeError(f"Failed to fetch ref {target_ref!r} from {repo_url}: {plain_err}")

    _run_git(git_bin, ["checkout", "--detach", "FETCH_HEAD"], cwd=repo_dir)
    commit_sha = _run_git(git_bin, ["rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
    example_src = repo_dir / rel_path
    if not example_src.is_dir():
        raise FileNotFoundError(f"Example path {rel_path!r} not found at ref {target_ref!r} in {repo_url}")
    _copy_safe_tree(example_src, staging_dir)
    return commit_sha


def _copy_local_example(
    *,
    local_dir: Path,
    name: str,
    rel_path: str,
    required_files: list[str],
    staging_dir: Path,
) -> Path:
    for candidate in (local_dir / rel_path, local_dir / name):
        if candidate.is_dir():
            _copy_safe_tree(candidate, staging_dir)
            return candidate
    has_required = bool(required_files) and all((local_dir / rel).is_file() for rel in required_files)
    only_readme = all(Path(rel).name.lower() == "readme.md" for rel in required_files)
    name_matches = local_dir.name in {name, Path(rel_path).name}
    direct_dir_ok = has_required and (not only_readme or name_matches)
    if direct_dir_ok and not _is_git_repo_dir(local_dir):
        _copy_safe_tree(local_dir, staging_dir)
        return local_dir
    raise FileNotFoundError(f"Example directory {rel_path!r} not found under local source: {local_dir}")


def _verify_required_files(staging_dir: Path, required_files: list[str], *, name: str) -> None:
    missing = [rel for rel in required_files if not (staging_dir / rel).is_file()]
    if missing:
        raise ValueError(f"Fetched example {name!r} is incomplete; missing required files: {missing}")


def _ensure_dest_writable(dest: Path, *, force: bool) -> None:
    if not dest.exists():
        return
    if dest.is_file() or any(dest.iterdir()):
        if not force:
            raise FileExistsError(
                f"Destination already exists and is non-empty: {dest} (pass --force to overwrite)"
            )


def _promote_staging_dir(staging_dir: Path, dest: Path, *, force: bool) -> None:
    if dest.exists():
        if dest.is_file() or dest.is_symlink():
            dest.unlink()
        elif force:
            shutil.rmtree(dest)
        else:
            dest.rmdir()
    shutil.move(str(staging_dir), str(dest))


def fetch_example(
    name: str,
    *,
    dest: Path,
    version: str | None = None,
    ref: str | None = None,
    source: str | None = None,
    force: bool = False,
) -> dict:
    """Fetch an official example via Git sparse checkout or local source directory into `dest`."""
    entry = get_example(name)
    if entry.get("distribution") != "fetch":
        raise ValueError(
            f"Example {name!r} is local-only (distribution={entry.get('distribution')!r}) "
            "and cannot be fetched"
        )
    resolved_dest = Path(dest).expanduser().resolve()
    _ensure_dest_writable(resolved_dest, force=force)
    rel_path = _safe_relative_posix_path(str(entry.get("path") or f"examples/{name}"))
    required_files = list(entry.get("required_files") or [])
    explicit_git_ref = bool((ref and ref.strip()) or (version and version.strip()))
    source_kind, resolved_source = _resolve_source(source, explicit_git_ref=explicit_git_ref)
    ver = version.strip().lstrip("v") if (version and version.strip()) else __version__

    resolved_ref: str | None = None
    resolved_commit: str | None = None
    resolved_dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=resolved_dest.parent, prefix=f".{name}-stage-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        staging_dir = tmp_root / "content"
        if source_kind == "git":
            resolved_ref = resolve_fetch_ref(version=version, ref=ref)
            resolved_commit = _fetch_via_git_sparse(
                repo_url=resolved_source,
                target_ref=resolved_ref,
                rel_path=rel_path,
                staging_dir=staging_dir,
                tmp_root=tmp_root,
            )
        else:
            if explicit_git_ref:
                raise ValueError("--ref and --version are only supported for Git repository sources")
            copied_from = _copy_local_example(
                local_dir=Path(resolved_source),
                name=name,
                rel_path=rel_path,
                required_files=required_files,
                staging_dir=staging_dir,
            )
            resolved_source = str(copied_from)
        _verify_required_files(staging_dir, required_files, name=name)
        _promote_staging_dir(staging_dir, resolved_dest, force=force)
        return {
            "name": name,
            "version": ver,
            "ref": resolved_ref,
            "commit": resolved_commit,
            "distribution": "fetch",
            "maturity": entry.get("maturity"),
            "destination": str(resolved_dest),
            "source": resolved_source,
            "required_files_verified": True,
        }
