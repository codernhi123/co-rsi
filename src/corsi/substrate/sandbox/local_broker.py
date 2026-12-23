# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare a shared, authenticated Experiment Broker on the local Docker Engine."""

import csv
import hashlib
import hmac
import http.client
import io
import json
import logging
import os
import re
import secrets
import shutil
import socket
import stat
import sys
import time
from contextlib import contextmanager, nullcontext
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from filelock import lock_descriptor

from corsi.substrate.process.command import run, run_binary, run_supervised
from corsi.substrate.sandbox.client import BrokerClient, SandboxError
from corsi.substrate.sandbox.payload import TRANSPORT

TARGETS = {
    "corsi-corsi:latest": "framework",
    "corsi-codex:latest": "codex",
    "corsi-codex:0.172.0": "codex",
    "corsi-dsh:0.2.2rc2": "dsh",
    "corsi-pi:1.6.0": "pi",
    "corsi-claude:2.1.332": "claude",
    "corsi-jiuwenswarm:latest": "jiuwenswarm",
}
LABEL = "org.corsi.local-broker"
SOURCE = Path(__file__).resolve().parents[4]
DOCKERFILE = Path("containers/agents/Dockerfile")


def docker(*args, optional=False):
    try:
        result = run(["docker", *args], timeout=15)
    except FileNotFoundError:
        raise RuntimeError("Docker CLI is required for a local Broker") from None
    if (result["code"] and not optional) or result["timed_out"]:
        raise RuntimeError(f"Docker {args[0]} failed. Check the local Docker Engine and its permissions.")
    return result["stdout"].strip() if result["code"] == 0 else None


def engine():
    if sys.platform == "win32":
        raise RuntimeError("Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker")
    endpoint = os.environ.get("DOCKER_HOST")
    if not endpoint or os.environ.get("DOCKER_CONTEXT"):
        endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    unix = endpoint and endpoint.startswith("unix:///")
    if not unix:
        raise RuntimeError(
            "Automatic Broker setup requires a local Unix socket. For a remote Engine, configure an external Broker."
        )
    value = json.loads(docker("info", "--format", "{{json .}}"))
    arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(value["Architecture"], value["Architecture"])
    if value["OSType"] != "linux":
        raise RuntimeError(
            "Automatic Broker setup requires Linux containers. "
            "Switch Docker Desktop to Linux containers or configure an external Broker."
        )
    if arch not in {"amd64", "arm64"} or not value.get("ID"):
        raise RuntimeError("Automatic Broker setup requires an identified Linux amd64 or arm64 Engine")
    desktop = value.get("OperatingSystem") == "Docker Desktop"
    socket_path = "/var/run/docker.sock" if desktop or sys.platform == "darwin" else endpoint.removeprefix("unix://")
    return value["ID"], "linux/" + arch, socket_path


def source_root():
    return SOURCE if (SOURCE / "src/corsi").is_dir() else None


def source_inputs(root):
    directories = ("src", "library", "apps", "adapters", "config", "examples")
    files = (
        "pyproject.toml",
        "uv.lock",
        "LICENSE",
        "Third_Party_Open_Source_Software_Notice.txt",
        ".dockerignore",
        DOCKERFILE.as_posix(),
    )
    for name in files:
        entry = root / name
        if not entry.is_file() or entry.is_symlink():
            raise RuntimeError(f"Required CO-RSI Docker build input is missing or not a regular file: {name}")
        yield Path(name)

    excluded_directories = {".cache", ".git", ".paper_cache", ".venv", ".venvs", "__pycache__", "local_runs"}
    for name in directories:
        entry = root / name
        if not entry.is_dir() or entry.is_symlink():
            raise RuntimeError(f"Required CO-RSI Docker build input is missing or not a directory: {name}")
    for entries in _source_tree_paths(root, directories).values():
        for relative in sorted(entries):
            if excluded_directories.intersection(relative.parts):
                continue
            path = root / relative
            if path.suffix == ".pyc" or not path.is_file():
                continue
            if any((root / component).is_symlink() for component in (relative, *relative.parents)):
                continue
            if path.name.endswith(".local.yaml") or path.name in {"grading.ssh.yaml", ".env"}:
                continue
            if path.name.startswith(".env.") and path.name != ".env.example":
                continue
            yield relative


