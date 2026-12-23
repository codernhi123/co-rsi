# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare a fixed upstream checkout and build isolated Node candidate artifacts."""

import asyncio
import fcntl
import hashlib
import json
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from corsi.contracts.evaluation import ExecutionUncertain
from corsi.harness.project_source import apply_project_delta, file_identity, project_delta
from corsi.harness.source_artifact import sha256_file
from corsi.substrate.json_io import load_json_strict, write_json_atomic
from corsi.substrate.process.command import run_supervised
from corsi.substrate.process.supervision import ProcessRun

MIN_FREE = 15 * 1024**3
JOBS = 6


@dataclass(frozen=True)
class NodeSourceRecipe:
    name: str
    label: str
    builder: str
    script: Path
    core_file: str
    release_identity: Callable
    load_environment: Callable


def _disk(path, label):
    free = shutil.disk_usage(path).free
    if free < MIN_FREE:
        raise RuntimeError(f"{label} source build needs at least 15 GiB of workspace headroom")
    return free


def _command(argv, *, cancelled=lambda: False):
    return run_supervised(argv, timeout=300, cancelled=cancelled)


def _verify_source(directory, release, label):
    if _command(["git", "-C", directory, "rev-parse", "HEAD"]) != release["commit"] or _command(
        ["git", "-C", directory, "status", "--porcelain", "--untracked-files=all"]
    ):
        raise ValueError(f"{label} source checkout differs from the pinned official commit")


def _publish(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, sort_keys=True))
    temporary.replace(path)


