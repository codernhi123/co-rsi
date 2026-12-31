# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Provision and validate the independently locked JiuwenSwarm environment."""

import hashlib
import json
import os
import platform
import re
import shutil
import sys
from pathlib import Path

from corsi.harness.assets import asset
from corsi.substrate.json_io import write_json_atomic
from corsi.substrate.process.command import run_supervised
from corsi.substrate.telemetry.runtime_logging import progress_logger

SOURCES = {
    "jiuwenswarm": "workswarm",
    "agent-core": "openjiuwen",
    "agent-protocol": "openjiuwen-protocol",
    "a4p": "a4p",
    "intelli-router": "intelli-router",
    "runtime-foundation": "openjiuwen-runtime-foundation",
}


def selected_bin_dir():
    """Resolve a host runtime pinned by the launcher, without changing process PATH."""
    value = os.environ.get("CORSI_JIUWENSWARM_BIN_DIR")
    if not value:
        return None
    directory = Path(value)
    if not directory.is_absolute() or directory.name != "bin":
        raise ValueError("Expected an absolute JiuwenSwarm bin directory")
    for name in ("jiuwenswarm-app", "jiuwenswarm-acp"):
        command = directory / name
        if not command.is_file() or not os.access(command, os.X_OK):
            raise ValueError(f"Missing JiuwenSwarm executable: {command}")
    return directory


def selected_environment():
    """Select a directory only when a new host role has no explicit binding."""
    directory = selected_bin_dir()
    if directory is None:
        return None
    managed = directory.parent.parent
    if directory.parent.name == "venv" and (managed / "backend.json").is_file():
        return str(managed)
    return str(directory.parent)


def host_runtime(directory):
    """Pin a trusted standalone virtualenv without claiming managed backend metadata."""
    root = Path(directory)
    if (root / "backend.json").exists() or not (root / "pyvenv.cfg").is_file():
        return None
    for name in ("python", "jiuwenswarm-app", "jiuwenswarm-acp"):
        command = root / "bin" / name
        if not command.is_file() or not os.access(command, os.X_OK):
            raise ValueError(f"Missing JiuwenSwarm executable: {command}")
    return dict(python_executable=str(root / "bin/python"))


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _inputs():
    return dict(
        schema_version=1,
        backend="jiuwenswarm",
        platform="linux-x86_64-py312",
        sources_sha256=_digest(asset("sources")),
        lock_sha256=_digest(asset("jiuwen-lock")),
    )


def _git(directory, *arguments, cancelled=lambda: False):
    return run_supervised(
        [
            "git",
            "-c",
            f"safe.directory={directory}",
            "-c",
            "filter.lfs.required=false",
            "-c",
            "filter.lfs.smudge=",
            "-c",
            "filter.lfs.clean=",
            "-c",
            "filter.lfs.process=",
            "-C",
            directory,
            *arguments,
        ],
        cancelled=cancelled,
        timeout=120,
    )


def _source_cache_checkout(cache, name, reference):
    """Resolve the local component checkout or a shared upstream mirror."""
    directory = Path(os.path.abspath(cache))
    component = directory / Path(reference["path"]).name
    if component.is_dir():
        return component
    mirror = directory / Path(reference["url"]).stem
    if mirror.is_dir():
        return mirror
    raise ValueError(f"Source cache is missing: {name}")


def _fetch_source(source, name, remote, commit, *, cancelled):
    from corsi.substrate.process.supervision import ExecutionUncertain

    attempts = 3 if isinstance(remote, str) else 1
    shallow_lock = source / ".git/shallow.lock"
    progress = progress_logger(__name__, sys.stderr)
    for attempt in range(1, attempts + 1):
        if cancelled():
            raise InterruptedError("Backend preparation cancelled")
        if os.path.lexists(shallow_lock):
            raise RuntimeError(f"Cannot fetch locked JiuwenSwarm source {name}: pre-existing Git shallow lock")
        progress.info("Fetching %s (%s/%s)", name, attempt, attempts)
        try:
            _git(source, "fetch", "--quiet", "--depth", "1", remote, commit, cancelled=cancelled)
            return
        except TimeoutError as error:
            # Setup holds its lock, and the supervisor confirmed process cleanup.
            # Git may be killed before it can remove the lock acquired by this fetch.
            shallow_lock.unlink(missing_ok=True)
            reason = "Git fetch exceeded its 120-second deadline"
            cause = error
        except ExecutionUncertain:
            raise
        except RuntimeError as error:
            reason = str(error).strip()
            cause = error
            normalized_reason = reason.lower()
            retryable_errors = (
                "gnutls_handshake",
                "tls connection",
                "connection reset",
                "timed out",
                "early eof",
                "remote end hung up",
                "http2 framing layer",
                "http 502",
                "http 503",
                "http 504",
            )
            if not any(marker in normalized_reason for marker in retryable_errors):
                raise RuntimeError(f"Cannot fetch locked JiuwenSwarm source {name}: {reason}") from error
        if attempt == attempts:
            raise RuntimeError(f"Cannot fetch locked JiuwenSwarm source {name}: {reason}") from cause
        progress.warning("Fetch interrupted for %s: %s; retrying", name, reason)