def _source_tree_paths(root, directories):
    if not (root / ".git").exists():
        return {name: [path.relative_to(root) for path in (root / name).rglob("*")] for name in directories}
    result = run_binary(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *directories],
        cwd=root,
        timeout=15,
    )
    if result["timed_out"] or result["code"]:
        raise RuntimeError("Cannot enumerate CO-RSI Docker build inputs from the source checkout")
    entries = {name: set() for name in directories}
    for raw in result["stdout"].split(b"\0"):
        if not raw:
            continue
        relative = Path(os.fsdecode(raw))
        directory = relative.parts[0] if relative.parts else ""
        if relative.is_absolute() or ".." in relative.parts or directory not in entries:
            raise RuntimeError("Invalid CO-RSI Docker build input from Git")
        entries[directory].add(relative)
    return entries


def source_digest(root):
    digest = hashlib.sha256()
    for path in source_inputs(root):
        source = root / path
        digest.update(path.as_posix().encode() + b"\0")
        digest.update((source.stat().st_mode & 0o777).to_bytes(2, "big"))
        digest.update(hashlib.sha256(source.read_bytes()).digest())
    return digest.hexdigest()


def inspect_image(ref):
    raw = docker("image", "inspect", ref, optional=True)
    return json.loads(raw)[0] if raw else None


def image(target, platform, root, digest, cancelled, offline, *, probe):
    release = version("corsi")
    suffix = platform.replace("/", "-")
    # Prefer an explicitly preloaded native runtime. Keep the existing
    # amd64 build fallback when the pinned ARM64 image is absent.
    native = None
    if target == "jiuwenswarm" and platform == "linux/arm64" and root:
        native = inspect_image(f"corsi-runtime/jiuwenswarm:{digest[:32]}-{suffix}")
    if target == "jiuwenswarm" and platform != "linux/amd64" and native is None:
        platform, suffix = "linux/amd64", "linux-amd64"
    repository = os.environ.get("CORSI_IMAGE_REPOSITORY", "").rstrip("/")
    ref = (
        f"corsi-runtime/{target}:{digest[:32]}-{suffix}"
        if root
        else f"{repository + '/' if repository else ''}corsi-runtime-{target}:{release}-{suffix}"
    )
    candidate = native if native is not None else inspect_image(ref)
    if candidate is None:
        if root:
            docker("buildx", "version")
        can_prepare = root or (repository and not offline)
        if probe and can_prepare:
            return None
        if root:
            with TemporaryDirectory(prefix="corsi-build-") as directory:
                context = Path(directory)
                for path in source_inputs(root):
                    destination = context / path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(root / path, destination)
                if source_digest(context) != digest:
                    raise RuntimeError("CO-RSI sources changed during build preparation. Retry with stable sources.")
                build_contexts = []
                source_cache = os.environ.get("CORSI_JIUWENSWARM_SOURCE_CACHE")
                if target == "jiuwenswarm" and source_cache:
                    cache_dir = Path(source_cache).expanduser().resolve()
                    if not (cache_dir / "jiuwenswarm").is_dir():
                        raise RuntimeError(
                            f"JiuwenSwarm source cache is missing its jiuwenswarm repository: {cache_dir}"
                        )
                    build_contexts = ["--build-context", f"jiuwenswarm-source-cache={cache_dir}"]
                run_supervised(
                    [
                        "docker",
                        "build",
                        "--platform",
                        platform,
                        "--target",
                        target,
                        "--file",
                        context / DOCKERFILE,
                        "--label",
                        f"org.corsi.source={digest}",
                        "--label",
                        f"org.opencontainers.image.version={release}",
                        "--tag",
                        ref,
                        *build_contexts,
                        context,
                    ],
                    timeout=3600,
                    cancelled=cancelled,
                )
        else:
            if not repository or offline:
                raise RuntimeError(f"Load the matching image {ref} or set CORSI_IMAGE_REPOSITORY for a registry pull")
            run_supervised(["docker", "pull", "--platform", platform, ref], timeout=1800, cancelled=cancelled)
        candidate = inspect_image(ref)
    if candidate is None:
        raise RuntimeError("Prepared Docker image was not found")
    labels = candidate["Config"].get("Labels") or {}
    matches_platform = candidate["Os"] + "/" + candidate["Architecture"] == platform
    matches_release = labels.get("org.opencontainers.image.version") == release
    matches_source = not root or labels.get("org.corsi.source") == digest
    if not matches_platform or not matches_release or not matches_source:
        raise RuntimeError(f"Docker image does not match the required CO-RSI build: {ref}")
    return candidate["Id"]


