# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage a Worker workspace and supervise source delivery."""

import hashlib
import os
import stat
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from corsi.adapters.worker.agentic import cli as agentic_cli
from corsi.contracts.models import validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

_SHARED = {}
_RUNTIME_ARTIFACT_PARTS = frozenset(
    {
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
)
_RUNTIME_ARTIFACT_SUFFIXES = (".pyc", ".pyo", ".log")
_ALLOWED_ENV_TEMPLATES = frozenset({".env.example", ".env.template"})


def is_runtime_artifact(path: str) -> bool:
    """Return True for generated runtime/cache paths safe to strip when newly untracked."""
    parts = path.split("/")
    for part in parts:
        if part in _RUNTIME_ARTIFACT_PARTS or part == ".env":
            return True
        if part.startswith(".env.") and part not in _ALLOWED_ENV_TEMPLATES:
            return True
    return path.endswith(_RUNTIME_ARTIFACT_SUFFIXES)


def strip_untracked_runtime_paths(before, after):
    """Drop newly generated runtime artifacts without hiding edits to files present in ``before``."""
    return {path: data for path, data in after.items() if path in before or not is_runtime_artifact(path)}


@dataclass(frozen=True)
class WorkspaceExecution:
    """The staged files, prompt and parent snapshot for one Worker launch."""

    root: Path
    workspace: Path
    state: Path
    prompt_file: Path
    prompt: str
    parent_snapshot_id: str


def scan(root, max_bytes, shared=None):
    # Probe services and delivery scan the same supervisor-owned workspace.
    # Only links registered by this process's staging capability are trusted.
    if shared is None:
        shared = _SHARED.get(str(root), {})
    files, total = {}, 0
    for directory, dirs, names in os.walk(root, followlinks=False):
        for name in (*dirs, *names):
            path = Path(directory) / name
            mode = path.lstat().st_mode
            relative = path.relative_to(root).as_posix()
            if shared and relative in shared and stat.S_ISLNK(mode):
                target, data = shared[relative]
                if path.resolve() != target or target.read_bytes() != data:
                    raise InvalidOperatorOutput("Shared readonly resource changed")
                total += len(data)
                if total > max_bytes:
                    raise InvalidOperatorOutput("Agent product exceeds max_product_bytes")
                files[relative] = data
                continue
            if stat.S_ISLNK(mode) or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise InvalidOperatorOutput("Agent delivered a symlink or special file")
            if stat.S_ISREG(mode):
                relative = path.relative_to(root).as_posix()
                validate_relative_path(relative)
                total += path.stat().st_size
                if total > max_bytes:
                    raise InvalidOperatorOutput("Agent product exceeds max_product_bytes")
                files[relative] = path.read_bytes()
    return files


def scan_live(root, max_bytes):
    """Snapshot a live POSIX workspace while refusing redirected file opens."""
    shared = _SHARED.get(str(root), {})
    files = {}
    remaining = max_bytes
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, flags, mode=0o600)
    try:
        for folder, dirs, names, descriptor in os.fwalk(".", dir_fd=root_fd):
            for name in dirs:
                mode = os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
                if not stat.S_ISDIR(mode):
                    raise InvalidOperatorOutput("Agent workspace contains a directory symlink")
            for name in names:
                relative = (Path(folder) / name).as_posix()
                validate_relative_path(relative)
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    trusted = shared.get(relative)
                    if trusted is None:
                        raise InvalidOperatorOutput("Agent workspace contains an untrusted symlink")
                    target, data = trusted
                    if os.readlink(name, dir_fd=descriptor) != str(target) or target.read_bytes() != data:
                        raise InvalidOperatorOutput("Shared readonly resource changed")
                else:
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    with os.fdopen(os.open(name, flags, mode=0o600, dir_fd=descriptor), "rb") as stream:
                        info = os.fstat(stream.fileno())
                        readonly_hardlink = info.st_nlink > 1 and (info.st_mode & 0o222) == 0
                        if not stat.S_ISREG(info.st_mode) or (info.st_nlink != 1 and not readonly_hardlink):
                            raise InvalidOperatorOutput("Agent workspace contains a special or hard-linked file")
                        data = stream.read(remaining + 1)
                remaining -= len(data)
                if remaining < 0:
                    raise InvalidOperatorOutput("Agent product exceeds max_product_bytes")
                files[relative] = data
    finally:
        os.close(root_fd)
    return files


