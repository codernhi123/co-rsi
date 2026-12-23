# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""On-demand local Docker image builder with cache reuse, locking, and staged diagnostics."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import lock_descriptor

from corsi import __version__ as _CORSI_VERSION
from corsi.substrate.container.registry import DOCKERFILE, get_image_spec, list_images, resolve_target
from corsi.substrate.container.resolver import (
    collect_build_args,
    image_ref,
    input_digest,
    materialize_build_context,
    resolve_platform,
)
from corsi.substrate.process.command import run, run_supervised


class ContainerBuildError(RuntimeError):
    """Structured build failure carrying stage classification and a recovery command."""

    def __init__(self, message: str, *, stage: str, target: str, platform: str, recovery_command: str):
        super().__init__(message)
        self.stage = stage
        self.target = target
        self.platform = platform
        self.recovery_command = recovery_command


def _default_docker(*args: str, optional: bool = False) -> str | None:
    try:
        result = run(["docker", *args], timeout=15)
    except FileNotFoundError as exc:
        raise ContainerBuildError(
            "Docker CLI is required to build or inspect local runtime images.",
            stage="docker_unavailable",
            target="framework",
            platform="",
            recovery_command="Install Docker Desktop / Docker Engine and verify `docker info` works.",
        ) from exc
    if (result["code"] and not optional) or result["timed_out"]:
        raise ContainerBuildError(
            f"Docker {args[0]} failed. Check the local Docker Engine and permissions.",
            stage="docker_unavailable",
            target="framework",
            platform="",
            recovery_command="Ensure the Docker daemon is running (`docker info`) and retry.",
        )
    return result["stdout"].strip() if result["code"] == 0 else None


def _default_inspect(ref: str, *, docker_fn: Callable[..., str | None] = _default_docker) -> dict | None:
    raw = docker_fn("image", "inspect", ref, optional=True)
    return json.loads(raw)[0] if raw else None


def _default_lock_root(cache_dir: Path | None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir).resolve()
    runtime_override = os.environ.get("CORSI_RUNTIME_DIR")
    if runtime_override:
        return Path(runtime_override).resolve() / "container-locks"
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache) if xdg_cache else Path.home() / ".cache"
    return (base / "corsi" / "container").resolve()


