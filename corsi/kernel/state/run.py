# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read and publish the format marker at the run entry point."""

import copy
import errno
import hashlib
import json
import os
import signal
import socket
import time
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from filelock import lock_descriptor

from corsi import __version__ as _CORSI_VERSION
from corsi.contracts.methods import NORMAL_ENDINGS
from corsi.contracts.recipe import ResolvedRecipe
from corsi.contracts.run_lease import (
    ResolvedRunLiveness,
    RunOwnerLease,
    normalize_entry_source,
    normalize_execution_mode,
)
from corsi.substrate.diagnostics import PreflightError, failed
from corsi.substrate.process.process_scope import (
    get_proc_start_token,
    signal_process_group_verified,
    verify_process_identity,
)
from corsi.substrate.process.pythonpath import effective_pythonpath_override
from corsi.substrate.storage._archive_storage import durable_publish, encode_json, read_regular
from corsi.substrate.storage.run_registry import record_recent_run

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows fallback
    _fcntl = None

FORMAT_FILE = "run-format.json"
OWNER_LEASE_FILE = "run-owner.json"
LOCK_FILE = "run.lock"
ARCHIVE_FILE = "archive.jsonl"
RECORD_FORMAT = "recipe-v1-benchmark-v2"
_RUN_FINISHED_FILE = f"runtime/{hashlib.sha256(b'run:finished').hexdigest()}.json"
_RECIPE_IDENTITY_FILE = f"runtime/{hashlib.sha256(b'recipe:identity').hexdigest()}.json"
_LOCK_CONTENTION_ERRNOS = frozenset({errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN), errno.EACCES})
_STOP_REASONS = frozenset({"cancelled", "canceled", "stopped", "user_stopped", "interrupted", "sigterm", "signal"})
_FAILED_REASONS = frozenset({"baseline_failed", "evaluation_incomplete"})


def _collect_builtin_normal_endings() -> frozenset[str]:
    reasons: set[str] = set()
    for endings in NORMAL_ENDINGS.values():
        for reason in endings:
            if isinstance(reason, str) and reason.strip():
                reasons.add(reason.strip().lower())
    return frozenset(reasons)


_BUILTIN_NORMAL_ENDINGS = _collect_builtin_normal_endings()
_COMPLETED_REASONS = (
    frozenset(
        {
            "attempt_limit",
            "delivery_limit",
            "budget_exhausted",
            "deadline",
            "evaluation_only",
            "completed",
            "finished",
            "converged",
            "no_candidates",
        }
    )
    | _BUILTIN_NORMAL_ENDINGS
)


def _expect(path, actual, expected):
    if type(actual) is not type(expected) or actual != expected:
        raise ValueError(f"{path}: expected {expected!r}, got {actual!r}")


def validate(directory, identity):
    """Validate the current format and committed Recipe identity."""
    marker = directory / FORMAT_FILE
    if marker.exists() or marker.is_symlink():
        try:
            data = json.loads(read_regular(directory, FORMAT_FILE))
        except (OSError, ValueError) as exc:
            raise ValueError(f"{FORMAT_FILE}: expected a readable JSON object, got {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{FORMAT_FILE}: expected an object, got {type(data).__name__}")
        _expect(f"{FORMAT_FILE}.schema_version", data.get("schema_version"), 1)
        _expect(f"{FORMAT_FILE}.record_format", data.get("record_format"), RECORD_FORMAT)
        release = data.get("framework_version")
        if not isinstance(release, str) or not release:
            raise ValueError(f"{FORMAT_FILE}.framework_version: expected a version string, got {release!r}")
    if identity is None:
        return
    config = identity.get("config") if isinstance(identity, dict) else None
    if not isinstance(config, dict):
        raise ValueError(f"recipe:identity.config: expected a Recipe mapping, got {config!r}")
    if not isinstance(config.get("orchestrator"), dict):
        actual = type(config.get("orchestrator")).__name__
        raise ValueError(f"recipe:identity.config.orchestrator: expected a mapping, got {actual}")
    if "operators" in config:
        raise ValueError("recipe:identity.config.operators: expected absent, got top-level bindings")
    bindings = identity.get("implementations")
    if not isinstance(bindings, dict) or any(not isinstance(item, dict) for item in bindings.values()):
        raise ValueError(f"recipe:identity.implementations: expected a mapping of bindings, got {bindings!r}")
    run_id = identity.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise ValueError(f"recipe:identity.run_id: expected a nonempty string, got {run_id!r}")