@contextmanager
def staging(before, max_bytes, *, shared_readonly=()):
    if sum(map(len, before.values())) > max_bytes:
        raise InvalidOperatorOutput("Initial visible product exceeds max_product_bytes")
    with tempfile.TemporaryDirectory(prefix="corsi-agentic-") as temporary:
        root = Path(temporary)
        workspace, state = root / "workspace", root / "state"
        workspace.mkdir()
        state.mkdir()
        shared = {}
        for name, data in before.items():
            validate_relative_path(name)
            path = workspace / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if name in shared_readonly:
                # Only the root supervisor publishes this cache. The isolated
                # Agent UID cannot mutate files or replace cache entries.
                cache = Path(tempfile.gettempdir()) / "corsi-root-readonly-v1"
                cache.mkdir(mode=0o755, exist_ok=True)
                info = cache.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                    raise InvalidOperatorOutput("Unsafe shared readonly cache")
                # mkdir's mode is filtered by the production umask (077).
                # Publish traverse/read permission explicitly after ownership checks.
                cache.chmod(0o755)
                target = cache / hashlib.sha256(data).hexdigest()
                if not target.exists() and not target.is_symlink():
                    temporary = None
                    try:
                        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as stream:
                            temporary = Path(stream.name)
                            stream.write(data)
                        temporary.chmod(0o444)
                        try:
                            os.link(temporary, target)
                        except FileExistsError:
                            pass
                    finally:
                        if temporary is not None:
                            temporary.unlink(missing_ok=True)
                info = target.lstat()
                invalid = "Invalid shared readonly resource"
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o222:
                    raise InvalidOperatorOutput(invalid)
                if target.read_bytes() != data:
                    raise InvalidOperatorOutput(invalid)
                path.symlink_to(target)
                shared[name] = (target, data)
            else:
                path.write_bytes(data)
        _SHARED[str(workspace)] = shared
        try:
            yield root, workspace, state
        finally:
            _SHARED.pop(str(workspace), None)


