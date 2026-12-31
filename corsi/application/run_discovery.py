# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-import read-only run discovery across CO-RSI home, workspaces, and recent runs."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from corsi.application.home import (
    DEFAULT_WORKSPACE_ID,
    _legacy_host_archive,
    corsi_home,
    default_runs_dir,
    list_run_roots,
    make_workspace_id,
)
from corsi.contracts.recipe import orchestrator_display_name
from corsi.contracts.run_lease import (
    RUN_ENTRY_SOURCES,
    RUN_EXECUTION_MODES,
    ResolvedRunLiveness,
)
from corsi.substrate.storage.run_registry import list_recent_runs

_RUN_MARKERS = ("run-format.json", "run.lock", "run-owner.json", "archive.jsonl")
_RECIPE_CANDIDATES = (
    ("run_dir", "input/recipe.yaml"),
    ("run_root", "experiment/input/recipe.yaml"),
    ("run_root", "input/recipe.yaml"),
    ("run_dir", "recipe.yaml"),
    ("run_root", "recipe.yaml"),
    ("run_root", "experiment/recipe.yaml"),
)
_ARTIFACT_CANDIDATES = (
    ("run_dir", "input/artifact.json"),
    ("run_root", "experiment/input/artifact.json"),
    ("run_root", "input/artifact.json"),
)
_ATTEMPT_NUM_RE = re.compile(r"attempt-(\d+)(?:-|$)")
_TAIL_SCAN_BYTES = 65536


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _read_yaml_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _resolve_liveness(run_dir: Path) -> ResolvedRunLiveness:
    from corsi.kernel.state.run import resolve_run_liveness

    return resolve_run_liveness(run_dir)