def publish(directory):
    durable_publish(
        directory / FORMAT_FILE,
        encode_json(dict(schema_version=1, record_format=RECORD_FORMAT, framework_version=_CORSI_VERSION)),
    )


def _publish_owner_lease(directory: Path, lease: RunOwnerLease) -> None:
    durable_publish(
        directory / OWNER_LEASE_FILE,
        encode_json(lease.to_dict()) + b"\n",
        replace=True,
    )


def _write_owner_lease(
    directory: Path,
    *,
    entry_source: str,
    execution_mode: str,
    run_id: str | None = None,
) -> RunOwnerLease:
    pid = os.getpid()
    pgid = os.getpgrp() if hasattr(os, "getpgrp") else 0
    token = get_proc_start_token(pid) or f"pid:{pid}"
    lease = RunOwnerLease(
        pid=pid,
        pgid=pgid,
        proc_start_token=token,
        entry_source=normalize_entry_source(entry_source, default="cli"),
        execution_mode=normalize_execution_mode(execution_mode, default="os_light"),
        started_at=datetime.now(UTC).isoformat(),
        run_id=run_id,
        hostname=socket.gethostname(),
    )
    _publish_owner_lease(directory, lease)
    return lease


def read_run_owner_lease(run_dir: str | Path) -> RunOwnerLease | None:
    """Read and validate run-owner.json, returning None when missing or invalid."""
    directory = Path(run_dir)
    lease_path = directory / OWNER_LEASE_FILE
    if not lease_path.exists() or lease_path.is_symlink():
        return None
    try:
        payload = json.loads(read_regular(directory, OWNER_LEASE_FILE))
        if not isinstance(payload, dict):
            return None
        return RunOwnerLease.from_dict(payload)
    except (OSError, ValueError, TypeError):
        return None


def _probe_lock_held(lock_path: Path) -> bool | None:
    """Probe run.lock using a nonblocking shared lock when supported.

    Returns True if held exclusively, False if unheld/absent, or None when an
    unexpected OSError (such as EBADF/EIO on NFS) prevents determining lock state.
    """
    if not lock_path.is_file() or lock_path.is_symlink():
        return False
    try:
        with lock_path.open("rb") as handle:
            return _probe_lock_descriptor(handle.fileno())
    except FileNotFoundError:
        return False
    except OSError:
        return None


