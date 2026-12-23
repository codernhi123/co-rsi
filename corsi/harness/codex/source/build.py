# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit source preparation and isolated, per-candidate build artifacts."""

import asyncio
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from tomllib import loads as load_toml

from corsi.contracts.evaluation import ExecutionUncertain
from corsi.contracts.models import validate_relative_path
from corsi.harness.codex import release_identity
from corsi.harness.project_source import apply_project_delta, file_identity, project_delta
from corsi.substrate.json_io import write_json_atomic
from corsi.substrate.process.command import run_supervised
from corsi.substrate.process.supervision import ProcessRun

TOOLCHAIN = "1.99.1"
BUILDER = f"corsi-codex-source-builder:{TOOLCHAIN}"
PROFILE = "dev-small"
MIN_FREE = 30 * 1024**3
ARTIFACT_PATH = "/opt/corsi-source/codex"


def _command(*argv, timeout=120):
    return subprocess.check_output(argv, text=True, timeout=timeout).strip()


def _disk(directory):
    free = shutil.disk_usage(directory).free
    if free < MIN_FREE:
        raise RuntimeError("Codex source build requires at least 30 GiB free in its workspace")


def _docker():
    executable = shutil.which("docker")
    if executable is None:
        raise ValueError("Codex source preparation and builds require Docker")
    return str(Path(executable).absolute())


def load_environment(directory):
    directory = Path(directory)
    path = directory / "environment.json"
    if not path.is_file():
        raise ValueError("Codex source environment is missing; run explicit agent setup")
    value = json.loads(path.read_bytes())
    if value["release"] != release_identity() or value["toolchain"] != TOOLCHAIN or value["profile"] != PROFILE:
        raise ValueError("Codex source environment release or toolchain identity changed")
    required_dirs = ("upstream", "cargo", "base-target", "artifacts")
    if not all((directory / name).is_dir() for name in required_dirs):
        raise ValueError("Codex source environment is incomplete")
    return value


def _source_identity(source):
    return _command("git", "-C", str(source), "rev-parse", "HEAD")


def _verify_source(source, expected):
    if _source_identity(source) != expected or _command(
        "git", "-C", str(source), "status", "--porcelain", "--untracked-files=all"
    ):
        raise ValueError("Pinned Codex source checkout changed")


def release_lock(source, release):
    """Resolve the release tag's workspace versions without repinning dependencies."""
    workspace = source / "codex-rs"
    version = load_toml((workspace / "Cargo.toml").read_text())["workspace"]["package"]["version"]
    if version != release["version"]:
        raise ValueError("Codex release workspace version differs from the pinned tag")
    names = set()
    for path in workspace.rglob("Cargo.toml"):
        package = load_toml(path.read_text()).get("package")
        if package and package.get("version") == {"workspace": True}:
            names.add(package["name"])
    raw = (workspace / "Cargo.lock").read_text()
    blocks = raw.split("[[package]]")
    for index, block in enumerate(blocks[1:], start=1):
        (package,) = load_toml("[[package]]" + block)["package"]
        if "source" not in package and package["name"] in names and package["version"] == "0.0.0":
            blocks[index] = block.replace('version = "0.0.0"', f'version = "{version}"', 1)
    return "[[package]]".join(blocks).encode()