async def _build(recipe, image, source, store, product, *, prepare, timeout, cancelled, project=False):
    if timeout <= 0:
        raise TimeoutError(f"{recipe.label} build deadline expired before launch")
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError(f"{recipe.label} source builds require Docker")
    name = f"corsi-{recipe.name}-build-{uuid.uuid4().hex}"
    argv = [
        docker,
        "run",
        "--rm",
        "--pull=never",
        "--name",
        name,
        "--cpus",
        str(JOBS),
        "--memory",
        "12g",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=512",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-w",
        "/source",
        "-e",
        "HOME=/tmp",
        "-e",
        "CI=1",
        "-e",
        "XDG_CACHE_HOME=/store/cache",
        "-e",
        "NODE_OPTIONS=--max-old-space-size=8192",
        "--mount",
        f"type=bind,source={source},target=/source",
        "--mount",
        f"type=bind,source={store},target=/store",
        "--mount",
        f"type=bind,source={product},target=/product",
        "--mount",
        f"type=bind,source={recipe.script},target=/build.sh,readonly",
    ]
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"):
        argv.extend(("-e", key + "=", "-e", key.lower() + "="))
    if not prepare:
        argv += [
            "--network",
            "none",
            "-e",
            "npm_config_verify_deps_before_run=false",
            "-e",
            "npm_config_offline=true",
        ]
    argv += [image, "timeout", "--kill-after=10", str(max(1, int(timeout)))]
    if project:
        install = {
            "dsh": "pnpm install --offline --frozen-lockfile --store-dir /store",
            "pi": "npm ci --offline --ignore-scripts --no-audit --no-fund --cache /store/npm",
        }[recipe.name]
        argv += ["sh", "-ec", install + "\nexec sh /build.sh"]
    else:
        argv += ["sh", "/build.sh"]
    if prepare:
        argv.append("prepare")
    process = ProcessRun()
    started = time.monotonic()
    free = minimum = _disk(source, recipe.label)
    task = asyncio.create_task(
        process.execute(
            argv,
            b"",
            cwd=product,
            env=os.environ.copy(),
            timeout=timeout,
            output_limit=2 * 1024 * 1024,
        )
    )
    try:
        while not task.done():
            if cancelled():
                raise asyncio.CancelledError()
            minimum = min(minimum, _disk(source, recipe.label))
            await asyncio.wait({task}, timeout=1)
        stdout, stderr = await task
        (product / "build.log").write_bytes(stdout + stderr)
        if process.process.returncode or process.cleanup_error:
            summary = (stdout[-2500:] + stderr[-1500:]).decode(errors="replace")
            raise RuntimeError(f"{recipe.label} source build failed: " + summary)
        return dict(
            elapsed_seconds=round(time.monotonic() - started, 3),
            jobs=JOBS,
            observed_peak_disk_delta_bytes=free - minimum,
        )
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        cleanup = await asyncio.create_subprocess_exec(
            docker,
            "rm",
            "-f",
            name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, error = await asyncio.wait_for(cleanup.communicate(), timeout=30)
        except TimeoutError as exc:
            cleanup.kill()
            await cleanup.wait()
            raise ExecutionUncertain(f"{recipe.label} source builder cleanup could not be confirmed") from exc
        if cleanup.returncode and b"No such container" not in error:
            raise ExecutionUncertain(f"{recipe.label} source builder cleanup could not be confirmed")


def setup_environment(recipe, directory, *, source_cache=None, offline=False, cancelled=lambda: False):
    """Explicitly prepare the selected official upstream baseline."""
    directory = Path(directory).resolve()
    for parent in (directory, *directory.parents):
        if (parent / "AGENTS.md").is_file() and (parent / "pyproject.toml").is_file():
            raise ValueError(f"Prepare {recipe.label} source outside the CO-RSI worktree")
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        raise ValueError(f"{recipe.label} source directory must be private (0700)")
    _disk(directory, recipe.label)
    uncertain = directory / "build-uncertain.txt"
    with (directory / "setup.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"{recipe.label} source environment is already preparing") from exc
        if uncertain.exists():
            raise ExecutionUncertain(uncertain.read_text())
        if (directory / "environment.json").is_file():
            identity = recipe.load_environment(directory)
            if sha256_file(directory / "baseline.tar.gz") != identity["baseline_sha256"]:
                raise ValueError(f"Prepared {recipe.label} source baseline artifact differs from receipt")
            return dict(identity, directory=str(directory))
        if offline:
            raise ValueError(f"Offline setup requires an already prepared {recipe.label} source environment")
        image_data = json.loads(_command(["docker", "image", "inspect", recipe.builder]))[0]
        arch = _command(["docker", "info", "--format", "{{.Architecture}}"])
        architecture = {"aarch64": "arm64", "x86_64": "amd64"}.get(arch)
        if image_data["Os"] != "linux" or image_data["Architecture"] != architecture:
            raise ValueError(f"{recipe.label} source builder must match the native Docker architecture")
        release = recipe.release_identity()
        source = directory / "upstream"
        if not source.exists():
            stage = Path(tempfile.mkdtemp(prefix="fetch-", dir=directory))
            try:
                checkout = stage / "checkout"
                if source_cache is None:
                    _command(["git", "init", "-q", checkout])
                    _command(
                        [
                            "git",
                            "-C",
                            checkout,
                            "fetch",
                            "--depth",
                            "1",
                            release["repository"],
                            f"refs/tags/{release['tag']}",
                        ],
                        cancelled=cancelled,
                    )
                    _command(["git", "-C", checkout, "checkout", "--detach", "FETCH_HEAD"])
                else:
                    cache = Path(source_cache).resolve() / "upstream"
                    _verify_source(cache, release, recipe.label)
                    _command(["git", "clone", "--no-hardlinks", cache, checkout])
                _verify_source(checkout, release, recipe.label)
                checkout.rename(source)
                for path in (source, *source.rglob("*")):
                    if not path.is_symlink():
                        path.chmod(path.stat().st_mode & ~0o222)
            finally:
                shutil.rmtree(stage)
        _verify_source(source, release, recipe.label)
        stage = Path(tempfile.mkdtemp(prefix="prepare-", dir=directory))
        try:
            prepared, store, product = (stage / name for name in ("prepared", "store", "product"))
            _command(["git", "clone", "--no-hardlinks", source, prepared], cancelled=cancelled)
            cached_store = Path(source_cache).resolve() / "store" if source_cache is not None else None
            if cached_store is not None and cached_store.is_dir():
                _command(["cp", "-pRP", cached_store.resolve(strict=True), store], cancelled=cancelled)
            else:
                store.mkdir()
            product.mkdir()
            metrics = asyncio.run(
                _build(
                    recipe, image_data["Id"], prepared, store, product, prepare=True, timeout=3600, cancelled=cancelled
                )
            )
            artifact = product / "runtime.tar.gz"
            identity = dict(
                release=release,
                builder=image_data["Id"],
                platform=f"linux/{architecture}",
                build_script=sha256_file(recipe.script),
                baseline_sha256=sha256_file(artifact),
            )
            (directory / "artifacts").mkdir(exist_ok=True)
            artifact.replace(directory / "baseline.tar.gz")
            prepared.rename(directory / "prepared")
            store.rename(directory / "store")
            (product / "build.log").replace(directory / "baseline-build.log")
            _publish(directory / "baseline-metrics.json", metrics)
            _publish(directory / "environment.json", identity)
            return dict(identity, directory=str(directory), baseline_build=metrics)
        except ExecutionUncertain as error:
            uncertain.write_text(str(error))
            raise
        except asyncio.CancelledError as error:
            raise InterruptedError(f"{recipe.label} source preparation cancelled") from error
        finally:
            if not uncertain.exists():
                shutil.rmtree(stage)


def _published(identity_path, receipt, artifact, key, label):
    def present(path):
        return path.exists() or path.is_symlink()

    if not present(receipt) and not present(artifact):
        legacy_evidence = (receipt.with_suffix(".metrics.json"), receipt.with_suffix(".build.log"))
        if present(identity_path) or any(present(path) for path in legacy_evidence):
            raise ValueError(f"Previously published {label} source artifact is missing; restore it")
        return None
    if receipt.is_symlink() or not receipt.is_file():
        raise ValueError(f"{label} source artifact receipt is missing")
    actual = dict(key=key, sha256=sha256_file(artifact))
    if load_json_strict(receipt.read_bytes()) != actual:
        raise ValueError(f"{label} source artifact differs from publication receipt")
    if present(identity_path):
        if identity_path.is_symlink() or load_json_strict(identity_path.read_bytes()) != actual:
            raise ValueError(f"{label} source artifact differs from recorded publication identity")
    else:
        # Adopt intact publications created before identities were kept separately.
        write_json_atomic(identity_path, actual)
    return actual


async def _stage_candidate(recipe, stage, deadline, argv):
    copy = ProcessRun()
    _, stderr = await copy.execute(
        argv,
        b"",
        cwd=stage,
        env=os.environ.copy(),
        timeout=deadline - time.monotonic(),
        output_limit=65536,
    )
    if copy.process.returncode or copy.cleanup_error:
        raise RuntimeError(f"{recipe.label} candidate workspace copy failed: " + stderr.decode())


async def candidate_artifact(recipe, directory, identity, content, timeout):
    if recipe.load_environment(directory) != identity:
        raise ValueError(f"Frozen {recipe.label} source environment identity changed")
    project = not isinstance(content, bytes)
    if project:
        inputs = dict(build=identity, project_tree=file_identity(content), project_recipe=1)
    else:
        inputs = dict(build=identity, path=recipe.core_file, source_sha256=hashlib.sha256(content).hexdigest())
    key = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    root = directory / "artifacts"
    receipt, artifact = root / (key + ".json"), root / (key + ".tar.gz")
    uncertain = directory / "build-uncertain.txt"
    deadline = time.monotonic() + timeout
    with (root / "build.lock").open("a") as lock:
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{recipe.label} candidate build deadline expired")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.1)
        if uncertain.exists():
            raise ExecutionUncertain(uncertain.read_text())
        identities = directory / "artifact-identities"
        if identities.is_symlink():
            raise ValueError(f"{recipe.label} source artifact identity directory must be local")
        identities.mkdir(mode=0o700, exist_ok=True)
        identity_path = identities / receipt.name
        saved = _published(identity_path, receipt, artifact, key, recipe.label)
        if saved is not None:
            return saved
        _disk(directory, recipe.label)
        stage = Path(tempfile.mkdtemp(prefix="candidate-", dir=directory))
        try:
            upstream = (directory / "upstream").resolve()
            if project:
                await asyncio.to_thread(_verify_source, upstream, identity["release"], recipe.label)
                removed, changed = project_delta(upstream, content)
                unchanged = not (removed or changed)
            else:
                unchanged = content == (upstream / recipe.core_file).read_bytes()
            if unchanged:
                origin = directory / "baseline.tar.gz"
                if sha256_file(origin) != identity["baseline_sha256"]:
                    raise ValueError(f"Prepared {recipe.label} baseline artifact differs from receipt")
                metrics = None
            else:
                source, store, product = (stage / name for name in ("source", "store", "product"))
                if project:
                    await _stage_candidate(
                        recipe,
                        stage,
                        deadline,
                        ["git", "clone", "--no-hardlinks", str(upstream), str(source)],
                    )
                    if recipe.name == "pi":
                        hydrated = source / "packages/ai/src/providers/data"
                        hydrated.parent.mkdir(parents=True, exist_ok=True)
                        await _stage_candidate(
                            recipe,
                            stage,
                            deadline,
                            ["cp", "-pRP", str(directory / "prepared/packages/ai/src/providers/data"), str(hydrated)],
                        )
                    await _stage_candidate(
                        recipe,
                        stage,
                        deadline,
                        ["cp", "-pRP", str(directory / "store"), str(stage)],
                    )
                    apply_project_delta(source, removed, changed)
                else:
                    await _stage_candidate(
                        recipe,
                        stage,
                        deadline,
                        [
                            "cp",
                            "-pRP",
                            str(directory / "prepared"),
                            str(directory / "store"),
                            str(stage),
                        ],
                    )
                    (stage / "prepared").rename(source)
                    (source / recipe.core_file).write_bytes(content)
                product.mkdir()
                build_options = {"project": True} if project else {}
                metrics = await _build(
                    recipe,
                    identity["builder"],
                    source,
                    store,
                    product,
                    prepare=False,
                    timeout=deadline - time.monotonic(),
                    cancelled=lambda: False,
                    **build_options,
                )
                origin = product / "runtime.tar.gz"
                (product / "build.log").replace(root / (key + ".build.log"))
            descriptor = dict(key=key, sha256=sha256_file(origin))
            staged = stage / "artifact.tar.gz"
            shutil.copyfile(origin, staged)
            staged.chmod(0o444)
            # Commit the identity before exposing the artifact. An interrupted
            # publication must fail closed rather than create a second identity.
            write_json_atomic(identity_path, descriptor)
            staged.replace(artifact)
            _publish(receipt, descriptor)
            _publish(root / (key + ".metrics.json"), dict(build=metrics, bytes=artifact.stat().st_size))
            return descriptor
        except ExecutionUncertain as error:
            uncertain.write_text(str(error))
            raise
        finally:
            if not uncertain.exists():
                shutil.rmtree(stage)