def runtime_dir(*, probe):
    if sys.platform == "win32":
        raise RuntimeError("Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker")
    root = Path(
        os.environ.get("CORSI_RUNTIME_DIR")
        or Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "corsi/broker"
    )
    root = root.resolve()
    if probe and not root.exists():
        return root
    if not probe:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_private(root, directory=True)
    return root


def check_private(path, *, directory=False):
    """On POSIX, require private, current-user-owned entries without aliases."""
    if sys.platform == "win32":
        raise RuntimeError("Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker")
    info = path.lstat()
    valid_type = stat.S_ISDIR(info.st_mode) if directory else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if not valid_type or info.st_uid != os.getuid() or info.st_mode & 0o077:
        kind = "directory" if directory else "file"
        raise RuntimeError(f"Broker credential {kind} must be private and owned by the current user")


def read_private(path):
    check_private(path)
    return path.read_text(encoding="utf-8").strip()


@contextmanager
def locked(root, cancelled):
    with (root / "prepare.lock").open("ab") as stream:
        while True:
            if cancelled():
                raise InterruptedError("Broker preparation cancelled")
            try:
                if not lock_descriptor(stream.fileno(), blocking=False):
                    raise BlockingIOError("Lock is held")
                break
            except BlockingIOError:
                time.sleep(0.1)
        yield


def private_file(path, value):
    if not path.exists() and not path.is_symlink():
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        Path(stream.name).replace(path)
    return read_private(path)


def bind_mount(source, target, *, readonly=False):
    fields = ["type=bind", f"source={source}", f"target={target}"]
    if readonly:
        fields.append("readonly")
    output = io.StringIO()
    csv.writer(output, lineterminator="\n").writerow(fields)
    return output.getvalue().removesuffix("\n")


def artifact_mount_args(stores):
    """Mount verified controller directories under the paths used by the Docker Engine."""
    args = []
    for name, directory in sorted(stores.items()):
        if not re.fullmatch(r"CORSI_[A-Z0-9_]+_ARTIFACTS", name):
            raise ValueError(f"Invalid Broker artifact store name: {name}")
        path = Path(directory)
        if not path.is_absolute() or path != path.resolve(strict=True) or not path.is_dir():
            raise ValueError(f"Broker artifact store must be a canonical directory: {name}")
        args.extend(("--mount", bind_mount(path, path, readonly=True), "-e", f"{name}={path}"))
    return args


def owned_container(name, identity):
    container_id = docker("container", "ls", "-a", "--filter", f"name=^/{name}$", "--format", "{{.ID}}")
    if not container_id:
        return None
    value = json.loads(docker("container", "inspect", container_id))[0]
    if (value["Config"].get("Labels") or {}).get(LABEL) != identity:
        raise RuntimeError("Docker Broker container name belongs to another service")
    return value