def host_pid_int(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def probe_host_pid_alive(pid: int) -> bool | None:
    """Return True if alive, False if absent, or None if indeterminate."""
    if os.name == "nt":
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def resolve_host_liveness_status(liveness: Any, job: dict) -> str:
    # A confirmed user stop may leave an incomplete evaluation. Keep the
    # evaluation outcome in the report and the user's action in Lab history.
    status = job.get("status")
    if liveness.status == "unobserved" and status in ("stopped", "failed"):
        return status
    if liveness.status == "failed" and status in ("stopping", "stopped"):
        if job.get("stop_requested_at") or liveness.reason == "process_exited_without_terminal_event":
            return status
    return liveness.status


def host_execution_state(host_run_dir: Path | None, job: dict) -> dict | None:
    """Reconcile a persisted receipt with the run lease or the pre-lock host process."""
    status = job.get("status")
    if host_run_dir and any((host_run_dir / marker).is_file() for marker in ("run.lock", "run-owner.json")):
        liveness = _resolve_liveness(host_run_dir)
        if liveness.owner is not None and liveness.owner.execution_mode == "container":
            return None
        if liveness.status == "running":
            return dict(
                status="running",
                source="lease",
                lock_held=True,
                can_stop=liveness.can_stop,
                owner=liveness.owner.to_dict() if liveness.owner is not None else None,
                error=liveness.reason,
            )
        if liveness.status in ("completed", "stopped", "failed"):
            resolved_status = resolve_host_liveness_status(liveness, job)
            return dict(
                status=resolved_status,
                source="lease",
                lock_held=False,
                can_resume=liveness.can_resume,
                error=None if resolved_status == "stopped" else liveness.reason,
            )
    if job.get("host") and status in ("running", "stopping"):
        host_pid = host_pid_int(job.get("host_pid"))
        host_token = job.get("host_proc_start_token")
        has_token = isinstance(host_token, str) and bool(host_token)
        if host_pid is None and not job.get("current_step"):
            return dict(status="unknown", source="process", error="缺少宿主进程及运行阶段记录")
        if host_pid is not None and has_token:
            from corsi.substrate.process.process_scope import process_identity_state

            id_state = process_identity_state(host_pid, host_token)
            if id_state == "match":
                return dict(status="running", source="process")
            if id_state == "unknown":
                return dict(status="unknown", source="process", error="无法确认宿主进程状态")
        elif host_pid is not None:
            alive = probe_host_pid_alive(host_pid)
            if alive is not False:
                return dict(
                    status="unknown",
                    source="process",
                    error="缺少宿主进程身份令牌，无法确认宿主进程状态",
                )
        return dict(
            status="failed",
            source="process",
            retryable=True,
            error="prepare 阶段中断或进程已退出，可重新运行",
        )
    return None


def _has_run_marker(directory: Path) -> bool:
    return any((directory / name).exists() for name in _RUN_MARKERS)


def is_local_run_dir(directory: Path, *, require_marker: bool = False) -> bool:
    """Exclude linked directories and markers while allowing resolved parent symlinks."""
    try:
        if directory.is_symlink() or directory.resolve() != directory.parent.resolve() / directory.name:
            return False
        if any((directory / name).is_symlink() for name in _RUN_MARKERS):
            return False
        return not require_marker or any((directory / name).is_file() for name in _RUN_MARKERS)
    except (OSError, RuntimeError):
        return False


def _has_input_manifest(input_dir: Path) -> bool:
    return (input_dir / "recipe.yaml").is_file() or (input_dir / "artifact.json").is_file()


def _has_run_hints(run_root: Path, has_input: bool, job_entry: dict[str, Any] | None) -> bool:
    return has_input or job_entry is not None or (run_root / "mcp-run.json").is_file()


def _load_workspace_jobs(runs_dir: Path) -> tuple[dict[str, dict[str, Any]], dict[Path, dict[str, Any]]]:
    payload = _read_json_dict(runs_dir / ".rsi_lab" / "jobs.json")
    if payload is None:
        return {}, {}
    raw_jobs = payload.get("jobs")
    if not isinstance(raw_jobs, dict):
        return {}, {}
    by_name: dict[str, dict[str, Any]] = {}
    by_root: dict[Path, dict[str, Any]] = {}
    for name, entry in raw_jobs.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        by_name[name] = entry
        raw_root = entry.get("run_root")
        if isinstance(raw_root, str) and raw_root.strip():
            try:
                by_root[Path(raw_root).expanduser().resolve()] = entry
            except OSError:
                continue
    return by_name, by_root


def _candidate_run_dir(run_root: Path, *, job_entry: dict[str, Any] | None = None) -> Path | None:
    exp_run = run_root / "experiment" / "run"
    exp_has_input = _has_input_manifest(run_root / "experiment" / "input")
    if exp_run.is_dir() and (_has_run_marker(exp_run) or _has_run_hints(run_root, exp_has_input, job_entry)):
        return exp_run

    nested_run = run_root / "run"
    nested_has_input = _has_input_manifest(run_root / "input")
    if nested_run.is_dir() and (_has_run_marker(nested_run) or _has_run_hints(run_root, nested_has_input, job_entry)):
        return nested_run

    if _has_run_marker(run_root):
        return run_root
    if exp_has_input:
        return exp_run
    if nested_has_input or job_entry is not None:
        return nested_run
    return None


def _infer_run_root_from_run_dir(run_dir: Path) -> Path:
    if run_dir.name == "run" and run_dir.parent.name == "experiment":
        return run_dir.parent.parent
    if run_dir.name == "run":
        return run_dir.parent
    return run_dir


def _first_json(run_root: Path, run_dir: Path, candidates: tuple[tuple[str, str], ...]) -> dict[str, Any] | None:
    anchors = {"run_root": run_root, "run_dir": run_dir}
    for anchor_key, rel_path in candidates:
        base = anchors.get(anchor_key)
        if base is None:
            continue
        data = _read_json_dict(base / rel_path)
        if data is not None:
            return data
    return None


def _first_yaml(run_root: Path, run_dir: Path, candidates: tuple[tuple[str, str], ...]) -> dict[str, Any] | None:
    anchors = {"run_root": run_root, "run_dir": run_dir}
    for anchor_key, rel_path in candidates:
        base = anchors.get(anchor_key)
        if base is None:
            continue
        data = _read_yaml_dict(base / rel_path)
        if data is not None:
            return data
    return None


def _extract_recipe_metadata(
    recipe_doc: dict[str, Any] | None,
) -> tuple[str | None, str | None, str | None, str | None]:
    if not isinstance(recipe_doc, dict):
        return None, None, None, None
    raw_name = recipe_doc.get("name")
    recipe_name = raw_name if isinstance(raw_name, str) and raw_name.strip() else None

    target = recipe_doc.get("target")
    raw_kind = target.get("kind") if isinstance(target, dict) else None
    target_kind = raw_kind if isinstance(raw_kind, str) and raw_kind.strip() else None

    orch = recipe_doc.get("orchestrator")
    orchestrator: str | None = None
    if isinstance(orch, dict):
        if orch.get("module") is not None or orch.get("use") is not None:
            orchestrator = orchestrator_display_name(orch, default=None)
    elif isinstance(orch, str) and orch.strip():
        orchestrator = orch.strip()

    evaluation = recipe_doc.get("evaluation")
    bench = evaluation.get("benchmark") if isinstance(evaluation, dict) else None
    benchmark: str | None = None
    if isinstance(bench, dict):
        raw_bench = bench.get("use") or bench.get("name")
        benchmark = raw_bench if isinstance(raw_bench, str) and raw_bench.strip() else None
    elif isinstance(bench, str) and bench.strip():
        benchmark = bench.strip()

    return recipe_name, target_kind, orchestrator, benchmark


def _infer_entry_source(
    liveness: ResolvedRunLiveness,
    *,
    run_root: Path,
    run_dir: Path,
    mcp_meta: dict[str, Any] | None,
    artifact_meta: dict[str, Any] | None,
    jobs_meta: dict[str, Any] | None,
    run_format: dict[str, Any] | None,
    recent_entry_source: str | None = None,
) -> str:
    if liveness.owner is not None:
        return liveness.owner.entry_source
    if isinstance(artifact_meta, dict):
        declared = artifact_meta.get("entry_source")
        if isinstance(declared, str) and declared in RUN_ENTRY_SOURCES:
            return declared
    if mcp_meta is not None:
        return "mcp"
    if jobs_meta is not None or artifact_meta is not None:
        return "lab"
    if run_dir.name == "run" and run_dir.parent.name == "experiment":
        return "lab"
    if (run_root / "experiment").is_dir():
        return "lab"
    if isinstance(recent_entry_source, str) and recent_entry_source in RUN_ENTRY_SOURCES:
        return recent_entry_source
    if run_format is not None:
        return "cli"
    return "external"


def _infer_execution_mode(
    liveness: ResolvedRunLiveness,
    *,
    mcp_meta: dict[str, Any] | None,
    artifact_meta: dict[str, Any] | None,
    jobs_meta: dict[str, Any] | None = None,
) -> str | None:
    if liveness.owner is not None:
        return liveness.owner.execution_mode
    for source in (artifact_meta, mcp_meta, jobs_meta):
        if isinstance(source, dict):
            mode = source.get("execution_mode")
            if isinstance(mode, str) and mode in RUN_EXECUTION_MODES:
                return mode
    return None


def _mtime_iso(paths: Sequence[Path]) -> str | None:
    latest_mtime: float | None = None
    for path in paths:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if latest_mtime is None or mtime > latest_mtime:
            latest_mtime = mtime
    if latest_mtime is None:
        return None
    return datetime.fromtimestamp(latest_mtime, tz=UTC).isoformat()


def _parse_sort_timestamp(value: str | None) -> float:
    if not isinstance(value, str) or not value.strip():
        return 0.0
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _parse_event_instant(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt


def _attempt_round_number(key: object, explicit: object, evolution_round: object) -> int | None:
    if type(explicit) is int and explicit > 0:
        return explicit
    if type(evolution_round) is int and evolution_round >= 0:
        return evolution_round + 1
    match = _ATTEMPT_NUM_RE.match(str(key))
    return int(match.group(1)) + 1 if match else None


def _decode_archive_event(raw_line: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(raw_line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    event = record.get("event") if isinstance(record.get("event"), dict) else record
    return event if isinstance(event, dict) else None


def _tail_latest_timestamp(archive_path: Path, size: int) -> tuple[str | None, datetime | None]:
    updated: str | None = None
    latest: datetime | None = None
    if size <= 0:
        return None, None
    try:
        with archive_path.open("rb") as handle:
            offset = max(0, size - _TAIL_SCAN_BYTES)
            handle.seek(offset)
            raw = handle.read()
    except OSError:
        return None, None
    lines = raw.splitlines(keepends=True)
    if offset > 0 and lines:
        lines = lines[1:]
    for raw_line in reversed(lines):
        if not raw_line.endswith(b"\n"):
            continue
        event = _decode_archive_event(raw_line)
        if event is None:
            continue
        timestamp = event.get("observed_at") or event.get("occurred_at")
        instant = _parse_event_instant(timestamp)
        if instant is not None and (latest is None or instant > latest):
            updated, latest = str(timestamp), instant
            break
    return updated, latest


def _read_archive_summary(run_dir: Path) -> tuple[str | None, str | None, dict[str, Any]]:
    """Lightweight archive.jsonl scan that never reads or hashes artifact blobs."""
    archive_path = run_dir / "archive.jsonl"
    if not archive_path.exists() and not archive_path.is_symlink():
        return (
            None,
            None,
            {
                "archive_status": "no_log",
                "attempts": 0,
                "rounds_started": 0,
                "selected_version": None,
                "has_result": False,
                "error": None,
            },
        )
    if archive_path.is_symlink() or not archive_path.is_file():
        return (
            None,
            None,
            {
                "archive_status": "corrupt",
                "attempts": 0,
                "rounds_started": 0,
                "selected_version": None,
                "has_result": False,
                "error": "archive.jsonl is not a regular file",
            },
        )

    from corsi.kernel.state.run import (
        _RUN_FINISHED_FILE,
        _classify_run_finished_payload,
        _load_recipe_identity_normal_endings,
        _outcome_from_event,
    )

    normal_endings = _load_recipe_identity_normal_endings(run_dir)
    run_id: str | None = None
    updated_at: str | None = None
    latest_dt: datetime | None = None
    attempts: set[str] = set()
    round_numbers: set[int] = set()
    selected_version: str | None = None
    terminal_status: str | None = None
    has_finished_record = False
    corrupt_lines = 0
    file_size = 0

    try:
        file_size = archive_path.stat().st_size
        with archive_path.open("rb") as handle:
            for raw_line in handle:
                if not raw_line.endswith(b"\n"):
                    break
                if not raw_line.strip():
                    continue
                is_usage_line = (
                    b'"kind":"usage_recorded"' in raw_line or b'"kind": "usage_recorded"' in raw_line
                )
                if run_id is not None and is_usage_line:
                    # Skip metering rows during discovery to avoid parsing large volumes
                    # and never read or SHA-256 hash referenced usage artifact blobs.
                    if not has_finished_record and terminal_status is not None:
                        terminal_status = None
                    continue
                event = _decode_archive_event(raw_line)
                if event is None:
                    corrupt_lines += 1
                    continue
                if run_id is None:
                    raw_run_id = event.get("run_id")
                    if isinstance(raw_run_id, str) and raw_run_id.strip():
                        run_id = raw_run_id
                timestamp = event.get("observed_at") or event.get("occurred_at")
                instant = _parse_event_instant(timestamp)
                if instant is not None and (latest_dt is None or instant > latest_dt):
                    updated_at, latest_dt = str(timestamp), instant

                kind = event.get("kind")
                metadata = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
                if kind == "attempt_started":
                    attempt_id = event.get("attempt_id")
                    if isinstance(attempt_id, str) and attempt_id:
                        attempts.add(attempt_id)
                    number = _attempt_round_number(
                        attempt_id,
                        metadata.get("round"),
                        metadata.get("evolution_round"),
                    )
                    if number is not None:
                        round_numbers.add(number)
                elif kind == "version_promoted":
                    snapshot = event.get("snapshot")
                    snapshot_id = snapshot.get("snapshot_id") if isinstance(snapshot, dict) else None
                    if isinstance(snapshot_id, str) and snapshot_id:
                        selected_version = snapshot_id
                candidate, is_finished = _outcome_from_event(run_dir, event, normal_endings=normal_endings)
                if candidate is not None:
                    terminal_status = candidate
                elif not has_finished_record and terminal_status is not None:
                    terminal_status = None
                if is_finished:
                    has_finished_record = True
    except OSError as exc:
        return (
            None,
            None,
            {
                "archive_status": "corrupt",
                "attempts": 0,
                "rounds_started": 0,
                "selected_version": None,
                "has_result": False,
                "error": str(exc),
            },
        )

    finished_path = run_dir / _RUN_FINISHED_FILE
    if not has_finished_record and finished_path.is_file() and not finished_path.is_symlink():
        try:
            payload = json.loads(finished_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            terminal_status = "stopped"
        else:
            if isinstance(payload, dict):
                terminal_status = _classify_run_finished_payload(
                    payload.get("status"),
                    payload.get("reason"),
                    normal_endings=normal_endings,
                )
            else:
                terminal_status = "stopped"

    tail_updated, tail_dt = _tail_latest_timestamp(archive_path, file_size)
    if tail_dt is not None and (latest_dt is None or tail_dt > latest_dt):
        updated_at = tail_updated

    has_result = terminal_status == "completed"
    archive_status = terminal_status or ("corrupt" if corrupt_lines and not attempts else "unknown")
    error = f"{corrupt_lines} malformed archive line(s)" if corrupt_lines else None
    summary = {
        "archive_status": archive_status,
        "attempts": len(attempts),
        "rounds_started": max(round_numbers, default=len(attempts)),
        "selected_version": selected_version,
        "has_result": has_result,
        "error": error,
    }
    return run_id, updated_at, summary


def _expand_explicit_roots(
    workspaces_or_root: Path | str | Sequence[Path | str],
    *,
    home: Path | str | None,
    include_default: bool,
) -> list[dict[str, Any]]:
    raw_items: Sequence[Path | str]
    if isinstance(workspaces_or_root, (str, Path)):
        raw_items = (workspaces_or_root,)
    else:
        raw_items = tuple(workspaces_or_root)

    roots: list[dict[str, Any]] = []
    seen_dirs: set[Path] = set()

    def _add_root(runs_dir: Path, meta: dict[str, Any]) -> None:
        try:
            resolved_runs = runs_dir.expanduser().resolve()
        except OSError:
            return
        if resolved_runs in seen_dirs:
            return
        seen_dirs.add(resolved_runs)
        roots.append({**meta, "runs_dir": str(resolved_runs)})

    for item in raw_items:
        try:
            resolved = Path(item).expanduser().resolve()
        except OSError:
            continue
        if not resolved.is_dir():
            continue
        workspace_path = resolved.parent if resolved.name == "local_runs" else resolved
        ws_meta = {
            "workspace_id": make_workspace_id(workspace_path),
            "workspace_name": workspace_path.name or str(workspace_path),
            "workspace_path": str(workspace_path),
            "workspace_kind": "project",
        }
        local_runs = resolved / "local_runs"
        if not local_runs.is_symlink() and local_runs.is_dir():
            _add_root(local_runs, {**ws_meta, "_skip_names": frozenset({"local_runs"})})
        skip_names = frozenset({"local_runs"}) if local_runs.is_dir() else frozenset()
        _add_root(resolved, {**ws_meta, "_skip_names": skip_names})
        legacy_host = _legacy_host_archive(workspace_path, home=home)
        if legacy_host is not None:
            _add_root(legacy_host, ws_meta)

    if include_default:
        default_home = corsi_home(home)
        _add_root(
            default_runs_dir(home),
            {
                "workspace_id": DEFAULT_WORKSPACE_ID,
                "workspace_name": "Default",
                "workspace_path": str(default_home),
                "workspace_kind": "default",
            },
        )
    return roots


def _inspect_run(
    run_root: Path,
    run_dir: Path,
    root_meta: dict[str, Any],
    *,
    jobs_meta: dict[str, Any] | None = None,
    recent_entry_source: str | None = None,
) -> dict[str, Any]:
    liveness = _resolve_liveness(run_dir)
    run_format = _read_json_dict(run_dir / "run-format.json")
    mcp_meta = _read_json_dict(run_root / "mcp-run.json") or _read_json_dict(run_dir / "mcp-run.json")
    artifact_meta = _first_json(run_root, run_dir, _ARTIFACT_CANDIDATES)
    recipe_doc = _first_yaml(run_root, run_dir, _RECIPE_CANDIDATES)
    recipe_name, target_kind, orchestrator, benchmark = _extract_recipe_metadata(recipe_doc)
    archive_run_id, archive_updated_at, archive_summary = _read_archive_summary(run_dir)

    owner = liveness.owner
    run_id: str | None = None
    for candidate_id in (
        owner.run_id if owner is not None else None,
        archive_run_id,
        run_format.get("run_id") if isinstance(run_format, dict) else None,
        mcp_meta.get("run_id") if isinstance(mcp_meta, dict) else None,
    ):
        if isinstance(candidate_id, str) and candidate_id.strip():
            run_id = candidate_id
            break

    entry_source = _infer_entry_source(
        liveness,
        run_root=run_root,
        run_dir=run_dir,
        mcp_meta=mcp_meta,
        artifact_meta=artifact_meta,
        jobs_meta=jobs_meta,
        run_format=run_format,
        recent_entry_source=recent_entry_source,
    )
    execution_mode = _infer_execution_mode(
        liveness,
        mcp_meta=mcp_meta,
        artifact_meta=artifact_meta,
        jobs_meta=jobs_meta,
    )

    started_at: str | None = None
    for candidate_ts in (
        owner.started_at if owner is not None else None,
        mcp_meta.get("started_at") if isinstance(mcp_meta, dict) else None,
        jobs_meta.get("started_at") if isinstance(jobs_meta, dict) else None,
        artifact_meta.get("created_at") if isinstance(artifact_meta, dict) else None,
    ):
        if isinstance(candidate_ts, str) and candidate_ts.strip():
            started_at = candidate_ts
            break

    updated_at: str | None = None
    for candidate_ts in (
        archive_updated_at,
        mcp_meta.get("updated_at") if isinstance(mcp_meta, dict) else None,
        jobs_meta.get("finished_at") if isinstance(jobs_meta, dict) else None,
        jobs_meta.get("started_at") if isinstance(jobs_meta, dict) else None,
        owner.started_at if owner is not None else None,
    ):
        if isinstance(candidate_ts, str) and candidate_ts.strip():
            updated_at = candidate_ts
            break
    if updated_at is None:
        updated_at = _mtime_iso(
            (
                run_dir / "archive.jsonl",
                run_dir / "run-owner.json",
                run_dir / "run-format.json",
                run_dir / "run.lock",
                run_root / "mcp-run.json",
                run_root / "input" / "recipe.yaml",
                run_root / "input" / "artifact.json",
                run_dir,
                run_root,
            )
        )

    status = liveness.status
    can_stop = liveness.can_stop
    can_resume = liveness.can_resume
    if (
        execution_mode == "container"
        and not liveness.lock_held
        and liveness.reason == "process_exited_without_terminal_event"
    ):
        status = "unobserved"
        can_stop = False
        can_resume = False

    return {
        "run_id": run_id,
        "run_name": run_root.name,
        "workspace_id": root_meta.get("workspace_id"),
        "workspace_name": root_meta.get("workspace_name"),
        "workspace_path": root_meta.get("workspace_path"),
        "run_root": str(run_root),
        "run_dir": str(run_dir),
        "status": status,
        "lock_held": liveness.lock_held,
        "can_stop": can_stop,
        "can_resume": can_resume,
        "entry_source": entry_source,
        "execution_mode": execution_mode,
        "started_at": started_at,
        "updated_at": updated_at,
        "recipe_name": recipe_name,
        "target_kind": target_kind,
        "orchestrator": orchestrator,
        "benchmark": benchmark,
        "summary": archive_summary,
    }


def _discover_recent_runs(
    *,
    home: Path | str | None,
    seen_run_dirs: set[Path],
    jobs_cache: dict[Path, tuple[dict[str, dict[str, Any]], dict[Path, dict[str, Any]]]],
) -> list[dict[str, Any]]:
    discovered: list[dict[str, Any]] = []
    for entry in list_recent_runs(home=home):
        raw_dir = entry.get("run_dir")
        if not isinstance(raw_dir, str) or not raw_dir.strip():
            continue
        try:
            run_dir = Path(raw_dir).expanduser().resolve()
        except OSError:
            continue
        if run_dir in seen_run_dirs or not run_dir.is_dir():
            continue
        if not _has_run_marker(run_dir):
            continue
        seen_run_dirs.add(run_dir)
        run_root = _infer_run_root_from_run_dir(run_dir)
        parent_dir = run_root.parent
        cached_jobs = jobs_cache.get(parent_dir)
        if cached_jobs is None:
            cached_jobs = _load_workspace_jobs(parent_dir)
            jobs_cache[parent_dir] = cached_jobs
        by_name, by_root = cached_jobs
        jobs_meta = by_name.get(run_root.name) or by_root.get(run_root)
        recent_meta = {
            "workspace_id": None,
            "workspace_name": "Recent",
            "workspace_path": str(parent_dir),
            "workspace_kind": "recent",
        }
        discovered.append(
            _inspect_run(
                run_root,
                run_dir,
                recent_meta,
                jobs_meta=jobs_meta,
                recent_entry_source=entry.get("entry_source"),
            )
        )
    return discovered


def discover_runs(
    workspaces_or_root: Path | str | Sequence[Path | str] | None = None,
    *,
    home: Path | str | None = None,
    include_default_home: bool | None = None,
) -> list[dict[str, Any]]:
    """Discover runs read-only across workspace roots and recent runs without user imports."""
    if workspaces_or_root is None:
        include_default = True if include_default_home is None else bool(include_default_home)
        roots = list_run_roots(home=home, include_default=include_default)
    else:
        include_default = False if include_default_home is None else bool(include_default_home)
        roots = _expand_explicit_roots(workspaces_or_root, home=home, include_default=include_default)

    discovered: list[dict[str, Any]] = []
    seen_run_dirs: set[Path] = set()
    jobs_cache: dict[Path, tuple[dict[str, dict[str, Any]], dict[Path, dict[str, Any]]]] = {}

    for root_meta in roots:
        runs_dir_str = root_meta.get("runs_dir")
        if not isinstance(runs_dir_str, str) or not runs_dir_str:
            continue
        runs_dir = Path(runs_dir_str)
        if not runs_dir.is_dir():
            continue
        by_name, by_root = _load_workspace_jobs(runs_dir)
        jobs_cache[runs_dir] = (by_name, by_root)
        skip_names = root_meta.get("_skip_names") or frozenset()
        try:
            children = sorted(runs_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if child.name in skip_names or child.name.startswith("."):
                continue
            try:
                if child.is_symlink() or not child.is_dir():
                    continue
                run_root = child.resolve()
                job_entry = by_name.get(child.name) or by_root.get(run_root)
                run_dir = _candidate_run_dir(run_root, job_entry=job_entry)
                if run_dir is None or not is_local_run_dir(run_dir):
                    continue
            except (OSError, RuntimeError):
                continue
            if run_dir in seen_run_dirs:
                continue
            seen_run_dirs.add(run_dir)
            discovered.append(_inspect_run(run_root, run_dir, root_meta, jobs_meta=job_entry))

    if include_default:
        discovered.extend(_discover_recent_runs(home=home, seen_run_dirs=seen_run_dirs, jobs_cache=jobs_cache))

    discovered.sort(
        key=lambda item: (
            _parse_sort_timestamp(item.get("updated_at") or item.get("started_at")),
            str(item.get("run_name") or ""),
        ),
        reverse=True,
    )
    return discovered


__all__ = ["discover_runs", "is_local_run_dir"]