def _probe_lock_descriptor(fd: int) -> bool | None:
    if _fcntl is not None:
        try:
            _fcntl.flock(fd, _fcntl.LOCK_SH | _fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in _LOCK_CONTENTION_ERRNOS:
                return True
            return None
        try:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    try:
        return not lock_descriptor(fd, blocking=False)
    except BlockingIOError:
        return True
    except OSError:
        return None


def _load_recipe_identity_normal_endings(directory: Path) -> frozenset[str]:
    identity_path = directory / _RECIPE_IDENTITY_FILE
    if not identity_path.is_file() or identity_path.is_symlink():
        return frozenset()
    try:
        identity = json.loads(read_regular(directory, _RECIPE_IDENTITY_FILE))
    except (OSError, ValueError, TypeError):
        return frozenset()
    if not isinstance(identity, dict):
        return frozenset()
    collected: set[str] = set()
    for container in (identity, identity.get("config")):
        if not isinstance(container, dict):
            continue
        flat = container.get("orchestrator_normal_endings")
        if isinstance(flat, (list, tuple)):
            collected.update(item.strip().lower() for item in flat if isinstance(item, str) and item.strip())
        orch = container.get("orchestrator")
        if isinstance(orch, dict):
            declared = orch.get("normal_endings")
            if isinstance(declared, (list, tuple)):
                collected.update(item.strip().lower() for item in declared if isinstance(item, str) and item.strip())
    return frozenset(collected)


def _classify_run_finished_payload(
    status: object,
    reason: object,
    *,
    normal_endings: frozenset[str] = frozenset(),
) -> str:
    reason_text = reason.strip().lower() if isinstance(reason, str) else ""
    status_text = status.strip().lower() if isinstance(status, str) else ""
    if reason_text in _STOP_REASONS:
        return "stopped"
    if reason_text in _FAILED_REASONS or reason_text.endswith("_failed"):
        return "failed"
    if reason_text in _COMPLETED_REASONS or reason_text in normal_endings:
        return "completed"
    if status_text == "completed":
        return "completed"
    if status_text == "failed":
        return "failed"
    if "error" in reason_text or "exception" in reason_text or "fail" in reason_text:
        return "failed"
    return "stopped"


def _outcome_from_event(
    directory: Path,
    event: dict,
    *,
    normal_endings: frozenset[str] = frozenset(),
) -> tuple[str | None, bool]:
    kind = event.get("kind")
    if kind == "run_completed":
        return "completed", False
    if kind == "run_finished":
        return (
            _classify_run_finished_payload(event.get("status"), event.get("reason"), normal_endings=normal_endings),
            True,
        )
    if kind in ("run_stopped", "run_cancelled"):
        return "stopped", False
    if kind == "run_failed":
        return "failed", False
    metadata = event.get("metadata")
    if kind == "runtime_recorded" and isinstance(metadata, dict) and metadata.get("key") == "run:finished":
        artifacts = event.get("artifacts")
        if isinstance(artifacts, list) and artifacts and isinstance(artifacts[0], dict):
            artifact_path = artifacts[0].get("path")
            if isinstance(artifact_path, str) and artifact_path:
                try:
                    payload = json.loads(read_regular(directory, artifact_path))
                except (OSError, ValueError, TypeError):
                    return "stopped", True
                if isinstance(payload, dict):
                    return (
                        _classify_run_finished_payload(
                            payload.get("status"),
                            payload.get("reason"),
                            normal_endings=normal_endings,
                        ),
                        True,
                    )
        return "stopped", True
    return None, False


def _inspect_archive_outcome(directory: Path) -> tuple[str | None, bool]:
    """Read archive.jsonl without importing user modules and classify terminal state.

    Incomplete trailing lines without a newline are ignored. Unreconciled
    run:finished artifacts under runtime/ are honored and prevent resume.
    """
    normal_endings = _load_recipe_identity_normal_endings(directory)
    archive_path = directory / ARCHIVE_FILE
    outcome: str | None = None
    has_valid_event = False
    has_finished_record = False
    if archive_path.is_file() and not archive_path.is_symlink():
        try:
            with archive_path.open("rb") as handle:
                for raw_line in handle:
                    if not raw_line.endswith(b"\n"):
                        break
                    line = raw_line.strip()
                    if not line:
                        continue
                    if b'"kind":"usage_recorded"' in line or b'"kind": "usage_recorded"' in line:
                        has_valid_event = True
                        if not has_finished_record and outcome is not None:
                            outcome = None
                        continue
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    event = record.get("event") if isinstance(record.get("event"), dict) else record
                    has_valid_event = True
                    candidate, is_finished = _outcome_from_event(directory, event, normal_endings=normal_endings)
                    if candidate is not None:
                        outcome = candidate
                    elif not has_finished_record and outcome is not None:
                        # A resumed run appending new non-terminal events supersedes an earlier stop/failure.
                        outcome = None
                    if is_finished:
                        has_finished_record = True
        except OSError:
            pass
    finished_path = directory / _RUN_FINISHED_FILE
    if not has_finished_record and finished_path.is_file() and not finished_path.is_symlink():
        has_finished_record = True
        try:
            payload = json.loads(read_regular(directory, _RUN_FINISHED_FILE))
        except (OSError, ValueError, TypeError):
            outcome = "stopped"
        else:
            if isinstance(payload, dict):
                outcome = _classify_run_finished_payload(
                    payload.get("status"),
                    payload.get("reason"),
                    normal_endings=normal_endings,
                )
            else:
                outcome = "stopped"
    runtime_dir = directory / "runtime"
    has_prepared_marker = False
    if runtime_dir.is_dir() and not runtime_dir.is_symlink():
        try:
            has_prepared_marker = any(
                item.is_file() and not item.name.startswith(".archive-") for item in runtime_dir.iterdir()
            )
        except OSError:
            has_prepared_marker = False
    has_resumable_state = not has_finished_record and (directory / FORMAT_FILE).is_file() and (
        has_valid_event or has_prepared_marker
    )
    return outcome, has_resumable_state


def resolve_run_liveness(run_dir: str | Path) -> ResolvedRunLiveness:
    """Resolve deterministic run liveness from run.lock, run-owner.json, and archive."""
    directory = Path(run_dir)
    if not directory.is_dir():
        return ResolvedRunLiveness(
            status="unobserved",
            lock_held=False,
            owner=None,
            can_stop=False,
            can_resume=False,
        )
    lock_path = directory / LOCK_FILE
    lock_held = _probe_lock_held(lock_path)
    owner = read_run_owner_lease(directory)
    if lock_held is None:
        return ResolvedRunLiveness(
            status="unobserved",
            lock_held=False,
            owner=owner,
            can_stop=False,
            can_resume=False,
            reason="lock_probe_failed",
        )
    is_container_owner = owner is not None and owner.execution_mode == "container"
    if lock_held:
        if is_container_owner:
            return ResolvedRunLiveness(
                status="running",
                lock_held=True,
                owner=owner,
                can_stop=False,
                can_resume=False,
                reason="container_owned",
            )
        if owner is not None and verify_process_identity(owner.pid, owner.proc_start_token):
            return ResolvedRunLiveness(
                status="running",
                lock_held=True,
                owner=owner,
                can_stop=True,
                can_resume=False,
            )
        return ResolvedRunLiveness(
            status="running",
            lock_held=True,
            owner=owner,
            can_stop=False,
            can_resume=False,
            reason="lock_held_owner_unverified",
        )
    outcome, has_resumable_state = _inspect_archive_outcome(directory)
    if outcome == "completed":
        return ResolvedRunLiveness(
            status="completed",
            lock_held=False,
            owner=owner,
            can_stop=False,
            can_resume=False,
        )
    if outcome == "stopped":
        return ResolvedRunLiveness(
            status="stopped",
            lock_held=False,
            owner=owner,
            can_stop=False,
            can_resume=has_resumable_state,
        )
    if outcome == "failed":
        return ResolvedRunLiveness(
            status="failed",
            lock_held=False,
            owner=owner,
            can_stop=False,
            can_resume=has_resumable_state,
        )
    if is_container_owner:
        return ResolvedRunLiveness(
            status="unobserved",
            lock_held=False,
            owner=owner,
            can_stop=False,
            can_resume=False,
            reason="container_liveness_unverified",
        )
    if owner is not None or has_resumable_state or lock_path.exists():
        return ResolvedRunLiveness(
            status="failed",
            lock_held=False,
            owner=owner,
            can_stop=False,
            can_resume=has_resumable_state,
            reason="process_exited_without_terminal_event",
        )
    return ResolvedRunLiveness(
        status="unobserved",
        lock_held=False,
        owner=None,
        can_stop=False,
        can_resume=False,
    )


def _wait_for_lock_release(lock_path: Path, timeout: float, interval: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if _probe_lock_held(lock_path) is False:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval, remaining))


