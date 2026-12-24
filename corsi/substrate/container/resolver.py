# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve unified source and Wheel build contexts, input digests, platforms, and mirrors."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from corsi.substrate.container.registry import DOCKERFILE, get_image_spec

_EXCLUDED_DIRS = frozenset(
    {".cache", ".git", ".paper_cache", ".pytest_cache", ".venv", ".venvs", "__pycache__", "local_runs"}
)
_SUPPORTED_PLATFORMS = frozenset({"linux/amd64", "linux/arm64"})
_PACKAGED_ROOT_ASSETS = (
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "LICENSE",
    "Third_Party_Open_Source_Software_Notice.txt",
)
_PASSTHROUGH_ENV_KEYS = (
    "UV_DEFAULT_INDEX",
    "UV_INDEX_URL",
    "PIP_INDEX_URL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)


def _should_skip_package_file(relative: Path, source: Path) -> bool:
    if _EXCLUDED_DIRS.intersection(relative.parts):
        return True
    if source.is_symlink() or not source.is_file() or source.suffix == ".pyc":
        return True
    if source.name.endswith(".local.yaml") or source.name in {"grading.ssh.yaml", ".env"}:
        return True
    return source.name.startswith(".env.") and source.name != ".env.example"


def collect_source_inputs(root: Path) -> list[Path]:
    """Yield sorted build context paths from a source repository checkout."""
    package_root = root / "corsi"
    if not package_root.is_dir() or package_root.is_symlink():
        raise RuntimeError("Required CO-RSI Docker build input is missing or not a directory: corsi")

    required_files = (
        *_PACKAGED_ROOT_ASSETS,
        ".dockerignore",
        DOCKERFILE.as_posix(),
    )
    selected: list[Path] = []
    for name in required_files:
        entry = root / name
        if not entry.is_file() or entry.is_symlink():
            raise RuntimeError(f"Required CO-RSI Docker build input is missing or not a regular file: {name}")
        selected.append(Path(name))

    git_bin = shutil.which("git")
    if (root / ".git").exists() and git_bin is not None:
        listed = subprocess.run(
            [git_bin, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "corsi"],
            cwd=root,
            capture_output=True,
            timeout=15,
            check=False,
        )
        if listed.returncode != 0:
            raise RuntimeError("Cannot enumerate CO-RSI Docker build inputs from the source checkout")
        candidates = []
        for raw in listed.stdout.split(b"\0"):
            if not raw:
                continue
            rel = Path(os.fsdecode(raw))
            if rel.is_absolute() or ".." in rel.parts:
                raise RuntimeError("Invalid CO-RSI Docker build input from Git")
            candidates.append(root / rel)
        candidates.sort()
    else:
        candidates = sorted(package_root.rglob("*"))

    seen = set(selected)
    for path in candidates:
        relative = path.relative_to(root)
        if relative in seen or _should_skip_package_file(relative, path):
            continue
        seen.add(relative)
        selected.append(relative)
    return selected


def _packaged_root_asset(pkg: Path, filename: str) -> Path:
    wheel_asset = pkg / "substrate" / "container" / "runtime" / filename
    if wheel_asset.is_file():
        return wheel_asset
    editable_asset = pkg.parent / filename
    if editable_asset.is_file():
        return editable_asset
    return wheel_asset


def collect_wheel_inputs(package_dir: Path | None = None) -> list[tuple[Path, Path]]:
    """Map installed Wheel package files into a complete Docker build context layout."""
    pkg = (package_dir or Path(__file__).resolve().parents[2]).resolve()
    if not pkg.is_dir():
        raise RuntimeError(f"Installed CO-RSI package directory is missing: {pkg}")

    required_mapping = (
        *((Path(name), _packaged_root_asset(pkg, name)) for name in _PACKAGED_ROOT_ASSETS),
        (DOCKERFILE, pkg / "substrate" / "container" / "runtime" / "Dockerfile"),
    )
    entries: list[tuple[Path, Path]] = []
    for rel_dest, src in required_mapping:
        if not src.is_file() or src.is_symlink():
            from corsi.substrate.container.builder import ContainerBuildError

            raise ContainerBuildError(
                f"Wheel 模式下缺少容器构建根目录资产 ({rel_dest.as_posix()})；"
                "Wheel 不再打包运行时容器资产（CONTAINER_NO_FRAMEWORK_BASE），"
                "请从源码检出目录构建可选 liteagent 镜像，或使用零镜像宿主 ACP 执行路径",
                stage="wheel_assets_missing",
                target="liteagent",
                platform="linux",
                recovery_command="git clone <co-rsi> && corsi image build liteagent --platform linux/amd64",
            )
        entries.append((rel_dest, src))

    seen = {rel for rel, _ in entries}
    force_included = {Path("corsi/substrate/container/runtime") / name for name in _PACKAGED_ROOT_ASSETS}
    for path in sorted(pkg.rglob("*")):
        rel_inside_pkg = path.relative_to(pkg)
        rel_dest = Path("corsi") / rel_inside_pkg
        if rel_dest in seen or rel_dest in force_included or _should_skip_package_file(rel_dest, path):
            continue
        entries.append((rel_dest, path))
    entries.sort(key=lambda pair: pair[0].as_posix())
    return entries


def resolve_input_entries(root: Path | None = None, *, package_dir: Path | None = None) -> list[tuple[Path, Path]]:
    """Return `(relative_context_path, source_path)` pairs for either source or Wheel mode."""
    if root is not None:
        return [(rel, root / rel) for rel in collect_source_inputs(root)]
    return collect_wheel_inputs(package_dir=package_dir)


def compute_context_digest(entries: list[tuple[Path, Path]]) -> str:
    """Compute a deterministic SHA-256 digest over ordered build inputs and file modes."""
    hasher = hashlib.sha256()
    for rel, src in entries:
        hasher.update(rel.as_posix().encode("utf-8") + b"\0")
        hasher.update((src.stat().st_mode & 0o777).to_bytes(2, "big"))
        hasher.update(hashlib.sha256(src.read_bytes()).digest())
    return hasher.hexdigest()


def source_digest(root: Path) -> str:
    """Compute the deterministic build input digest for a source repository checkout."""
    return compute_context_digest(resolve_input_entries(root))


def input_digest(root: Path | None = None, *, package_dir: Path | None = None) -> str:
    """Compute the deterministic build input digest for source checkout or installed Wheel."""
    return compute_context_digest(resolve_input_entries(root, package_dir=package_dir))


def materialize_build_context(context_dir: Path, *, root: Path | None = None, package_dir: Path | None = None) -> str:
    """Copy verified build context files into `context_dir` and return their digest."""
    entries = resolve_input_entries(root, package_dir=package_dir)
    copied_entries: list[tuple[Path, Path]] = []
    for rel, src in entries:
        dest = context_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        copied_entries.append((rel, dest))
    return compute_context_digest(copied_entries)


def resolve_platform(target: str, host_platform: str, *, override: str | None = None) -> str:
    """Select the container platform for a managed target, honoring explicit overrides."""
    get_image_spec(target)
    selected = (override or os.environ.get("CORSI_DOCKER_PLATFORM") or host_platform).strip()
    if selected not in _SUPPORTED_PLATFORMS:
        supported = ", ".join(sorted(_SUPPORTED_PLATFORMS))
        raise ValueError(f"Unsupported Docker target platform {selected!r} (expected one of: {supported})")
    return selected


def image_ref(target: str, *, digest: str, platform: str) -> str:
    """Return canonical local digest-pinned image reference."""
    suffix = platform.replace("/", "-")
    return f"corsi-runtime/{target}:{digest[:32]}-{suffix}"


def collect_build_args(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Extract optional mirror and proxy Docker build arguments without leaking empty vars."""
    source_env = os.environ if env is None else env
    args: dict[str, str] = {}
    for key in _PASSTHROUGH_ENV_KEYS:
        value = (source_env.get(key) or "").strip()
        if value:
            args[key] = value
    return args