def execute(
    config,
    execution: WorkspaceExecution,
    ctx,
    *,
    service,
    prepare_session,
    execute_container,
    tool_endpoint=None,
    evolution_tree=None,
    shared_workspace=None,
):
    from corsi.kernel.dispatch.worker import ProcessExecutor

    workspace, state = execution.workspace, execution.state
    session_id = str(uuid.uuid4())
    trusted = service.trusted_directories() if service is not None and hasattr(service, "trusted_directories") else ()
    tree = evolution_tree
    if isinstance(tree, dict) and isinstance(tree.get("path"), str):
        # The orchestrator publishes this public-only directory before dispatch.
        # Native file tools need explicit read access in addition to the prompt.
        trusted = (*trusted, str(Path(tree["path"]).parent))
    shared = shared_workspace
    if isinstance(shared, dict) and isinstance(shared.get("path"), str):
        if config["sandbox"]["profile"] == "container":
            raise InvalidOperatorOutput("Shared workspace requires native execution or an explicit mount bridge")
        trusted = (*trusted, shared["path"])
    tool_arguments = ()
    if tool_endpoint is not None:
        from corsi.adapters.worker.agentic.benchmark_tools import native_arguments

        tool_arguments = native_arguments(config["agent"], state, tool_endpoint, timeout=config["timeout"])
    command = agentic_cli.launch(
        config["agent"],
        workspace,
        state,
        execution.prompt_file,
        session_id,
        trusted_dirs=trusted,
        tool_arguments=tool_arguments,
    )
    # Backends may create runtime directories; transfer ownership only
    # after all of them exist, before launching the isolated UID.
    temporary = state / "tmp"
    temporary.mkdir(mode=0o700, exist_ok=True)
    prepare_session(workspace, state, execution.prompt_file, ctx)
    ctx.record(
        "agentic-input",
        dict(
            prompt=execution.prompt,
            backend=config["agent"]["backend"],
            objective=config["objective"],
            argv=command["argv"],
            session_id=session_id,
        ),
    )
    # A receipt precedes dispatch so interrupted external usage is not called zero.
    ctx.record(
        "agentic-usage",
        dict(
            backend=config["agent"]["backend"],
            model=config["agent"]["model"] or "agent-default",
            attempt_id=ctx.call_id,
            parent_snapshot=execution.parent_snapshot_id,
            complete=False,
        ),
    )
    log = state / "agent.log"
    request = dict(
        command,
        workspace=command["cwd"],
        log=str(log),
        env=config["agent"]["env"],
        temporary_directory=str(temporary),
        outer_scopes=os.environ.get("CORSI_EXECUTION_SCOPES"),
    )
    if config["sandbox"]["profile"] == "container":
        if service is not None:
            raise InvalidOperatorOutput("Host session services are not available inside a container")
        result = execute_container(request, execution.root, ctx)
    else:
        result = ProcessExecutor(execution.root / "execution").execute(
            "agent",
            dict(module="corsi.adapters.worker.agentic.cli", name="AgentCommand", config={}),
            "run",
            [request],
            timeout=config["timeout"],
            session_service=service,
        )
    native_session_id = session_id
    if config["agent"]["backend"] == "workswarm":
        from corsi.adapters.worker.agentic.native_usage import observed_session, session_usage

        native_session_id = observed_session(log, session_id)
        ctx.record("native-session-identity", dict(requested=session_id, actual=native_session_id))

        home = Path.home()
        if os.name == "posix":
            import pwd

            home = pwd.getpwuid(state.stat().st_uid).pw_dir
        ctx.record("native-usage", session_usage(native_session_id, home, ctx.call_id))
    secret_values = secrets_from()
    records = []
    locations = [(state, "state/")]
    # Native histories remain in the backend's session directory for explicit
    # host-side inspection. Never load whole histories into each active worker.
    for location, prefix in locations:
        for path in sorted(location.rglob("*")):
            if path.is_symlink() or any(p.is_symlink() for p in path.parents if p != location.parent):
                continue
            if path.is_file():
                with path.open("rb") as stream:
                    data = stream.read(config["max_log_bytes"])
                records.append(
                    dict(
                        path=prefix + path.relative_to(location).as_posix(),
                        text=redact_text(data.decode("utf-8", "replace"), secret_values),
                        truncated=path.stat().st_size > len(data),
                    )
                )
                if len(records) == 64:
                    break
        if len(records) == 64:
            break
    ctx.record("agentic-session", dict(result=result, files=records, max_files=64))
    return result, log


def delivery(config, workspace, log, result, *, allow_incomplete=False):
    from corsi.kernel.dispatch.worker import decode

    execution = result.get("execution", {})
    stopped = (
        execution.get("ended_at") is not None
        and execution.get("returncode") is not None
        and execution.get("termination_reason") in ("completed", "timeout", "failed")
    )
    recoverable = (
        allow_incomplete
        and stopped
        and not result.get("fatal")
        and not result.get("cancelled")
        and result.get("reason") != "cancelled"
    )
    if result["status"] != "completed" and not recoverable:
        raise InvalidOperatorOutput("Agent delivery did not finish successfully")
    if result["status"] == "completed":
        code = decode(result["value"])["code"]
        with log.open(encoding="utf-8", errors="replace") as stream:
            delivered = agentic_cli.completion(config["agent"]["backend"], code, stream)
        if not delivered and not recoverable:
            raise InvalidOperatorOutput("Agent reported failed delivery")
    return scan(workspace, config["max_product_bytes"], _SHARED.get(str(workspace)))