def stop_run_verified(
    run_dir: str | Path,
    *,
    grace_seconds: float = 10.0,
    poll_interval: float = 0.05,
) -> ResolvedRunLiveness:
    """Stop a run only after verifying its owner process identity against run-owner.json.

    Escalates SIGINT -> SIGTERM -> SIGKILL with bounded waits while re-verifying
    process start identity before each signal.
    """
    directory = Path(run_dir)
    current = resolve_run_liveness(directory)
    if not current.lock_held:
        return current
    owner = current.owner
    if owner is not None and owner.execution_mode == "container":
        return ResolvedRunLiveness(
            status="running",
            lock_held=True,
            owner=owner,
            can_stop=False,
            can_resume=False,
            reason="container_owned",
        )
    if owner is None or not owner.proc_start_token or not verify_process_identity(owner.pid, owner.proc_start_token):
        return ResolvedRunLiveness(
            status="running",
            lock_held=True,
            owner=owner,
            can_stop=False,
            can_resume=False,
            reason="pid_identity_mismatch",
        )
    lock_path = directory / LOCK_FILE
    interval = max(0.01, poll_interval)
    total_grace = max(0.0, grace_seconds)
    int_grace = total_grace * 0.5
    term_grace = total_grace - int_grace
    for sig, wait_budget in (
        (signal.SIGINT, int_grace),
        (signal.SIGTERM, term_grace),
        (signal.SIGKILL, 3.0),
    ):
        if _probe_lock_held(lock_path) is False:
            break
        try:
            sent = signal_process_group_verified(owner.pid, owner.pgid, owner.proc_start_token, sig)
        except PermissionError:
            return ResolvedRunLiveness(
                status="running",
                lock_held=True,
                owner=owner,
                can_stop=False,
                can_resume=False,
                reason="permission_denied",
            )
        if not sent:
            if _probe_lock_held(lock_path) is False:
                break
            return ResolvedRunLiveness(
                status="running",
                lock_held=True,
                owner=owner,
                can_stop=False,
                can_resume=False,
                reason="pid_identity_mismatch",
            )
        if _wait_for_lock_release(lock_path, wait_budget, interval):
            break
    return resolve_run_liveness(directory)