@contextmanager
def build_lock(cache_dir: Path, lock_key: str, *, cancelled: Callable[[], bool] = lambda: False):
    """Acquire an inter-process exclusive file lock for `(target, digest, platform)` builds."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / f"{lock_key}.lock"
    with lock_path.open("ab") as stream:
        while True:
            if cancelled():
                raise InterruptedError("Container build cancelled while waiting for build lock")
            try:
                if not lock_descriptor(stream.fileno(), blocking=False):
                    raise BlockingIOError("Container build lock is currently held")
                break
            except BlockingIOError:
                time.sleep(0.1)
        yield


def classify_build_failure(
    output: str,
    *,
    target: str,
    platform: str,
    cancelled: bool = False,
) -> tuple[str, str]:
    """Map raw build failure output into a deterministic stage tag and recovery command."""
    lowered = (output or "").lower()
    base_cmd = f"corsi image build {target} --platform {platform}"
    if cancelled or "cancelled" in lowered:
        return "cancelled", f"Re-run `{base_cmd}` when ready to complete image build."
    if "buildx" in lowered and ("not found" in lowered or "unknown command" in lowered):
        return (
            "buildx_unavailable",
            "Install or enable Docker Buildx (`docker buildx version`), then run: " + base_cmd,
        )
    if "apt-get" in lowered or "debian.sources" in lowered or "unable to fetch some archives" in lowered:
        return (
            "apt_install",
            f"Retry with a reachable Debian mirror: APT_MIRROR=https://mirrors.tuna.tsinghua.edu.cn/debian {base_cmd}",
        )
    if "uv sync" in lowered or "uv pip" in lowered or "pypi" in lowered:
        return (
            "uv_sync",
            f"Retry with a PyPI mirror or proxy: UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple {base_cmd}",
        )
    if "npm ci" in lowered or "install.mjs" in lowered:
        return (
            "npm_install",
            f"Retry with an npm registry mirror: NPM_CONFIG_REGISTRY=https://registry.npmmirror.com {base_cmd}",
        )
    if "agent setup" in lowered or "jiuwenswarm" in lowered:
        return (
            "backend_setup",
            f"Verify CORSI_JIUWENSWARM_SOURCE_CACHE or network access, then run `{base_cmd}`.",
        )
    if "exec format error" in lowered or "architecture" in lowered or "platform" in lowered:
        return (
            "platform_mismatch",
            f"Verify Docker emulation / binfmt support or pass `--platform {platform}` to `{base_cmd}`.",
        )
    if any(marker in lowered for marker in ("timed out", "connection", "tls", "resolve host")):
        return (
            "network_or_mirror",
            f"Set HTTPS_PROXY / UV_DEFAULT_INDEX / APT_MIRROR and retry: `{base_cmd}`.",
        )
    return "build_failed", f"Inspect the error above and retry with `{base_cmd}`."


def _matches_cached_image(candidate: dict | None, *, platform: str, release_version: str, digest: str) -> bool:
    if not isinstance(candidate, dict):
        return False
    labels = (candidate.get("Config") or {}).get("Labels") or {}
    candidate_platform = f"{candidate.get('Os', '')}/{candidate.get('Architecture', '')}"
    return (
        candidate_platform == platform
        and labels.get("org.opencontainers.image.version") == release_version
        and labels.get("org.corsi.source") == digest
    )


def ensure_image(
    target: str,
    *,
    platform: str,
    root: Path | None = None,
    digest: str | None = None,
    cancelled: Callable[[], bool] = lambda: False,
    offline: bool = False,
    probe: bool = False,
    cache_dir: Path | None = None,
    release_version: str | None = None,
    env: Mapping[str, str] | None = None,
    inspect_fn: Callable[[str], dict | None] | None = None,
    docker_fn: Callable[..., str | None] | None = None,
    run_fn: Callable[..., object] | None = None,
    package_dir: Path | None = None,
) -> dict | None:
    """Resolve, lock, build on demand, and validate a local CO-RSI container image."""
    target_name = resolve_target(target)
    effective_version = release_version or _CORSI_VERSION
    source_env = os.environ if env is None else env
    effective_digest = digest or input_digest(root, package_dir=package_dir)
    docker_call = docker_fn or _default_docker
    inspect_call = inspect_fn or (lambda name: _default_inspect(name, docker_fn=docker_call))
    runner = run_fn or run_supervised

    # Prefer an explicitly preloaded native ARM64 runtime for JiuwenSwarm before falling back to amd64.
    if target_name == "jiuwenswarm" and platform == "linux/arm64" and root is not None:
        native_ref = image_ref(target_name, digest=effective_digest, platform="linux/arm64")
        native = inspect_call(native_ref)
        if native is not None:
            if not _matches_cached_image(
                native,
                platform="linux/arm64",
                release_version=effective_version,
                digest=effective_digest,
            ):
                raise RuntimeError(
                    f"Preloaded image {native_ref} does not match expected platform/version/source"
                )
            return {
                "image_id": native["Id"],
                "ref": native_ref,
                "target": target_name,
                "platform": "linux/arm64",
                "digest": effective_digest,
                "cached": True,
            }

    effective_platform = resolve_platform(target_name, platform)
    ref = image_ref(target_name, digest=effective_digest, platform=effective_platform)

    candidate = inspect_call(ref)
    if _matches_cached_image(
        candidate,
        platform=effective_platform,
        release_version=effective_version,
        digest=effective_digest,
    ):
        return {
            "image_id": candidate["Id"],
            "ref": ref,
            "target": target_name,
            "platform": effective_platform,
            "digest": effective_digest,
            "cached": True,
        }

    docker_call("buildx", "version")
    if probe:
        return None
    if offline:
        raise ContainerBuildError(
            f"Offline mode cannot build uncached image {ref}.",
            stage="offline_cache_miss",
            target=target_name,
            platform=effective_platform,
            recovery_command=f"Run `corsi image build {target_name} --platform {effective_platform}` while online.",
        )

    lock_root = _default_lock_root(cache_dir)
    lock_key = f"{target_name}-{effective_digest[:16]}-{effective_platform.replace('/', '-')}"
    with build_lock(lock_root, lock_key, cancelled=cancelled):
        candidate = inspect_call(ref)
        if _matches_cached_image(
            candidate,
            platform=effective_platform,
            release_version=effective_version,
            digest=effective_digest,
        ):
            return {
                "image_id": candidate["Id"],
                "ref": ref,
                "target": target_name,
                "platform": effective_platform,
                "digest": effective_digest,
                "cached": True,
            }

        spec = get_image_spec(target_name)
        build_args = collect_build_args(source_env)
        build_arg_flags: list[str] = []
        for arg_key, arg_val in sorted(build_args.items()):
            build_arg_flags.extend(["--build-arg", f"{arg_key}={arg_val}"])

        build_contexts: list[str] = []
        source_cache = (source_env.get("CORSI_JIUWENSWARM_SOURCE_CACHE") or "").strip()
        if spec.requires_source_cache and source_cache:
            cache_path = Path(source_cache).expanduser().resolve()
            if not (cache_path / "jiuwenswarm").is_dir():
                raise ContainerBuildError(
                    f"JiuwenSwarm source cache is missing its jiuwenswarm repository: {cache_path}",
                    stage="backend_setup",
                    target=target_name,
                    platform=effective_platform,
                    recovery_command=f"Check CORSI_JIUWENSWARM_SOURCE_CACHE ({cache_path}) and retry.",
                )
            build_contexts = ["--build-context", f"jiuwenswarm-source-cache={cache_path}"]

        with TemporaryDirectory(prefix="corsi-build-") as directory:
            context = Path(directory)
            # Re-verify that no tracked inputs changed between digest calculation and context staging.
            actual_digest = materialize_build_context(context, root=root, package_dir=package_dir)
            if actual_digest != effective_digest:
                raise ContainerBuildError(
                    "CO-RSI sources changed during build preparation. Retry with stable sources.",
                    stage="source_changed",
                    target=target_name,
                    platform=effective_platform,
                    recovery_command=f"Ensure files are quiescent and retry `corsi image build {target_name}`.",
                )

            command = [
                "docker",
                "build",
                "--platform",
                effective_platform,
                "--target",
                target_name,
                "--file",
                context / DOCKERFILE,
                "--label",
                f"org.corsi.source={effective_digest}",
                "--label",
                f"org.opencontainers.image.version={effective_version}",
                "--tag",
                ref,
                *build_arg_flags,
                *build_contexts,
                context,
            ]
            try:
                runner(command, timeout=3600, cancelled=cancelled)
            except BaseException as exc:
                stage, recovery = classify_build_failure(
                    str(exc),
                    target=target_name,
                    platform=effective_platform,
                    cancelled=isinstance(exc, InterruptedError) or cancelled(),
                )
                raise ContainerBuildError(
                    f"Docker image build failed during stage={stage}: {exc}\nRecovery: {recovery}",
                    stage=stage,
                    target=target_name,
                    platform=effective_platform,
                    recovery_command=recovery,
                ) from exc

    built = inspect_call(ref)
    if built is None:
        raise ContainerBuildError(
            "Prepared Docker image was not found after build completed.",
            stage="build_failed",
            target=target_name,
            platform=effective_platform,
            recovery_command=f"Re-run `corsi image build {target_name} --platform {effective_platform}`.",
        )
    if not _matches_cached_image(
        built,
        platform=effective_platform,
        release_version=effective_version,
        digest=effective_digest,
    ):
        raise ContainerBuildError(
            f"Docker image does not match the required CO-RSI build: {ref}",
            stage="platform_mismatch",
            target=target_name,
            platform=effective_platform,
            recovery_command=f"Rebuild {ref} with `corsi image build {target_name} --platform {effective_platform}`.",
        )
    return {
        "image_id": built["Id"],
        "ref": ref,
        "target": target_name,
        "platform": effective_platform,
        "digest": effective_digest,
        "cached": False,
    }


def list_local_images(*, docker_fn: Callable[..., str | None] | None = None) -> list[dict]:
    """Inspect managed `corsi-runtime/*` local Docker images alongside catalog targets."""
    docker_call = docker_fn or _default_docker
    catalog = {item["target"]: item for item in list_images()}
    raw = docker_call(
        "image",
        "ls",
        "--filter",
        "reference=corsi-runtime/*",
        "--format",
        "{{json .}}",
        optional=True,
    )
    installed: list[dict] = []
    if raw:
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                installed.append(json.loads(line))
            except ValueError:
                continue
    return [
        {
            **entry,
            "installed": [
                item for item in installed if str(item.get("Repository", "")).endswith(f"/{spec_target}")
            ],
        }
        for spec_target, entry in catalog.items()
    ]


def prune_unused_images(
    *,
    keep_refs: tuple[str, ...] = (),
    dry_run: bool = False,
    docker_fn: Callable[..., str | None] | None = None,
) -> dict:
    """Remove stale `corsi-runtime/*` images except those in `keep_refs`."""
    docker_call = docker_fn or _default_docker
    keep = set(keep_refs)
    raw = docker_call(
        "image",
        "ls",
        "--filter",
        "reference=corsi-runtime/*",
        "--format",
        "{{.Repository}}:{{.Tag}}",
        optional=True,
    )
    candidates = [
        line.strip()
        for line in (raw or "").splitlines()
        if line.strip() and "<none>" not in line and line.strip() not in keep
    ]
    removed: list[str] = []
    if not dry_run:
        for ref in candidates:
            docker_call("image", "rm", ref, optional=True)
            removed.append(ref)
    return {
        "dry_run": dry_run,
        "candidates": candidates,
        "removed": removed,
    }