def _probe(python):
    code = (
        "import importlib.metadata as m,importlib.util as u,json,sys,re; "
        "print(json.dumps(dict(python=list(sys.version_info[:2]),packages={"
        "re.sub('[-_.]+','-',d.metadata['Name'].lower()):d.version for d in m.distributions()},"
        "origins={n:str(u.find_spec(n).origin) if u.find_spec(n) else None "
        "for n in ('openjiuwen','jiuwenswarm')})))"
    )
    # The Runner exports its own sys.path for stage workers. It must not leak
    # framework site-packages into the independent backend inventory.
    return json.loads(run_supervised([python, "-I", "-c", code], timeout=60))


def _locked_packages():
    pins = re.findall(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", asset("jiuwen-lock").read_text(), re.M)
    return {re.sub("[-_.]+", "-", name.lower()): version for name, version in pins}


def load_environment(directory):
    root = Path(os.path.abspath(directory))
    data = json.loads((root / "backend.json").read_text(encoding="utf-8"))
    return _validate_metadata(root, data)


def _validate_metadata(root, data):
    if not isinstance(data, dict) or data.get("inputs") != _inputs() or data.get("backend") != "jiuwenswarm":
        raise ValueError("Backend definition changed; prepare a new environment directory")
    if not isinstance(data.get("packages"), dict) or any(
        not isinstance(data["packages"].get(name), str) for name in SOURCES.values()
    ):
        raise ValueError("Invalid managed backend package metadata")
    if root.is_symlink() or (root / "venv").is_symlink() or (root / "sources").is_symlink():
        raise ValueError("Managed environment directories cannot be symlinks")
    expected_python = str(root / "venv/bin/python")
    expected_source = str(root / "sources/jiuwenswarm")
    if data.get("python_executable") != expected_python or data.get("source_dir") != expected_source:
        raise ValueError("Managed backend paths changed or environment was moved")
    if not Path(expected_python).is_file():
        raise ValueError("Managed backend interpreter is missing")
    return data


def check_environment(directory, *, cancelled=lambda: False, _metadata=None):
    root = Path(os.path.abspath(directory))
    data = load_environment(root) if _metadata is None else _validate_metadata(root, _metadata)
    observed = _probe(data["python_executable"])
    if observed["python"] != [3, 12]:
        raise ValueError("Backend requires Python 3.12")
    expected = _locked_packages()
    for name, version in expected.items():
        if observed["packages"].get(name) != version:
            raise ValueError(f"Backend dependency differs from lock: {name}")
    if set(observed["packages"]) - set(expected) - set(SOURCES.values()):
        raise ValueError("Unmanaged packages found in backend environment")
    references = json.loads(asset("sources").read_text())
    for name, reference in references.items():
        source = root / "sources" / Path(reference["path"]).name
        if _git(source, "rev-parse", "HEAD", cancelled=cancelled) != reference["commit"]:
            raise ValueError(f"Backend source commit changed: {name}")
        _git(source, "diff", "--quiet", "HEAD", "--", cancelled=cancelled)
        untracked = _git(source, "ls-files", "--others", "--exclude-standard", cancelled=cancelled)
        if any(not path.split("/", 1)[0].endswith(".egg-info") for path in untracked.splitlines()):
            raise ValueError(f"Untracked files in backend source: {name}")
        if observed["packages"].get(SOURCES[name]) != data["packages"].get(SOURCES[name]):
            raise ValueError(f"Backend source package changed: {name}")
    for module, source in (("jiuwenswarm", "jiuwenswarm"), ("openjiuwen", "agent-core")):
        origin = observed["origins"].get(module)
        if not origin or not Path(origin).resolve().is_relative_to(root / "sources" / source):
            raise ValueError(f"Backend package origin changed: {module}")
    run_supervised(["uv", "pip", "check", "--python", data["python_executable"]], cancelled=cancelled)
    return dict(
        ready=True,
        backend=data["backend"],
        directory=str(root),
        python_executable=data["python_executable"],
        source_dir=data["source_dir"],
        source_commits={name: ref["commit"] for name, ref in references.items()},
        package_count=len(observed["packages"]),
        model_calls=0,
    )


def setup_environment(directory, *, source_cache=None, offline=False, cancelled=lambda: False):
    if sys.platform != "linux" or sys.version_info[:2] != (3, 12) or platform.machine() != "x86_64":
        raise ValueError("The locked JiuwenSwarm profile requires Linux x86_64 / Python 3.12")
    if not shutil.which("uv") or not shutil.which("git"):
        raise ValueError("Backend preparation requires uv and Git")
    import fcntl

    progress = progress_logger(__name__, sys.stderr)

    root = Path(os.path.abspath(directory))
    if root.is_symlink():
        raise ValueError("Managed environment directory cannot be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    with (root / "setup.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Backend preparation is already running") from None
        if (root / "backend.json").exists():
            return dict(check_environment(root, cancelled=cancelled), reused=True)
        receipt = root / "setup-inputs.json"
        if receipt.exists():
            if json.loads(receipt.read_text()) != _inputs():
                raise ValueError("Incomplete backend belongs to a different definition")
        else:
            if any(path.name != "setup.lock" for path in root.iterdir()):
                raise ValueError("Refusing to modify an unmanaged environment directory")
            write_json_atomic(receipt, _inputs())
        python = root / "venv/bin/python"
        if (root / "venv").is_symlink():
            raise ValueError("Backend virtual environment directory cannot be a symlink")
        if not python.exists():
            if (root / "venv").exists():
                raise ValueError("Incomplete virtual environment; choose a new directory")
            run_supervised(["uv", "venv", "--python", sys.executable, root / "venv"], cancelled=cancelled)
        network = ["--offline"] if offline else []
        progress.info("Preparing locked JiuwenSwarm dependencies")
        run_supervised(
            [
                "uv",
                "pip",
                "sync",
                "--python",
                python,
                "--require-hashes",
                *network,
                asset("jiuwen-lock"),
            ],
            cancelled=cancelled,
            timeout=1800,
        )
        references = json.loads(asset("sources").read_text())
        packages = []
        progress.info("Preparing fixed backend source commits")
        for name, reference in references.items():
            source = root / "sources" / Path(reference["path"]).name
            if source.is_symlink() or (root / "sources").is_symlink():
                raise ValueError("Backend source directory cannot be a symlink")
            if not source.exists():
                source.mkdir(parents=True)
                _git(source, "init", "--quiet", cancelled=cancelled)
            head = (
                run_supervised(
                    ["git", "-C", source, "rev-parse", "--verify", "--quiet", "HEAD"],
                    cancelled=cancelled,
                )
                if (source / ".git/HEAD").exists() and (source / ".git/index").exists()
                else None
            )
            if head is None:
                if any(path.name != ".git" for path in source.iterdir()):
                    raise ValueError("Incomplete checkout contains files; choose a new directory")
                if source_cache is not None:
                    remote = _source_cache_checkout(source_cache, name, reference)
                elif offline:
                    raise ValueError("Offline setup requires --source-cache")
                else:
                    remote = reference["url"]
                _fetch_source(source, name, remote, reference["commit"], cancelled=cancelled)
                _git(
                    source,
                    "checkout",
                    "--quiet",
                    "--detach",
                    reference["commit"],
                    cancelled=cancelled,
                )
            elif head != reference["commit"]:
                raise ValueError(f"Existing checkout has a different commit: {name}")
            _git(source, "diff", "--quiet", "HEAD", "--", cancelled=cancelled)
            packages.extend(["-e", str(source / reference.get("package_subdir", ""))])
        progress.info("Installing backend source packages with locked build tools")
        run_supervised(
            [
                "uv",
                "pip",
                "install",
                "--python",
                python,
                "--no-deps",
                "--no-build-isolation",
                *network,
                *packages,
            ],
            cancelled=cancelled,
            timeout=1800,
        )
        observed = _probe(python)
        data = dict(
            inputs=_inputs(),
            backend="jiuwenswarm",
            python_executable=str(python),
            source_dir=str(root / "sources/jiuwenswarm"),
            packages=observed["packages"],
        )
        # A marker is published only after dependency checking succeeds.
        run_supervised(["uv", "pip", "check", "--python", python], cancelled=cancelled)
        result = check_environment(root, cancelled=cancelled, _metadata=data)
        write_json_atomic(root / "backend.json", data)
        return dict(result, reused=False)