def loopback_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def connect(name, identity, secret_file, capabilities, cancelled, *, probe):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if cancelled():
            raise InterruptedError("Broker preparation cancelled")
        value = owned_container(name, identity)
        if value is None or value["State"]["Status"] in ("exited", "dead"):
            if probe:
                return None
            raise RuntimeError("Local Broker exited before it was ready")
        bindings = value["NetworkSettings"]["Ports"].get("8081/tcp") or []
        if len(bindings) == 1 and bindings[0]["HostIp"] == "127.0.0.1":
            check_private(secret_file.with_name("policy.json"))
            url = "http://127.0.0.1:" + bindings[0]["HostPort"]
            secret = read_private(secret_file)
            try:
                reply = BrokerClient(url, secret).call("health", dict(run_id="local-readiness", execution_id="health"))
            except (OSError, SandboxError):
                pass
            else:
                if reply.get("transport") != TRANSPORT:
                    raise RuntimeError("Local Broker is missing required Task capabilities")
                missing = capabilities - set(reply["capabilities"])
                if missing:
                    raise RuntimeError(
                        f"Local Broker is missing required Task capabilities: {', '.join(sorted(missing))}"
                    )
                return url
        if probe:
            return None
        time.sleep(0.2)
    raise RuntimeError("Local Broker did not pass authenticated readiness checks")


def _release_local(stream, identity, url, secret_file, broker_image):
    """Serialize last-user shutdown with new connections, including pinned resumes."""
    import fcntl

    root = secret_file.parent.parent
    name = "corsi-broker-" + identity[:32]
    try:
        with locked(root, lambda: False):
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            container = owned_container(name, identity)
            if not container or not container["State"]["Running"]:
                return
            if container["Image"] != broker_image:
                return
            client = BrokerClient(url, read_private(secret_file))
            status = client.call("health", dict(run_id="local-release", execution_id="idle"))
            if isinstance(status, dict) and status.get("cleanup_confirmed") is True:
                docker("stop", "--time", "5", container["Id"])
    except (OSError, RuntimeError, ValueError, http.client.HTTPException, KeyError):
        logging.getLogger(__name__).warning("Could not verify or stop local Broker %s", name)
    finally:
        stream.close()


def _retain_local(lifetime, identity, url, secret_file, broker_image):
    """Hold a process-scoped shared lock, even while the controller is between tasks."""
    import fcntl

    stream = (secret_file.parent.parent / (identity + ".users")).open("ab")
    try:
        fcntl.flock(stream, fcntl.LOCK_SH)
        lifetime.callback(_release_local, stream, identity, url, secret_file, broker_image)
    except BaseException:
        stream.close()
        raise