@contextmanager
def _open_run(
    directory,
    recipe,
    *,
    resume,
    cancelled=lambda: False,
    validated=None,
    execution_environment=None,
    pythonpath_override=None,
    entry_source: str | None = None,
    execution_mode: str | None = None,
):
    directory = Path(directory).resolve()
    resolved_entry_source = normalize_entry_source(
        entry_source or os.environ.get("CORSI_ENTRY_SOURCE"),
        default="cli",
    )
    resolved_execution_mode = normalize_execution_mode(
        execution_mode or os.environ.get("CORSI_EXECUTION_MODE"),
        default="os_light",
    )
    from corsi.kernel.assembly import RunBusy, RunConflict, _assemble, recipe_identity_path
    from corsi.kernel.recipe import normalize_recipe

    if recipe is not None and not isinstance(recipe, ResolvedRecipe):
        raise TypeError("Expected a ResolvedRecipe")
    if resume and not directory.is_dir():
        raise RunConflict("Run directory does not exist")
    if not resume and directory.exists() and any(directory.iterdir()):
        raise RunConflict("New run directory must be empty")
    # Revalidate current inputs and runtime before creating any business files.
    from corsi.kernel.dispatch.preflight import environment_checks

    def read_identity():
        identity_file = directory / recipe_identity_path()
        identity = None
        try:
            if identity_file.exists() or identity_file.is_symlink():
                identity = json.loads(read_regular(directory, recipe_identity_path()))
                if not isinstance(identity, dict):
                    raise ValueError(f"recipe:identity: expected an object, got {identity!r}")
            validate(directory, identity)
        except (OSError, ValueError) as exc:
            raise RunConflict(f"Cannot open run identity: {exc}") from exc
        return identity

    candidate = recipe
    if resume:
        identity = read_identity()
        if identity is not None and candidate is None:
            candidate = ResolvedRecipe(identity["config"], {})
    if candidate is None:
        raise RunConflict("Run configuration is unavailable")
    candidate_config = copy.deepcopy(candidate.config)
    effective_override = effective_pythonpath_override(pythonpath_override)
    checked = (
        validated
        if validated is not None
        else normalize_recipe(
            candidate_config,
            base_dir=candidate.base_dir or directory,
            cancelled=cancelled,
            frozen=True,
            pythonpath_override=effective_override,
        )
    )
    if recipe is not None and recipe.implementations and recipe.implementations != checked.implementations:
        raise RunConflict("Selected implementation changed since loading")
    if recipe is not None and not recipe.implementations:
        recipe = checked
    environment_config = checked.config
    if resume and (directory / "preparation/prices.yaml").is_file():
        environment_config["loop"]["budget"]["price_file"] = str(directory / "preparation/prices.yaml")
    checks = (
        environment_checks(
            environment_config,
            run_dir=directory,
            resume=resume,
            input_resources=checked.input_resources,
        )
        if validated is None
        else []
    )
    if failed(checks):
        raise PreflightError(checks)
    if cancelled():
        raise InterruptedError("Run preparation cancelled before resource creation")
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "run.lock").open("a+b") as lock:
        try:
            if not lock_descriptor(lock.fileno(), blocking=False):
                raise BlockingIOError("Lock is held")
        except BlockingIOError:
            raise RunBusy("Run is owned by another scheduler") from None
        with ExitStack() as log_stack:
            if resume:
                if read_identity() != identity:
                    raise RunConflict("Recipe identity changed during run preflight")
                run_id = identity.get("run_id") if isinstance(identity, dict) else None
                lease = _write_owner_lease(
                    directory,
                    entry_source=resolved_entry_source,
                    execution_mode=resolved_execution_mode,
                    run_id=run_id if isinstance(run_id, str) else None,
                )
            else:
                if any(item.name != "run.lock" for item in directory.iterdir()):
                    raise RunConflict("New run directory must be empty")
                publish(directory)
                lease = _write_owner_lease(
                    directory,
                    entry_source=resolved_entry_source,
                    execution_mode=resolved_execution_mode,
                )
            prepared = _assemble(
                directory,
                recipe,
                resume=resume,
                cancelled=cancelled,
                log_stack=log_stack,
                validated=checked,
                execution_environment=execution_environment,
                pythonpath_override=effective_override,
            )
            prepared_run_id = getattr(prepared, "run_id", None)
            if isinstance(prepared_run_id, str) and prepared_run_id and lease.run_id != prepared_run_id:
                lease = replace(lease, run_id=prepared_run_id)
                _publish_owner_lease(directory, lease)
            record_recent_run(directory, entry_source=resolved_entry_source)
            try:
                if not resume and execution_environment is not None:
                    log_stack.enter_context(execution_environment(checked.execution_config))
                yield prepared
            finally:
                prepared.close()