async def _container(
    image,
    platform,
    source,
    cargo,
    target,
    *,
    online,
    timeout,
    cancelled,
    lockfile=None,
):
    if timeout <= 0:
        raise TimeoutError("Codex source build deadline expired before launch")
    docker = _docker()
    name = "corsi-codex-build-" + uuid.uuid4().hex
    argv = [
        docker,
        "run",
        "--rm",
        "--pull=never",
        "--name",
        name,
        "--platform",
        platform,
        "--cpus",
        "4",
        "--memory",
        "8g",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=512",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--env",
        "HOME=/tmp",
        "--env",
        "CARGO_HOME=/cargo",
        "--env",
        "CARGO_TARGET_DIR=/target",
        "--env",
        "CARGO_NET_GIT_FETCH_WITH_CLI=true",
        "--env",
        "CARGO_HTTP_TIMEOUT=120",
        "--mount",
        f"type=bind,src={source},dst=/work,readonly",
        "--mount",
        f"type=bind,src={cargo},dst=/cargo",
        "--mount",
        f"type=bind,src={target},dst=/target",
        "--workdir",
        "/work/codex-rs",
    ]
    if lockfile is not None:
        argv += ["--mount", f"type=bind,src={lockfile},dst=/work/codex-rs/Cargo.lock,readonly"]
    argv += [
        "--env",
        "RUSTY_V8_ARCHIVE=/cargo/corsi-v8/archive.a.gz",
        "--env",
        "RUSTY_V8_SRC_BINDING_PATH=/cargo/corsi-v8/binding.rs",
    ]
    proxy = os.environ.get("CORSI_CODEX_BUILD_PROXY", "") if online else ""
    if proxy:
        url = urllib.parse.urlsplit(proxy)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("Codex build proxy must be an HTTP(S) URL without credentials")
        if url.username or url.password:
            raise ValueError("Codex build proxy must be an HTTP(S) URL without credentials")
    # Docker CLI can otherwise inject proxy values from its own user config.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "FTP_PROXY", "NO_PROXY"):
        value = proxy if key in ("HTTP_PROXY", "HTTPS_PROXY") else ""
        argv += ["--env", f"{key}={value}", "--env", f"{key.lower()}={value}"]
    if not online:
        argv += ["--network", "none"]
    argv += [
        image,
        "timeout",
        "--kill-after=10",
        str(max(1, int(timeout))),
        "cargo",
        "+" + TOOLCHAIN,
        "build",
        "--locked",
        "--profile",
        PROFILE,
        "--jobs",
        "4",
        "--bin",
        "codex",
    ]
    if not online:
        argv += ["--offline"]
    started = time.monotonic()
    initial_free = minimum_free = shutil.disk_usage(target).free
    process = ProcessRun()
    job = asyncio.create_task(
        process.execute(
            argv,
            b"",
            cwd=target,
            env=os.environ.copy(),
            timeout=timeout,
            output_limit=1024 * 1024,
        )
    )
    try:
        while not job.done():
            if cancelled():
                raise asyncio.CancelledError()
            _disk(target)
            minimum_free = min(minimum_free, shutil.disk_usage(target).free)
            await asyncio.wait({job}, timeout=1)
        stdout, stderr = await job
        (target / "corsi-build.log").write_bytes(stdout + stderr)
        if process.process.returncode or process.cleanup_error:
            raise RuntimeError("Codex source build failed: " + stderr.decode(errors="replace")[-4000:])
        return dict(
            elapsed_seconds=round(time.monotonic() - started, 3),
            observed_peak_disk_delta_bytes=initial_free - minimum_free,
            jobs=4,
        )
    finally:
        if not job.done():
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        # Removing the CLI process alone does not stop a running Docker build.
        cleanup = await asyncio.create_subprocess_exec(
            docker, "rm", "-f", name, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            _, error = await asyncio.wait_for(cleanup.communicate(), timeout=30)
        except TimeoutError as exc:
            cleanup.kill()
            await cleanup.wait()
            raise ExecutionUncertain(f"Codex build container cleanup timed out: {name}") from exc
        if cleanup.returncode and b"No such container" not in error:
            raise ExecutionUncertain(f"Codex build container cleanup could not be confirmed: {name}")


def _stage_v8(source, cargo, architecture, cached=None):
    """Use the upstream release's verified V8 archive and bindings, also offline."""
    (index,) = (source / "third_party" / "v8").glob("rusty_v8_*_release_manifests.sha256")
    version = index.name.removeprefix("rusty_v8_").removesuffix("_release_manifests.sha256").replace("_", ".")
    locks = index.with_name(f"rusty_v8_{version.replace('.', '_')}.sha256")
    checksums = {}
    for line in locks.read_text().splitlines():
        value, name = line.split()
        checksums[name] = value
    output = cargo / "corsi-v8"
    output.mkdir(exist_ok=True)
    suffix = f"ptrcomp_sandbox_release_{architecture}-unknown-linux-gnu"
    for asset, local in (
        (f"librusty_v8_{suffix}.a.gz", "archive.a.gz"),
        (f"src_binding_{suffix}.rs", "binding.rs"),
    ):
        expected = checksums.get(asset)
        if expected is None:
            raise ValueError(f"Missing checksum for {asset} in {locks.name}")
        path = output / local
        if path.is_file() and binary_sha256(path) == expected:
            continue
        if cached is not None and (cached / local).is_file():
            shutil.copyfile(cached / local, path)
        else:
            url = f"https://github.com/openai/codex/releases/download/rusty-v8-v{version}/{asset}"
            with (
                urllib.request.urlopen(url, timeout=60) as response,
                path.open("wb") as stream,
            ):
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    _disk(output)
                    stream.write(chunk)
        if binary_sha256(path) != expected:
            raise ValueError("Codex V8 dependency differs from upstream checksum")


def setup_environment(directory, *, source_cache=None, offline=False, cancelled=lambda: False):
    """Fetch only the pinned stable release and prepare a trusted build cache."""
    directory = Path(directory).resolve()
    uncertain = directory / "build-uncertain.txt"
    if uncertain.exists():
        raise ExecutionUncertain(uncertain.read_text())
    if (directory / "environment.json").exists():
        identity = load_environment(directory)
        baseline = directory / "base-target" / PROFILE / "codex"
        if binary_sha256(baseline) != identity["baseline_binary_sha256"]:
            raise ValueError("Prepared Codex baseline binary identity changed")
        return dict(identity, directory=str(directory))
    if offline:
        raise ValueError("Offline setup requires an already prepared Codex source environment")
    source_cache = Path(source_cache).resolve() if source_cache is not None else None
    for parent in (directory, *directory.parents):
        if (parent / "AGENTS.md").is_file() and (parent / "pyproject.toml").is_file():
            raise ValueError("Prepare Codex source outside the CO-RSI checkout")
    _disk(directory.parent)
    release = release_identity()
    docker = _docker()
    architecture = _command(docker, "info", "--format", "{{.Architecture}}")
    platform = {"aarch64": "linux/arm64", "x86_64": "linux/amd64"}.get(architecture)
    if platform is None:
        raise ValueError("Unsupported Docker architecture for Codex source builds")
    try:
        image = json.loads(_command(docker, "image", "inspect", BUILDER))[0]
    except subprocess.CalledProcessError as exc:
        raise ValueError("Build the dedicated Codex source builder image before agent setup") from exc
    if image["Os"] + "/" + image["Architecture"] != platform:
        raise ValueError("Local Codex builder platform differs from Docker's native platform")
    image = image["Id"]
    directory.mkdir(mode=0o700, exist_ok=True)
    source = directory / "upstream"
    if directory.stat().st_mode & 0o077:
        raise ValueError("Codex source environment directory must be private (0700)")
    if not source.exists() and any(directory.iterdir()):
        raise ValueError("Existing directory is not a Codex source environment")
    if source.exists():
        _verify_source(source, release["commit"])
    elif source_cache is None:
        source.mkdir()
        _command("git", "init", "-q", str(source))
        run_supervised(
            ["git", "-C", source, "fetch", "--depth", "1", release["repository"], f"refs/tags/{release['tag']}"],
            timeout=300,
            cancelled=cancelled,
        )
        _command("git", "-C", str(source), "checkout", "--detach", "FETCH_HEAD")
    else:
        cached = source_cache / "upstream"
        _verify_source(cached, release["commit"])
        _command("git", "clone", "--local", "--no-hardlinks", str(cached), str(source))
        _command("git", "-C", str(source), "checkout", "--detach", release["commit"])
    _verify_source(source, release["commit"])
    (directory / "cargo").mkdir(exist_ok=True)
    (directory / "base-target").mkdir(exist_ok=True)
    (directory / "artifacts").mkdir(exist_ok=True)
    _stage_v8(
        source,
        directory / "cargo",
        architecture,
        cached=source_cache / "cargo" / "corsi-v8" if source_cache is not None else None,
    )
    lockfile = directory / "release-Cargo.lock"
    lock_content = release_lock(source, release)
    inputs = dict(
        release=release,
        toolchain=TOOLCHAIN,
        platform=platform,
        builder_image=image,
        profile=PROFILE,
        lock_sha256=hashlib.sha256(lock_content).hexdigest(),
    )
    saved = directory / "build-inputs.json"
    with (directory / "artifacts" / "build.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Codex source environment is already building") from exc
        if uncertain.exists():
            raise ExecutionUncertain(uncertain.read_text())
        if saved.exists() and json.loads(saved.read_bytes()) != inputs:
            raise ValueError("Codex source preparation inputs changed; use a new directory")
        saved.write_text(json.dumps(inputs))
        lockfile.write_bytes(lock_content)
        try:
            metrics = asyncio.run(
                _container(
                    image,
                    platform,
                    source,
                    directory / "cargo",
                    directory / "base-target",
                    online=True,
                    timeout=3600,
                    cancelled=cancelled,
                    lockfile=lockfile,
                )
            )
        except asyncio.CancelledError as exc:
            raise InterruptedError("Codex source preparation cancelled") from exc
        except ExecutionUncertain as error:
            uncertain.write_text(str(error))
            raise
        baseline = directory / "base-target" / PROFILE / "codex"
        identity = dict(inputs, baseline_binary_sha256=binary_sha256(baseline))
        (directory / "baseline-build.json").write_text(json.dumps(metrics))
        metadata = directory / "environment.json.tmp"
        metadata.write_text(json.dumps(identity))
        metadata.replace(directory / "environment.json")
    return dict(identity, directory=str(directory), baseline_build=metrics)


def binary_sha256(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Codex source artifact is missing")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


_COPY_WORKSPACE = """
import shutil
import subprocess
import sys

if sys.argv[1] == "project":
    subprocess.run(["git", "clone", "--no-hardlinks", *sys.argv[2:4]], check=True)
    sys.argv = sys.argv[:2] + sys.argv[4:]

for origin, destination in zip(sys.argv[2::2], sys.argv[3::2], strict=True):
    shutil.copytree(origin, destination, symlinks=True)
"""


async def _copy_workspace(directory, stage, deadline, *, fresh_target=False):
    if deadline <= time.monotonic():
        raise TimeoutError("Codex candidate build deadline expired before staging")
    process = ProcessRun()
    pairs = (("upstream", "source"), ("cargo", "cargo"))
    if fresh_target:
        (stage / "target").mkdir()
    else:
        pairs += (("base-target", "target"),)
    copy = asyncio.create_task(
        process.execute(
            [
                sys.executable,
                "-I",
                "-c",
                _COPY_WORKSPACE,
                "project" if fresh_target else "legacy",
                *(str(path) for origin, destination in pairs for path in (directory / origin, stage / destination)),
            ],
            b"",
            cwd=stage,
            env=os.environ.copy(),
            timeout=deadline - time.monotonic(),
            output_limit=65536,
        )
    )
    try:
        while not copy.done():
            _disk(stage)
            await asyncio.wait({copy}, timeout=1)
        _, error = await copy
    finally:
        if not copy.done():
            copy.cancel()
            try:
                await copy
            except asyncio.CancelledError:
                pass
    if process.process.returncode:
        raise RuntimeError("Could not stage Codex build workspace: " + error.decode(errors="replace"))


def _published_artifact(receipt, binary, key):
    identity = receipt.with_suffix(".identity.json")
    if not receipt.exists():
        if identity.exists() or receipt.with_suffix(".metrics.json").exists():
            raise ValueError("Previously published Codex source artifact receipt is missing")
        return None
    recorded = json.loads(receipt.read_bytes())
    if recorded != {"key": key, "sha256": binary_sha256(binary)}:
        raise ValueError("Codex source artifact digest or identity changed")
    if identity.exists() and json.loads(identity.read_bytes()) != recorded:
        raise ValueError("Codex source artifact differs from recorded publication identity")
    return recorded


async def candidate_artifact(directory, identity, files, content=None, *, timeout, complete=False, project=False):
    from corsi.harness.codex.source import SESSION_DIR, is_session_source

    if project:
        build_inputs = dict(build=identity, project_tree=file_identity(files), project_recipe=1)
    else:
        if isinstance(files, str):
            files = {files: content}
        if not files:
            raise ValueError("Codex source artifact requires at least one session module")
        for path in files:
            validate_relative_path(path)
            if not is_session_source(path):
                raise ValueError("Codex source artifact cannot overlay " + path)
        source_digests = {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}
        if complete:
            build_inputs = dict(build=identity, session_tree=source_digests)
        elif len(source_digests) == 1:
            # Archived source runs may already have a published single-module artifact.
            path, digest = next(iter(source_digests.items()))
            build_inputs = dict(build=identity, path=path, source_sha256=digest)
        else:
            build_inputs = dict(build=identity, source_files=source_digests)
    directory = Path(directory)
    if load_environment(directory) != identity:
        raise ValueError("Frozen Codex source environment identity changed")
    lockfile = directory / "release-Cargo.lock"
    lock_digest = identity.get("lock_sha256")
    if lock_digest is not None and binary_sha256(lockfile) != lock_digest:
        raise ValueError("Frozen Codex release lockfile identity changed")
    key = hashlib.sha256(
        json.dumps(
            build_inputs,
            sort_keys=True,
        ).encode()
    ).hexdigest()
    root = directory / "artifacts"
    receipt = root / (key + ".json")
    binary = root / (key + ".codex")
    uncertain = directory / "build-uncertain.txt"
    if uncertain.exists():
        raise ExecutionUncertain(uncertain.read_text())
    recorded = _published_artifact(receipt, binary, key)
    if recorded is not None:
        return recorded
    started = time.monotonic()
    deadline = started + timeout
    initial_free = shutil.disk_usage(directory).free
    # Keep at most one full dependency/cache copy per environment.
    with (root / "build.lock").open("a") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Timed out waiting for Codex candidate build") from exc
                await asyncio.sleep(0.1)
        if uncertain.exists():
            raise ExecutionUncertain(uncertain.read_text())
        recorded = _published_artifact(receipt, binary, key)
        if recorded is not None:
            return recorded
        if binary.exists():
            raise ValueError("Codex source artifact receipt is missing")
        _disk(directory)
        upstream = (directory / "upstream").resolve()
        _verify_source(upstream, identity["release"]["commit"])
        stage = Path(tempfile.mkdtemp(prefix="build-", dir=directory))
        try:
            removed = []
            if complete and not project:
                for path in (upstream / SESSION_DIR).rglob("*.rs"):
                    if path.is_file() and not path.is_symlink():
                        relative = path.relative_to(upstream).as_posix()
                        if relative not in files:
                            removed.append(relative)
            if project:
                removed, overlays = project_delta(upstream, files)
                changed = bool(removed or overlays)
            else:
                changed = bool(removed) or any(
                    not (upstream / path).is_file() or (upstream / path).read_bytes() != data
                    for path, data in files.items()
                )
            build_metrics = None
            if changed:
                copy_options = {"fresh_target": True} if project else {}
                await _copy_workspace(directory, stage, deadline, **copy_options)
                source, cargo, target = (stage / name for name in ("source", "cargo", "target"))
                build_lock = lockfile if lock_digest is not None else None
                if project:
                    apply_project_delta(source, removed, overlays)
                    if "codex-rs/Cargo.lock" in overlays or "codex-rs/Cargo.lock" in removed:
                        build_lock = None
                else:
                    for path in removed:
                        (source / path).unlink()
                    for path, data in files.items():
                        destination = source / path
                        if destination.resolve() != destination:
                            raise ValueError("Codex source artifact cannot overlay a symbolic link: " + path)
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.write_bytes(data)
                _disk(directory)
                build_metrics = await _container(
                    identity["builder_image"],
                    identity["platform"],
                    source,
                    cargo,
                    target,
                    online=False,
                    timeout=deadline - time.monotonic(),
                    cancelled=lambda: False,
                    lockfile=build_lock,
                )
            else:
                target = directory / "base-target"
            result = target / PROFILE / "codex"
            digest = binary_sha256(result)
            if not changed and digest != identity["baseline_binary_sha256"]:
                raise ValueError("Prepared Codex baseline binary identity changed")
            metrics = dict(
                build=build_metrics,
                artifact_bytes=result.stat().st_size,
                preparation_seconds=round(time.monotonic() - started, 3),
                observed_workspace_disk_delta_bytes=initial_free - shutil.disk_usage(directory).free,
            )
            (stage / "metrics.json").write_text(json.dumps(metrics))
            ready = stage / "codex"
            shutil.copyfile(result, ready)
            ready.chmod(0o555)
            recorded = dict(key=key, sha256=digest)
            write_json_atomic(receipt.with_suffix(".identity.json"), recorded)
            ready.replace(binary)
            manifest = stage / "receipt.json"
            manifest.write_text(json.dumps(recorded))
            manifest.replace(receipt)
            (stage / "metrics.json").replace(root / (key + ".metrics.json"))
            return recorded
        except ExecutionUncertain as error:
            uncertain.write_text(str(error))
            raise
        finally:
            if not uncertain.exists():
                shutil.rmtree(stage)