def prepare(
    images, capabilities, policy, *, pinned=None, offline=False, probe=False, cancelled=lambda: False, lifetime=None
):
    """Return the endpoint and non-secret provenance for a locally managed Broker."""
    if cancelled():
        raise InterruptedError("Broker preparation cancelled")
    stores = policy.get("artifact_stores", {})
    engine_id, platform, docker_socket = engine()
    if probe and any(not Path(directory).exists() for directory in stores.values()):
        return None
    mounts = artifact_mount_args(stores)
    root = runtime_dir(probe=probe)
    with nullcontext() if probe else locked(root, cancelled):
        key_path = root / "identity.key"
        if pinned is None:
            if probe:
                try:
                    key = read_private(key_path)
                except FileNotFoundError:
                    key = None
            source = source_root()
            digest = source_digest(source) if source else None
            broker_image = image("framework", platform, source, digest, cancelled, offline, probe=probe)
            resolved = {}
            for ref in sorted(images):
                if ref in TARGETS:
                    target = TARGETS[ref]
                    resolved[ref] = (
                        broker_image
                        if target == "framework"
                        else image(target, platform, source, digest, cancelled, offline, probe=probe)
                    )
                else:
                    allowed = os.environ.get("CORSI_TRUSTED_TASK_IMAGES", "").split(",")
                    if ref not in allowed or ref.startswith("-"):
                        raise RuntimeError("Custom Task images require CORSI_TRUSTED_TASK_IMAGES or an external Broker")
                    cached = inspect_image(ref)
                    if cached is None:
                        raise RuntimeError(f"Load the explicitly allowed custom image {ref}")
                    resolved[ref] = cached["Id"]
            if probe:
                if key is None or not broker_image or not all(resolved.values()):
                    return None
            if not probe:
                key = private_file(key_path, secrets.token_hex(32))
        else:
            if pinned["engine"] != engine_id:
                raise RuntimeError("Resume requires the Docker Engine recorded for this run")
            broker_image, resolved = pinned["broker_image"], pinned["images"]
            digest = pinned["source"]
            key = read_private(key_path)
        inputs = json.dumps([engine_id, broker_image, resolved, policy], sort_keys=True)
        identity = hmac.new(key.encode(), inputs.encode(), hashlib.sha256).hexdigest()
        if pinned is not None and identity != pinned["identity"]:
            raise RuntimeError("Restore the recorded local Broker model policy before resuming")
        name = "corsi-broker-" + identity[:32]
        files = root / identity
        secret_file = files / "auth"
        if probe and not files.exists() and not files.is_symlink():
            return None
        if not probe:
            files.mkdir(mode=0o700, exist_ok=True)
        check_private(files, directory=True)
        if probe:
            return connect(name, identity, secret_file, capabilities, cancelled, probe=True)
        existing = owned_container(name, identity)
        if existing is not None:
            if existing["Image"] != broker_image:
                raise RuntimeError("Local Broker image identity changed")
            check_private(secret_file)
            check_private(files / "policy.json")
        created = None
        volume = None
        try:
            if existing is None:
                if pinned is not None:
                    raise RuntimeError("Restore the recorded local Broker before resuming this run")
                private_file(secret_file, secrets.token_urlsafe(48))
                private_file(files / "policy.json", json.dumps(dict(images=resolved, **policy)))
                volume = name + "-" + secrets.token_hex(8)
                created = docker(
                    "create",
                    "--name",
                    name,
                    "--label",
                    f"{LABEL}={identity}",
                    "--init",
                    "--cap-drop",
                    "ALL",
                    # Retain read-only DAC bypass so UID 0 can read host-user-owned 0600
                    # credentials under /run/corsi-broker on native Linux/WSL2 hosts.
                    "--cap-add",
                    "DAC_READ_SEARCH",
                    "--security-opt",
                    "no-new-privileges",
                    "--read-only",
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,nodev,size=16m",
                    "--publish",
                    f"127.0.0.1:{loopback_port()}:8081",
                    "--mount",
                    bind_mount(docker_socket, "/var/run/docker.sock"),
                    "--mount",
                    bind_mount(files, "/run/corsi-broker", readonly=True),
                    "--mount",
                    f"type=volume,source={volume},target=/state",
                    *mounts,
                    "-e",
                    "CORSI_BROKER_BIND=0.0.0.0",
                    "-e",
                    f"CORSI_BROKER_ENGINE_ID={engine_id}",
                    "-e",
                    "CORSI_BROKER_SECRET_FILE=/run/corsi-broker/auth",
                    "-e",
                    "CORSI_BROKER_LOCAL_POLICY=/run/corsi-broker/policy.json",
                    "--entrypoint",
                    "/opt/corsi-env/bin/python",
                    broker_image,
                    "-B",
                    "-m",
                    "corsi.substrate.sandbox.experiment_broker",
                )
            if created or not existing["State"]["Running"]:
                docker("start", created or existing["Id"])
            url = connect(name, identity, secret_file, capabilities, cancelled, probe=False)
            if pinned is not None and url != pinned["url"]:
                raise RuntimeError("Recorded local Broker endpoint changed during recovery")
            if lifetime is not None:
                _retain_local(lifetime, identity, url, secret_file, broker_image)
        except BaseException:
            if volume:
                try:
                    if created is None:
                        observed = owned_container(name, identity)
                        if observed and any(mount.get("Name") == volume for mount in observed["Mounts"]):
                            created = observed["Id"]
                    if created:
                        docker("rm", "-f", created)
                    volumes = docker("volume", "ls", "--filter", f"name={volume}", "--format", "{{.Name}}")
                    if volume in volumes.splitlines():
                        docker("volume", "rm", volume)
                except RuntimeError as exc:
                    raise RuntimeError(f"Could not confirm cleanup of Broker {name} and state volume {volume}") from exc
            raise
        return (
            url,
            secret_file,
            dict(
                identity=identity,
                url=url,
                engine=engine_id,
                platform=platform,
                source=digest,
                broker_image=broker_image,
                images=resolved,
            ),
        )