def create_run(
    recipe: ResolvedRecipe,
    *,
    run_dir: str | Path,
    cancelled=lambda: False,
    execution_environment=None,
    pythonpath_override=None,
    entry_source: str | None = None,
    execution_mode: str | None = None,
):
    return _open_run(
        run_dir,
        recipe,
        resume=False,
        cancelled=cancelled,
        execution_environment=execution_environment,
        pythonpath_override=pythonpath_override,
        entry_source=entry_source,
        execution_mode=execution_mode,
    )


def resume_run(
    run_dir: str | Path,
    *,
    recipe: ResolvedRecipe | None = None,
    cancelled=lambda: False,
    execution_environment=None,
    pythonpath_override=None,
    entry_source: str | None = None,
    execution_mode: str | None = None,
):
    return _open_run(
        run_dir,
        recipe,
        resume=True,
        cancelled=cancelled,
        execution_environment=execution_environment,
        pythonpath_override=pythonpath_override,
        entry_source=entry_source,
        execution_mode=execution_mode,
    )


def open_preflighted_run(
    run_dir: str | Path,
    *,
    checked_recipe: ResolvedRecipe,
    resume: bool,
    cancelled=lambda: False,
    execution_environment=None,
    pythonpath_override=None,
    entry_source: str | None = None,
    execution_mode: str | None = None,
):
    """Open a run after the caller has preflighted its exact Recipe and inputs.

    The caller must validate dependencies for the same run directory and
    operation immediately before opening. A new run captures the checked
    configuration. A resumed run loads its identity from the run directory.
    The kernel still checks the run identity, acquires ownership and reconciles
    durable state before returning the active run.
    """
    if not isinstance(checked_recipe, ResolvedRecipe):
        raise TypeError("Expected a preflighted ResolvedRecipe")
    recipe = None if resume else checked_recipe
    return _open_run(
        run_dir,
        recipe,
        resume=resume,
        cancelled=cancelled,
        validated=checked_recipe,
        execution_environment=execution_environment,
        pythonpath_override=pythonpath_override,
        entry_source=entry_source,
        execution_mode=execution_mode,
    )
