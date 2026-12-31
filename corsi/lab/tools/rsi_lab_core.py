# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only adapters and run control for the CO-RSI evaluation platform.

Run inspection reads committed records. Experiment scope and schema queries use
the selected platform's Python so they share the compiler's behavior.
"""

from __future__ import annotations

import ast
import base64
import difflib
import errno
import hashlib
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from functools import cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

STAGES: tuple[str, ...] = ("select", "rollout", "diagnose", "optimize", "filter", "gate")
FULL_POOL_BENCHMARKS = ("aime", "searchqa")
SHORTCUTS_PATH = Path(__file__).resolve().parents[1] / "config/shortcuts.yaml"
# Only these Lab cards require an override even when the budget file cannot be read.
REQUIRED_SHORTCUTS = frozenset({"searchqa"})
STAGE_LABELS: dict[str, str] = {
    "select": "选择 Select",
    "rollout": "采样 Rollout",
    "diagnose": "诊断 Diagnose",
    "optimize": "优化 Optimize",
    "filter": "初筛 Filter",
    "gate": "准入 Gate",
}
PIPELINE_STEPS: tuple[str, ...] = ("prepare", "init", "run")
DEFAULT_IMAGE = ""

HARNESS_IMAGES: dict[str, str] = {}
# GEPA operators read per-task validation scores, which only exist in population mode.
GEPA_OPERATORS = (
    "gepa_pareto_selector",
    "gepa_minibatch_sampler",
    "gepa_reflection",
    "gepa_instruction",
    "gepa_minibatch_guard",
)
LAB_STATE_DIR = ".rsi_lab"
WORKSPACE_CONFIGS = Path("local_runs") / LAB_STATE_DIR / "configs"
DOCKER_INPUT_DIRS = ("corsi", "examples", WORKSPACE_CONFIGS.as_posix())
GAME_TEMPLATES = Path(__file__).resolve().parents[1] / "game_templates"
OFFICIAL_CASES = Path("corsi/application/catalog/catalog.yaml")
OFFICIAL_CASES_LEGACY = Path("corsi/application/catalog/official_cases.json")
SAFE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")

_PROCESSES: dict[tuple[Path, str], Any] = {}
_JOBS_LOCK = threading.Lock()
_CONTROL_LOCK = threading.RLock()
_SYNC_LOCK = threading.RLock()

_RECORDS_SPEC = importlib.util.spec_from_file_location(
    "rsi_lab_records", Path(__file__).with_name("rsi_lab_records.py")
)
records = importlib.util.module_from_spec(_RECORDS_SPEC)
_RECORDS_SPEC.loader.exec_module(records)
records = records.projection

_MODELS_SPEC = importlib.util.spec_from_file_location("rsi_lab_models", Path(__file__).with_name("rsi_lab_models.py"))
models = importlib.util.module_from_spec(_MODELS_SPEC)
_MODELS_SPEC.loader.exec_module(models)


class LabError(RuntimeError):
    """A request problem that should be reported back as a failed result."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@contextmanager
def control_dispatch():
    """Keep a reviewed job generation stable until its stop or resume is dispatched."""
    with _CONTROL_LOCK:
        yield


@contextmanager
def control_job_update():
    """Serialize control and job-state changes in the shared lock order."""
    with _CONTROL_LOCK, _JOBS_LOCK:
        yield


def failure(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """Build the standard failed-result payload."""
    payload: dict[str, Any] = {"success": False, "code": code, "error": message}
    payload.update(extra)
    return payload


def claim_workspace(root: Path) -> None:
    """Share process ownership between HTTP, Gateway and native chat tools."""
    path = Path(__file__).with_name("rsi_lab_ownership.py")
    name = "rsi_lab_ownership_" + hashlib.sha256(str(path.resolve()).encode() + path.read_bytes()).hexdigest()[:16]
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, path)
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)
        module = sys.modules.setdefault(name, loaded)
    module.acquire(root)


def iso_to_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def resolve_platform_root(raw: Any) -> Path:
    """Validate a user-provided CO-RSI workspace or repository directory."""
    text = str(raw or "").strip().strip('"')
    if not text:
        raise LabError("PLATFORM_ROOT_REQUIRED", "需要传入 platform_root（CO-RSI 项目根目录的绝对路径）")
    root = Path(text).expanduser()
    if not root.is_absolute():
        raise LabError("PLATFORM_ROOT_NOT_ABSOLUTE", f"platform_root 必须是绝对路径：{text}")
    if not root.is_dir():
        raise LabError("PLATFORM_ROOT_MISSING", f"目录不存在：{root}")
    has_checkout = (root / "examples").exists() and (root / "corsi").exists()
    pkg_catalog = _package_catalog_dir()
    has_packaged_catalog = pkg_catalog is not None and (pkg_catalog / "catalog.yaml").is_file()
    if not (has_checkout or has_packaged_catalog):
        missing = [name for name in ("examples", "corsi") if not (root / name).exists()]
        raise LabError(
            "PLATFORM_ROOT_INVALID",
            f"不是 CO-RSI 平台目录，缺少：{', '.join(missing)}",
        )
    return root.resolve()


def _example_source(root: Path) -> Path:
    """Only the built-in standalone project may read cases from the running source checkout."""
    if root.parts[-2:] != ("workspaces", "official") or models.owner.get() != "standalone":
        return root
    if root != models.storage.official_workspace():
        return root
    checkout = Path(__file__).resolve().parents[3]
    if (checkout / OFFICIAL_CASES).is_file() and (checkout / "pyproject.toml").is_file():
        return checkout
    return root


example_source = _example_source


def platform_skills(root: Path) -> Path:
    """Find the project skills in a current or nested source checkout."""
    skills = root / ".agents" / "skills"
    if not skills.is_dir() and root.parts[-2:] == ("CO-RSI", "v1_mvp"):
        return root.parent.parent / ".agents" / "skills"
    return skills if skills.is_dir() else _example_source(root) / ".agents/skills"


def platform_health(root: Path) -> dict[str, Any]:
    """Report which execution prerequisites exist on this host."""
    docker = _docker_bin()
    images: list[str] = []
    docker_error = None
    if docker:
        try:
            done = subprocess.run(
                [docker, "images", "--format", "{{.Repository}}:{{.Tag}}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25,
                check=False,
            )
            if done.returncode == 0:
                images = [line.strip() for line in done.stdout.splitlines() if line.strip()]
            else:
                docker_error = (done.stderr or "").strip()[:400] or f"exit={done.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            docker_error = str(exc)[:400]
    env_file = resolve_env_file(root)
    image = read_settings(root).get("image") or DEFAULT_IMAGE
    corsi_images = [name for name in images if name.lower().startswith("corsi")]
    warnings: list[str] = []
    if not docker:
        warnings.append("未找到 docker，依赖容器的实验无法启动。")
    elif docker_error:
        warnings.append(f"docker 查询失败：{docker_error}")
    if image and docker and not docker_error:
        if image not in images:
            warnings.append(f"本机未找到配置的镜像 {image}，请在实验设置中选择可用镜像")
    if env_file is None:
        warnings.append("未找到模型凭证，请在「环境配置 → 模型管理」保存默认连接")
    return {
        "docker_available": bool(docker),
        "docker_path": docker,
        "docker_error": docker_error,
        "images": corsi_images[:20],
        "image_count": len(corsi_images),
        "env_file": str(env_file) if env_file else None,
        "warnings": warnings,
        "experiments": len(list(_selectable_configs(root))),
        "local_runs": sum(1 for _ in _run_folders(root)),
    }


def _yaml_module() -> Any:
    try:
        import yaml

        return yaml
    except ImportError:
        return None


_RUN_MARKERS = ("run-format.json", "run.lock", "run-owner.json", "archive.jsonl")
_ZERO_CORSI_COMPLETED_REASONS = frozenset(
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
_ZERO_CORSI_STOP_REASONS = frozenset(
    {"cancelled", "canceled", "stopped", "user_stopped", "interrupted", "sigterm", "signal"}
)


def _orchestrator_display_name(flow: Any, *, default: str | None = "default") -> str | None:
    try:
        from corsi.contracts.recipe import orchestrator_display_name

        return orchestrator_display_name(flow, default=default)
    except ImportError:
        if flow is None:
            return "default"
        if isinstance(flow, str):
            if ":" in flow:
                module, name = flow.split(":", 1)
                return f"{module}:{name or 'Orchestrator'}"
            return flow
        if isinstance(flow, dict):
            if flow.get("use") is None and flow.get("module") is None:
                return default
            if flow.get("module") is not None:
                return f"{flow['module']}:{flow.get('name') or 'Orchestrator'}"
            return str(flow.get("use") if flow.get("use") is not None else "default")
        return default


def _orchestrator_key(flow: Any) -> str:
    try:
        from corsi.contracts.recipe import orchestrator_key

        return orchestrator_key(flow)
    except ImportError:
        return _orchestrator_display_name(flow, default="default") or "default"


def _read_run_owner(run_dir: Path | None) -> dict[str, Any] | None:
    if run_dir is None:
        return None
    owner_file = run_dir / "run-owner.json"
    if not owner_file.is_file() or owner_file.is_symlink():
        return None
    data = _read_json(owner_file)
    return data if isinstance(data, dict) else None


def _is_container_owner(run_dir: Path | None) -> bool:
    owner = _read_run_owner(run_dir)
    return owner is not None and owner.get("execution_mode") == "container"


def _is_local_run_dir(directory: Path, *, require_marker: bool = False) -> bool:
    try:
        from corsi.application.run_discovery import is_local_run_dir

        return is_local_run_dir(directory, require_marker=require_marker)
    except ImportError:
        try:
            if directory.is_symlink() or directory.resolve() != directory.parent.resolve() / directory.name:
                return False
            if any((directory / name).is_symlink() for name in _RUN_MARKERS):
                return False
            return not require_marker or any((directory / name).is_file() for name in _RUN_MARKERS)
        except (OSError, RuntimeError):
            return False


def _probe_host_pid_alive(pid: int) -> bool | None:
    try:
        from corsi.application.run_discovery import probe_host_pid_alive

        return probe_host_pid_alive(pid)
    except ImportError:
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


def _get_proc_start_token(pid: int) -> str | None:
    try:
        from corsi.substrate.process.process_scope import get_proc_start_token

        return get_proc_start_token(pid)
    except ImportError:
        if os.name == "nt":
            return None
        try:
            proc_stat = Path(f"/proc/{pid}/stat")
            if proc_stat.is_file():
                text = proc_stat.read_text(encoding="utf-8", errors="replace")
                end = text.rfind(")")
                if end != -1:
                    fields = text[end + 2:].split()
                    if len(fields) > 19:
                        return f"procfs:{fields[19]}"
        except OSError:
            pass
        return f"pid:{pid}"


def _process_identity_state(pid: int, token: str) -> str:
    try:
        from corsi.substrate.process.process_scope import process_identity_state

        return process_identity_state(pid, token)
    except ImportError:
        if token.startswith("pid:"):
            alive = _probe_host_pid_alive(pid)
            return "unknown" if alive is None else ("match" if alive else "mismatch")
        current = _get_proc_start_token(pid)
        if current is None:
            return "unknown"
        return "match" if current == token else "mismatch"


def _get_process_group_id(pid: int) -> int | None:
    try:
        from corsi.substrate.process.process_scope import get_process_group_id

        return get_process_group_id(pid)
    except ImportError:
        try:
            return os.getpgid(pid) if hasattr(os, "getpgid") else pid
        except OSError:
            return None


def _signal_process_group_verified(pid: int, pgid: int, token: str, sig: int) -> None:
    try:
        from corsi.substrate.process.process_scope import signal_process_group_verified

        signal_process_group_verified(pid, pgid, token, sig)
    except ImportError:
        if _process_identity_state(pid, token) != "match":
            return
        try:
            if os.name == "nt":
                os.kill(pid, sig)
            else:
                os.killpg(pgid, sig)
        except ProcessLookupError:
            pass


def _probe_lock_held(lock_path: Path) -> bool | None:
    if not lock_path.is_file():
        return False
    if os.name == "nt":
        return None
    try:
        import fcntl
    except ImportError:
        return None
    try:
        with lock_path.open("r+b") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN), errno.EACCES):
                    return True
                return None
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return None


def _resolve_run_liveness(run_dir: Path) -> Any:
    try:
        from corsi.kernel.state.run import resolve_run_liveness

        return resolve_run_liveness(run_dir)
    except ImportError:
        raw_owner = _read_run_owner(run_dir)
        owner = None
        if raw_owner is not None:
            owner_data = dict(raw_owner)
            owner = SimpleNamespace(
                execution_mode=owner_data.get("execution_mode"),
                entry_source=owner_data.get("entry_source"),
                pid=owner_data.get("pid"),
                pgid=owner_data.get("pgid"),
                proc_start_token=owner_data.get("proc_start_token"),
                to_dict=lambda data=owner_data: dict(data),
            )
        lock_held = _probe_lock_held(run_dir / "run.lock")
        is_container = owner is not None and owner.execution_mode == "container"
        if lock_held is None:
            return SimpleNamespace(
                status="unobserved",
                lock_held=False,
                can_stop=False,
                can_resume=False,
                reason="lock_probe_failed",
                owner=owner,
            )
        if lock_held:
            return SimpleNamespace(
                status="running",
                lock_held=True,
                can_stop=not is_container and owner is not None and bool(owner.pid),
                can_resume=False,
                reason=None,
                owner=owner,
            )
        finished_file = run_dir / "runtime" / f"{hashlib.sha256(b'run:finished').hexdigest()}.json"
        finished = _read_json(finished_file) if finished_file.is_file() else None
        if isinstance(finished, dict):
            raw_reason = str(finished.get("reason") or finished.get("status") or "").strip().lower()
            if raw_reason in _ZERO_CORSI_STOP_REASONS:
                return SimpleNamespace(
                    status="stopped",
                    lock_held=False,
                    can_stop=False,
                    can_resume=not is_container,
                    reason=raw_reason,
                    owner=owner,
                )
            if raw_reason in _ZERO_CORSI_COMPLETED_REASONS:
                return SimpleNamespace(
                    status="completed",
                    lock_held=False,
                    can_stop=False,
                    can_resume=False,
                    reason=raw_reason,
                    owner=owner,
                )
            if raw_reason:
                return SimpleNamespace(
                    status="failed",
                    lock_held=False,
                    can_stop=False,
                    can_resume=not is_container,
                    reason=raw_reason,
                    owner=owner,
                )
        if is_container:
            return SimpleNamespace(
                status="unobserved",
                lock_held=False,
                can_stop=False,
                can_resume=False,
                reason="container_liveness_unverified",
                owner=owner,
            )
        status = "failed" if owner is not None else "unobserved"
        reason = "process_exited_without_terminal_event" if owner is not None else None
        return SimpleNamespace(
            status=status, lock_held=False, can_stop=False, can_resume=owner is not None, reason=reason, owner=owner
        )


def _resolve_host_liveness_status(liveness: Any, job: dict[str, Any]) -> str:
    try:
        from corsi.application.run_discovery import resolve_host_liveness_status

        return resolve_host_liveness_status(liveness, job)
    except ImportError:
        status = job.get("status")
        if liveness.status == "unobserved" and status in ("stopped", "failed"):
            return status
        if liveness.status == "failed" and status in ("stopping", "stopped"):
            if job.get("stop_requested_at") or liveness.reason == "process_exited_without_terminal_event":
                return status
        return liveness.status


def _host_execution_state(host_run_dir: Path | None, job: dict[str, Any]) -> dict[str, Any] | None:
    try:
        from corsi.application.run_discovery import host_execution_state

        return host_execution_state(host_run_dir, job)
    except ImportError:
        status = job.get("status")
        if host_run_dir and any((host_run_dir / marker).is_file() for marker in ("run.lock", "run-owner.json")):
            liveness = _resolve_run_liveness(host_run_dir)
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
                resolved_status = _resolve_host_liveness_status(liveness, job)
                return dict(
                    status=resolved_status,
                    source="lease",
                    lock_held=False,
                    can_resume=liveness.can_resume,
                    error=None if resolved_status == "stopped" else liveness.reason,
                )
        if job.get("host") and status in ("running", "stopping"):
            host_pid = _host_pid_int(job.get("host_pid"))
            host_token = job.get("host_proc_start_token")
            has_token = isinstance(host_token, str) and bool(host_token)
            if host_pid is None and not job.get("current_step"):
                return dict(status="unknown", source="process", error="缺少宿主进程及运行阶段记录")
            if host_pid is not None and has_token:
                id_state = _process_identity_state(host_pid, host_token)
                if id_state == "match":
                    return dict(status="running", source="process")
                if id_state == "unknown":
                    return dict(status="unknown", source="process", error="无法确认宿主进程状态")
            elif host_pid is not None:
                alive = _probe_host_pid_alive(host_pid)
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


def _stop_run_verified(run_dir: Path) -> Any:
    try:
        from corsi.kernel.state.run import stop_run_verified

        return stop_run_verified(run_dir)
    except ImportError:
        liveness = _resolve_run_liveness(run_dir)
        if liveness.owner is not None and liveness.owner.execution_mode == "container":
            return SimpleNamespace(
                status=liveness.status,
                lock_held=liveness.lock_held,
                can_stop=False,
                can_resume=False,
                reason="container_owned",
                owner=liveness.owner,
            )
        if not liveness.lock_held or liveness.owner is None or not liveness.owner.pid:
            return liveness
        pid = _host_pid_int(liveness.owner.pid)
        token = liveness.owner.proc_start_token
        if pid is None or not isinstance(token, str) or not token:
            return liveness
        if _process_identity_state(pid, token) != "match":
            return _resolve_run_liveness(run_dir)
        pgid = _host_pid_int(liveness.owner.pgid) or _get_process_group_id(pid) or pid
        try:
            _signal_process_group_verified(pid, pgid, token, signal.SIGTERM)
        except PermissionError:
            return SimpleNamespace(
                status="running",
                lock_held=True,
                can_stop=False,
                can_resume=False,
                reason="permission_denied",
                owner=liveness.owner,
            )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and _resolve_run_liveness(run_dir).lock_held:
            time.sleep(0.05)
        if _resolve_run_liveness(run_dir).lock_held:
            try:
                _signal_process_group_verified(pid, pgid, token, signal.SIGKILL)
            except PermissionError:
                return SimpleNamespace(
                    status="running",
                    lock_held=True,
                    can_stop=False,
                    can_resume=False,
                    reason="permission_denied",
                    owner=liveness.owner,
                )
            kill_deadline = time.monotonic() + 2.0
            while time.monotonic() < kill_deadline and _resolve_run_liveness(run_dir).lock_held:
                time.sleep(0.05)
        return _resolve_run_liveness(run_dir)


def _gepa_budget(config: dict[str, Any], train_size: int, dev_size: int, repetitions: int = 1):
    try:
        from corsi.algorithm.gepa.config import budget

        return budget(config, train_size, dev_size, repetitions)
    except ImportError:
        if not train_size or not dev_size:
            raise ValueError("Population search requires nonempty Train and validation tasks") from None
        size = min(config["reflection_minibatch_size"], train_size)
        cost = (2 * size + dev_size) * repetitions
        baseline = dev_size * repetitions
        epoch_batches = (train_size + size - 1) // size
        iterations = None if config.get("num_epochs") is None else config["num_epochs"] * epoch_batches
        limit = config.get("max_metric_calls")
        if limit is None:
            limit = max(100, baseline + (iterations if iterations is not None else 10) * cost)
        return limit, cost, iterations


def _fallback_normalize_platform(raw_platform: str | None = None) -> str:
    value = (sys.platform if raw_platform is None else raw_platform).lower()
    if value.startswith("linux"):
        return "linux"
    if value.startswith("darwin"):
        return "darwin"
    if value.startswith("win"):
        return "win32"
    return value


def _fallback_normalize_arch(raw_machine: str | None = None) -> str:
    import platform

    value = (platform.machine() if raw_machine is None else raw_machine).lower()
    if value in ("arm64", "aarch64"):
        return "arm64"
    if value in ("amd64", "x86_64"):
        return "amd64"
    return value


def _fallback_resolve_node() -> str | None:
    try:
        from corsi.substrate.process.node_runtime import resolve_node_executable

        return resolve_node_executable()
    except ImportError:
        override = os.environ.get("CORSI_NODE")
        if override:
            path = Path(override)
            if not path.is_absolute() or path.name != "node" or os.pathsep in override:
                return None
            return shutil.which(override)
        return shutil.which("node")


def _fallback_parse_version(raw: str) -> tuple[int, ...] | None:
    text = str(raw).strip()
    if not text:
        return None
    parts: list[int] = []
    for token in text.split("."):
        if not token or not token.isascii() or not token.isdigit():
            return None
        parts.append(int(token))
    return tuple(parts)


def _fallback_read_node_version(executable: str) -> tuple[int, ...] | None:
    try:
        from corsi.substrate.process.node_runtime import read_node_version

        return read_node_version(executable)
    except ImportError:
        try:
            proc = subprocess.run([executable, "--version"], capture_output=True, text=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        lines = (proc.stdout or proc.stderr or "").strip().splitlines()
        if not lines:
            return None
        match = re.match(r"^v?(\d+(?:\.\d+)*)(?:[-+].*)?$", lines[0].strip())
        return _fallback_parse_version(match.group(1)) if match else None


def _fallback_version_ok(current: tuple[int, ...] | None, min_version: str) -> bool:
    if not current:
        return False
    target = _fallback_parse_version(min_version)
    if target is None:
        return False
    width = max(len(current), len(target))
    return current + (0,) * (width - len(current)) >= target + (0,) * (width - len(target))


def _fallback_file_candidates(rel_path: str, base: Path, example_path: str | None) -> list[Path]:
    candidate = Path(rel_path)
    if candidate.is_absolute():
        return [candidate]
    targets = [base / candidate]
    if example_path:
        prefix = str(example_path).rstrip("/") + "/"
        normalized_rel = rel_path.replace("\\", "/")
        if normalized_rel.startswith(prefix):
            stripped = normalized_rel.removeprefix(prefix)
            if stripped:
                targets.append(base / stripped)
    return targets


def _fallback_check_jiuwenswarm(probe_env: dict[str, str]) -> tuple[bool, str, dict[str, Any]]:
    pinned = probe_env.get("CORSI_JIUWENSWARM_BIN_DIR")
    if pinned:
        directory = Path(pinned)
        if not directory.is_absolute() or directory.name != "bin":
            return False, "CORSI_JIUWENSWARM_BIN_DIR 必须是绝对 bin 目录", {"harness": "jiuwenswarm"}
        missing = [
            name
            for name in ("jiuwenswarm-app", "jiuwenswarm-acp")
            if not (directory / name).is_file() or not os.access(directory / name, os.X_OK)
        ]
        if missing:
            return False, f"CORSI_JIUWENSWARM_BIN_DIR 缺少可执行文件：{', '.join(missing)}", {"harness": "jiuwenswarm"}
        return True, "", {"harness": "jiuwenswarm", "bin_dir": str(directory)}
    managed_root = probe_env.get("CORSI_JIUWENSWARM_ENV") or probe_env.get("CORSI_JIUWEN_BACKEND")
    if managed_root:
        env_root = Path(managed_root)
        bin_dir = env_root / "venv" / "bin" if (env_root / "venv" / "bin").is_dir() else env_root / "bin"
        missing = [
            name
            for name in ("jiuwenswarm-app", "jiuwenswarm-acp")
            if not (bin_dir / name).is_file() or not os.access(bin_dir / name, os.X_OK)
        ]
        if missing:
            return False, f"托管 JiuwenSwarm 环境缺少可执行文件：{', '.join(missing)}", {"harness": "jiuwenswarm"}
        return True, "", {"harness": "jiuwenswarm", "bin_dir": str(bin_dir)}
    search_path = probe_env.get("PATH")
    missing_path = [
        name
        for name in ("jiuwenswarm-app", "jiuwenswarm-acp")
        if not (shutil.which(name) if search_path is None else shutil.which(name, path=search_path))
    ]
    if missing_path:
        return False, f"JiuwenSwarm 运行时未就绪（缺少 {', '.join(missing_path)}）", {"harness": "jiuwenswarm"}
    return True, "", {"harness": "jiuwenswarm"}


def _fallback_inspect_docker_image(image: str) -> bool:
    if not image or image.startswith("-"):
        return False
    return docker_text(["image", "inspect", "--format", "{{.Id}}", image], timeout=5) is not None


def _fallback_preflight_entry(example_id, entry, *, execution_mode=None, root=None, env=None, binary_cache=None):
    import platform

    raw_entry = dict(entry or {})
    default_mode = raw_entry.get("default_execution_mode")
    raw_modes = raw_entry.get("execution_modes")
    available_modes: list[str] = []
    effective = dict(raw_entry)
    if isinstance(raw_modes, dict) and raw_modes:
        available_modes = list(raw_modes.keys())
        mode = execution_mode or default_mode or available_modes[0]
        override = raw_modes.get(mode)
        if isinstance(override, dict):
            effective.update(override)
    else:
        mode = execution_mode or default_mode
        if isinstance(default_mode, str) and default_mode:
            available_modes = [default_mode]

    base = Path(root).resolve() if root is not None else Path.cwd().resolve()
    example_path = effective.get("path") or raw_entry.get("path")
    tier = effective.get("readiness_tier")
    runnable_mode = str(effective.get("runnable_mode") or "recipe")
    notices = [str(item) for item in (effective.get("notices") or []) if str(item).strip()]
    supported_platforms = list(effective.get("supported_platforms") or [])
    probes = list(effective.get("preflight_probes") or [])
    checks: list[dict[str, Any]] = []
    probe_env = dict(os.environ if env is None else env)

    platform_name = _fallback_normalize_platform()
    if supported_platforms and platform_name not in supported_platforms:
        checks.append(
            {
                "id": "platform",
                "status": "fail",
                "required": True,
                "reason": f"当前平台 {platform_name} 不在支持列表 {supported_platforms} 中",
                "evidence": {"platform": platform_name, "supported_platforms": supported_platforms},
            }
        )
    else:
        checks.append(
            {
                "id": "platform",
                "status": "pass",
                "required": True,
                "reason": "",
                "evidence": {"platform": platform_name, "supported_platforms": supported_platforms},
            }
        )

    if runnable_mode == "reference_only":
        checks.append(
            {
                "id": "example.runnable_mode",
                "status": "fail",
                "required": True,
                "reason": "这是代码/脚本参考示例，无一键运行配方，请按 README.md 手动使用",
                "evidence": {"runnable_mode": "reference_only"},
            }
        )

    explicit_images: set[str] = set()
    for probe in probes:
        if not isinstance(probe, dict):
            continue
        kind = probe.get("kind")
        optional = bool(probe.get("optional", False))
        required = bool(probe.get("required", not optional))
        missing_status = "fail" if required else "warn"
        status = "pass"
        reason = ""
        evidence: dict[str, Any] = {}
        probe_id = f"probe.{kind}"
        if kind == "python_version":
            min_ver = str(probe.get("min_version") or "3.11")
            cur = _fallback_parse_version(platform.python_version())
            if not _fallback_version_ok(cur, min_ver):
                status = missing_status
                reason = f"需要 Python >= {min_ver}（当前 {platform.python_version()}）"
            probe_id = f"probe.python_version.{min_ver}"
        elif kind == "binary":
            name = str(probe.get("name") or "").strip()
            min_version = str(probe.get("min_version") or "").strip()
            probe_id = f"probe.binary.{name}"
            cache_key = (tier, name, optional, min_version)
            if binary_cache is not None and cache_key in binary_cache:
                checks.append(binary_cache[cache_key])
                continue
            if name == "node":
                found_path = _fallback_resolve_node()
                if not found_path:
                    status = missing_status
                    reason = (
                        "未找到 Node.js。请安装 pip install 'corsi[games]'、系统 node (>=22.13)，或设置 CORSI_NODE。"
                    )
                elif min_version:
                    cur_node = _fallback_read_node_version(found_path)
                    cur_str = ".".join(str(p) for p in cur_node) if cur_node else None
                    evidence = {"binary": name, "path": found_path, "current": cur_str, "min_version": min_version}
                    if not _fallback_version_ok(cur_node, min_version):
                        status = missing_status
                        reason = (
                            f"Node.js 版本过低（当前 {cur_str}，需要 >= {min_version}）"
                            if cur_str
                            else f"无法确认 Node.js 版本（需要 >= {min_version}）"
                        )
            else:
                found_path = shutil.which(name) if name else None
                found = found_path is not None
                if name == "docker" and found and tier == "container_image":
                    found = docker_text(["info", "--format", "{{.ServerVersion}}"], timeout=5) is not None
                if not found:
                    status = missing_status
                    reason = f"未找到命令 {name}"
                else:
                    evidence = {"binary": name, "path": found_path}
            entry_check = {
                "id": probe_id,
                "status": status,
                "required": required,
                "reason": reason,
                "evidence": evidence,
            }
            if binary_cache is not None:
                binary_cache[cache_key] = entry_check
            checks.append(entry_check)
            continue
        elif kind == "docker_image":
            arch_images = probe.get("arch_images")
            if isinstance(arch_images, dict) and arch_images:
                host_arch = _fallback_normalize_arch()
                image = str(arch_images.get(host_arch) or "").strip()
                if not image:
                    status = missing_status
                    probe_id = f"probe.docker_image.{host_arch}"
                    reason = f"未配置当前架构 {host_arch} 对应的 Docker 镜像"
                    evidence = {"arch": host_arch, "arch_images": dict(arch_images)}
                    checks.append(
                        {"id": probe_id, "status": status, "required": required, "reason": reason, "evidence": evidence}
                    )
                    continue
            else:
                image = str(probe.get("image") or "").strip()
            probe_id = f"probe.docker_image.{image}"
            evidence = {"image": image}
            if image:
                explicit_images.add(image)
            if not _fallback_inspect_docker_image(image):
                status = missing_status
                reason = f"缺少本地 Docker 镜像：{image}"
        elif kind == "harness_ready":
            harness = str(probe.get("harness") or "").strip()
            probe_id = f"probe.harness_ready.{harness}"
            if harness == "jiuwenswarm":
                ok, reason, evidence = _fallback_check_jiuwenswarm(probe_env)
                if not ok:
                    status = missing_status
            else:
                status = missing_status
                reason = f"不支持的 Harness 探针：{harness}"
                evidence = {"harness": harness}
        elif kind == "env_path_exists":
            var = str(probe.get("var") or "").strip()
            path_kind = str(probe.get("path_kind") or "any").strip()
            raw_value = str(probe_env.get(var) or "").strip() if var else ""
            probe_id = f"probe.env_path_exists.{var}"
            evidence = {"var": var, "path_kind": path_kind}
            if not raw_value:
                status = missing_status
                reason = f"缺少环境变量 {var}"
            else:
                evidence["path"] = raw_value
                expanded = Path(raw_value).expanduser()
                target = expanded if expanded.is_absolute() else (base / expanded)
                if path_kind == "file":
                    ok = target.is_file()
                elif path_kind == "dir":
                    ok = target.is_dir()
                else:
                    ok = target.exists()
                if not ok:
                    status = missing_status
                    reason = f"环境变量 {var} 指向的路径不存在或类型不符：{raw_value}"
        elif kind == "file_exists":
            rel_path = str(probe.get("path") or "").strip()
            probe_id = f"probe.file_exists.{rel_path}"
            evidence = {"path": rel_path}
            targets = _fallback_file_candidates(rel_path, base, example_path) if rel_path else []
            if not any(target.exists() for target in targets):
                status = missing_status
                reason = f"缺少必需文件或目录：{rel_path}"
        elif kind == "env":
            var = str(probe.get("var") or "")
            probe_id = f"probe.env.{var}"
            evidence["var"] = var
            if not probe_env.get(var):
                status = missing_status
                reason = f"缺少环境变量 {var}"
        elif kind == "python_module":
            module = str(probe.get("module") or "")
            probe_id = f"probe.python_module.{module}"
            evidence["module"] = module
            try:
                spec = importlib.util.find_spec(module)
            except (ImportError, ValueError):
                spec = None
            if spec is None:
                status = missing_status
                reason = f"缺少 Python 模块 {module}"
        checks.append({"id": probe_id, "status": status, "required": required, "reason": reason, "evidence": evidence})

    runtime_image = effective.get("runtime_image")
    if isinstance(runtime_image, str):
        runtime_image = runtime_image.strip()
        if runtime_image and runtime_image not in explicit_images:
            present = _fallback_inspect_docker_image(runtime_image)
            checks.append(
                {
                    "id": f"probe.docker_image.{runtime_image}",
                    "status": "pass" if present else "fail",
                    "required": True,
                    "reason": "" if present else f"缺少本地 Docker 镜像：{runtime_image}",
                    "evidence": {"image": runtime_image},
                }
            )

    has_failure = any(item["status"] == "fail" and item["required"] for item in checks)
    return {
        "schema_version": 1,
        "operation": "preflight_example",
        "example_id": example_id,
        "example": example_id,
        "execution_mode": mode,
        "default_execution_mode": default_mode,
        "available_execution_modes": available_modes,
        "readiness_tier": tier,
        "runnable_mode": runnable_mode,
        "runnable": not has_failure,
        "checks": checks,
        "notices": notices,
        "missing_setup_hint": None if not has_failure else effective.get("setup_command"),
    }


yaml_module = _yaml_module


def _parse_scalar(text: str) -> Any:
    value = text.strip()
    if not value:
        return None
    if value[0] in "{[(":
        return _parse_inline(value)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    lowered = value.lower()
    if lowered in ("true", "yes"):
        return True
    if lowered in ("false", "no"):
        return False
    if lowered in ("null", "~", "none"):
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def _split_top(text: str) -> list[str]:
    parts: list[str] = []
    buffer: list[str] = []
    depth = 0
    quote = ""
    for char in text:
        if quote:
            buffer.append(char)
            if char == quote:
                quote = ""
            continue
        if char in "\"'":
            quote = char
            buffer.append(char)
            continue
        if char in "{[(":
            depth += 1
        elif char in "}])":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(buffer))
            buffer = []
            continue
        buffer.append(char)
    if buffer:
        parts.append("".join(buffer))
    return [part.strip() for part in parts if part.strip()]


def _parse_inline(text: str) -> Any:
    body = text.strip()
    if body.startswith("{"):
        inner = body[1:-1] if body.endswith("}") else body[1:]
        result: dict[str, Any] = {}
        for item in _split_top(inner):
            if ":" not in item:
                continue
            key, _, rest = item.partition(":")
            result[str(_parse_scalar(key))] = _parse_scalar(rest)
        return result
    if body.startswith("["):
        inner = body[1:-1] if body.endswith("]") else body[1:]
        return [_parse_scalar(item) for item in _split_top(inner)]
    return _parse_scalar(text)


def _parse_block(lines: list[str], start: int, indent: int) -> tuple[dict[str, Any], int]:
    node: dict[str, Any] = {}
    index = start
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        current = len(raw) - len(raw.lstrip(" "))
        if current < indent:
            break
        if current > indent or ":" not in stripped:
            index += 1
            continue
        key, _, rest = stripped.partition(":")
        key = key.strip().strip("\"'")
        rest = rest.strip()
        if rest in (">", ">-", "|", "|-"):
            block: list[str] = []
            index += 1
            while index < len(lines):
                line = lines[index]
                if not line.strip():
                    block.append("")
                    index += 1
                    continue
                if len(line) - len(line.lstrip(" ")) <= indent:
                    break
                block.append(line.strip())
                index += 1
            node[key] = " ".join(part for part in block if part)
            continue
        if rest == "":
            lookahead = index + 1
            child_indent = None
            while lookahead < len(lines):
                candidate = lines[lookahead]
                if candidate.strip() and not candidate.strip().startswith("#"):
                    depth = len(candidate) - len(candidate.lstrip(" "))
                    child_indent = depth if depth > indent else None
                    break
                lookahead += 1
            if child_indent is None:
                node[key] = {}
                index += 1
                continue
            child, index = _parse_block(lines, index + 1, child_indent)
            node[key] = child
            continue
        node[key] = _parse_scalar(rest)
        index += 1
    return node, index


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse the flat mapping/inline-dict subset used by experiment YAML files."""
    parsed, _ = _parse_block(text.splitlines(), 0, 0)
    return parsed


def load_mapping(path: Path) -> tuple[dict[str, Any], str]:
    """Load one YAML mapping, preferring PyYAML and falling back to a local reader."""
    text = path.read_text(encoding="utf-8")
    module = _yaml_module()
    if module is not None:
        loaded = module.safe_load(text)
        return (loaded if isinstance(loaded, dict) else {}), "yaml"
    return parse_simple_yaml(text), "simple"


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _merge(current, value)
        else:
            merged[key] = value
    return merged


def _merge_operators(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Replace a stage binding as a whole when use/module/name changes, else merge config."""
    merged = dict(base)
    for stage, binding in override.items():
        if not isinstance(binding, dict):
            merged[stage] = binding
            continue
        current = merged.get(stage) if isinstance(merged.get(stage), dict) else {}
        replaced = any(key in binding for key in ("use", "module", "name"))
        if replaced:
            merged[stage] = binding
            continue
        stage_config = dict(current)
        if isinstance(binding.get("config"), dict) and isinstance(stage_config.get("config"), dict):
            stage_config["config"] = _merge(stage_config["config"], binding["config"])
        for key, value in binding.items():
            if key == "config" and isinstance(value, dict) and isinstance(stage_config.get("config"), dict):
                continue
            stage_config[key] = value
        merged[stage] = stage_config
    return merged


def _relative_to(base: Path, path: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        source = _example_source(base)
        if path.is_relative_to(source / "examples"):
            return path.relative_to(source).as_posix()
        pkg = _package_corsi_dir()
        if pkg is not None and path.is_relative_to(pkg):
            return ("corsi" / path.relative_to(pkg)).as_posix()
        return path.as_posix()


def _rebase_experiment_paths(data: dict[str, Any], origin: Path, destination: Path) -> None:
    agent = data.get("agent")
    target = data.get("target")
    agent_target = target if isinstance(target, dict) and target.get("kind") == "agent" else None
    loop = data.get("loop")
    budget = loop.get("budget") if isinstance(loop, dict) else None
    worker = data.get("worker")
    if worker is None and isinstance(agent, dict):
        worker = agent.get("worker")
    for mapping, keys in (
        (data, ("recipe",)),
        (agent, ("environment", "components_file")),
        (agent_target, ("environment", "components_file")),
        (worker, ("environment",)),
        (budget, ("price_file",)),
    ):
        if not isinstance(mapping, dict):
            continue
        for key in keys:
            value = mapping.get(key)
            relative = isinstance(value, str) and value.strip() and not Path(value).is_absolute()
            if relative and not (key == "environment" and value.startswith("/")):
                path = (origin / value).resolve()
                mapping[key] = os.path.relpath(path, destination).replace("\\", "/")


def _experiment_inputs(config):
    """Only fields resolved as filesystem inputs by Experiment and dataset providers."""
    yield config.get("target"), ("environment", "seed")
    yield config.get("worker"), ("environment",)
    yield (config.get("loop") or {}).get("budget"), ("price_file",)
    benchmark = (config.get("evaluation") or {}).get("benchmark") or {}
    options = benchmark.get("config") or {}
    if not benchmark.get("use") or not isinstance(options, dict):
        return
    yield options, ("manifest",)
    if benchmark["use"] == "appworld":
        yield options, ("root", "appworld_python")
    if benchmark["use"] == "alfworld":
        yield options, ("archive", "alfworld_python")
    splits = options.get("splits")
    if isinstance(splits, dict):
        yield splits, tuple(splits)


def _portable_experiment_inputs(root, config, destination):
    """Undo host expansion when serializing a composed template in a new directory."""
    root = root.resolve()
    for mapping, keys in _experiment_inputs(config):
        if not isinstance(mapping, dict):
            continue
        for key in keys:
            value = mapping.get(key)
            if not isinstance(value, str) or not Path(value).is_absolute():
                continue
            path = Path(value)
            if path.is_relative_to(root):
                mapping[key] = Path(os.path.relpath(path, destination)).as_posix()
            elif key == "environment" and os.name == "nt":
                # Windows resolution can prefix a container environment with the owner's drive.
                portable = path.as_posix()
                if re.match(r"^[A-Za-z]:/opt/corsi-backends/", portable) and not path.exists():
                    mapping[key] = portable[2:]


def _check_docker_splits(root, config, directory):
    evaluation = config.get("evaluation")
    benchmark = evaluation.get("benchmark") if isinstance(evaluation, dict) else None
    if not isinstance(benchmark, dict) or not benchmark.get("use"):
        return
    options = benchmark.get("config") or {}
    splits = options.get("splits") if isinstance(options, dict) else None
    if not isinstance(splits, dict) or options.get("source", "local") != "local":
        return
    root = root.resolve()
    for split, value in splits.items():
        if not isinstance(value, str):
            continue
        if PureWindowsPath(value).drive or "\\" in value:
            raise LabError("DATASET_PATH", f"{split} 使用了 Windows 路径，Docker 无法读取，请从模板重新生成配置。")
        if PurePosixPath(value).is_absolute():
            continue  # Explicit paths inside the image are checked by prepare.
        source = (directory / value).resolve()
        if not any(source.is_relative_to(root / area) for area in DOCKER_INPUT_DIRS):
            raise LabError("DATASET_PATH", f"{split} 数据文件不在 Docker 挂载目录内，请将其放入 examples 并更新路径。")
        if not source.is_file():
            raise LabError("DATASET_PATH", f"找不到 {split} 数据文件：{value}，请检查模板和数据集。")


def _shared_templates(source):
    """Expose only catalogued example recipes, never arbitrary files in the checkout."""
    catalog = _official_cases(source)
    for name, entry in (catalog.get("examples") or {}).items():
        if not SAFE_NAME_RE.fullmatch(name) or not isinstance(entry, dict):
            continue
        directory = source / (entry.get("path") or f"examples/{name}")
        if entry.get("recipe"):
            paths = [source / entry["recipe"]]
        elif directory.is_dir():
            yaml_files = sorted(directory.glob("*.yaml"))
            paths = yaml_files if yaml_files else [directory / "recipe.yaml"]
        else:
            paths = [directory / "recipe.yaml"]
        for path in paths:
            if path.is_file() and path.resolve() == path and not path.name.startswith("_"):
                yield path


def _selectable_configs(root: Path, *, catalog=None):
    visited = set()
    source = _example_source(root)
    root_recipe = (root / "recipe.yaml").resolve()
    if root_recipe.is_file():
        visited.add(root_recipe)
        yield root_recipe
    pkg = _package_corsi_dir()
    if catalog is None:
        catalog = _official_cases(root)
    for relative in catalog["configurations"].values():
        path = root / relative
        if not path.is_file() and pkg is not None and str(relative).startswith("corsi/"):
            candidate = pkg / str(relative).removeprefix("corsi/")
            if candidate.is_file():
                path = candidate
        if path.is_file():
            resolved = path.resolve()
            if resolved not in visited:
                visited.add(resolved)
                yield path
    if source != root:
        for path in _shared_templates(source):
            if not (root / path.relative_to(source)).exists():
                yield path
    for directory, pattern in (
        (root / "examples", "*/recipe.yaml"),
        (root / "examples/swebench", "*.yaml"),
        (root / WORKSPACE_CONFIGS, "generated/*.yaml"),
        (root / WORKSPACE_CONFIGS, "imports/*.yaml"),
        (root / WORKSPACE_CONFIGS, "datasets/*/baseline.yaml"),
    ):
        for path in sorted(directory.glob(pattern)):
            resolved = path.resolve()
            if resolved not in visited and not any(part.startswith("_") for part in path.relative_to(root).parts):
                visited.add(resolved)
                yield path


def _package_corsi_dir() -> Path | None:
    try:
        import corsi as _pkg_corsi

        return Path(_pkg_corsi.__file__).resolve().parent
    except ImportError:
        return None


def _corsi_root(root: Path) -> Path:
    local = root / "corsi"
    if local.is_dir():
        return local
    pkg = _package_corsi_dir()
    return pkg if pkg is not None else local


def _package_catalog_dir() -> Path | None:
    try:
        import corsi.application.catalog as _pkg_catalog

        return Path(_pkg_catalog.__file__).resolve().parent
    except ImportError:
        return None


def _within_config_area(root: Path, path: Path) -> bool:
    resolved = path.resolve()
    if resolved == (root / "recipe.yaml").resolve():
        return True
    scopes = ("examples", WORKSPACE_CONFIGS, "corsi/harness")
    if any(resolved.is_relative_to((root / scope).resolve()) for scope in scopes):
        return True
    pkg = _package_corsi_dir()
    return pkg is not None and resolved.is_relative_to((pkg / "harness").resolve())


def _official_cases(root: Path) -> dict:
    catalog_yaml = root / OFFICIAL_CASES
    if catalog_yaml.is_file():
        import yaml

        loaded = yaml.safe_load(catalog_yaml.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {"configurations": {}, "artifacts": {}}
    legacy = root / OFFICIAL_CASES_LEGACY
    if legacy.is_file():
        return json.loads(legacy.read_text(encoding="utf-8"))
    if not (root / "corsi").is_dir():
        try:
            from corsi.application.catalog.catalog import load_catalog

            return load_catalog(root)
        except (ImportError, FileNotFoundError):
            pass
    return {"configurations": {}, "artifacts": {}}


official_cases = _official_cases


def _paper_template(root: Path) -> Path:
    """Use the catalog recipe, retaining the layout of pre-catalog workspaces."""
    entry = _official_cases(root).get("examples", {}).get("paper_refinement", {})
    path = Path(entry.get("recipe") or "examples/paper_refinement/recipe.yaml")
    if path.is_absolute() or not (root / path).resolve().is_relative_to((root / "examples").resolve()):
        raise LabError("PAPER_PATH", "论文模板必须位于案例目录内")
    return path


def _config_path(root: Path, identifier: str) -> Path:
    path = (root / identifier).resolve()
    if not path.is_file() and identifier.startswith("examples/"):
        source = _example_source(root)
        candidate = source / identifier
        if source != root and candidate in _shared_templates(source):
            return candidate
    if not path.is_file() and identifier.startswith("corsi/"):
        pkg = _package_corsi_dir()
        if pkg is not None:
            candidate = (pkg / identifier.removeprefix("corsi/")).resolve()
            if candidate.is_file():
                path = candidate
    path = path.resolve()
    if not _within_config_area(root, path):
        raise LabError("EXPERIMENT_OUTSIDE", f"配置不在平台的配置目录内：{identifier}")
    if not path.is_file():
        raise LabError("EXPERIMENT_MISSING", f"实验配置不存在：{path}")
    return path


def _is_flat_experiment(data):
    if "extends" in data:
        return False
    evaluation = data.get("evaluation")
    if not (isinstance(evaluation, dict) and isinstance(evaluation.get("benchmark"), dict)):
        return False
    target = data.get("target")
    return isinstance(target, dict) and target.get("kind") == "agent"


is_flat_experiment = _is_flat_experiment


def resolve_experiment(
    root: Path, rel_path: str, depth: int = 0, *, rebase_to: Path | None = None, composed=None
) -> dict[str, Any]:
    """Expand a configuration from the workspace or fetched examples."""
    if depth >= 16:
        raise LabError("EXPERIMENT_DEPTH", "实验配置 extends 层级超过 16")
    root = root.resolve()
    path = _config_path(root, rel_path)
    if _has_scope_query(root):
        source = str(path)
        result = (composed or {}).get(source)
        if result is None:
            result = _composed_templates(root, [source])[source]
        if "error" in result:
            raise LabError("EXPERIMENT_SCHEMA", result["error"])
        rel = _relative_to(root, path)
        return dict(path=rel, config=result["config"], chain=[rel], parser="yaml")
    data, parser = load_mapping(path)
    parent = data.pop("extends", None)
    _rebase_experiment_paths(data, path.parent, rebase_to or root)
    config: dict[str, Any] = {}
    chain: list[str] = []
    if parent is not None:
        if not isinstance(parent, str) or not parent.strip():
            raise LabError("YAML_PARENT", "extends 须引用一个 YAML 配置")
        parent_path = (path.parent / parent).resolve()
        if not _within_config_area(root, parent_path):
            raise LabError("EXPERIMENT_OUTSIDE", f"继承的配置不在平台的配置目录内：{parent}")
        parent_id = _relative_to(root, parent_path)
        resolved = resolve_experiment(root, parent_id, depth + 1, rebase_to=rebase_to)
        config = resolved["config"]
        chain = resolved["chain"]
        if resolved["parser"] == "simple":
            parser = "simple"
    identifier = _relative_to(root, path)
    effective = _resolved_config(config, data)
    return {
        "path": identifier,
        "config": effective,
        "chain": [*chain, identifier],
        "parser": parser,
    }


def _resolved_config(parent: dict[str, Any], child: dict[str, Any]) -> dict[str, Any]:
    merged = _merge(parent, child)
    for role_key in ("target", "agent"):
        child_role = child.get(role_key)
        if isinstance(child_role, dict) and isinstance(merged.get(role_key), dict):
            for primary, alternate in (
                ("components", "components_file"),
                ("components_file", "components"),
            ):
                if primary in child_role:
                    merged[role_key][primary] = child_role[primary]
                    if alternate not in child_role:
                        merged[role_key].pop(alternate, None)
    if isinstance(child.get("scope"), dict) and "modules" in child["scope"]:
        merged.setdefault("scope", {})["modules"] = child["scope"]["modules"]
    if isinstance(child.get("evolution"), dict) and "modules" in child["evolution"]:
        merged.setdefault("evolution", {})["modules"] = child["evolution"]["modules"]
    parent_policy = parent.get("evolution") or {}
    child_policy = child.get("evolution") or {}
    both_policies = isinstance(parent_policy, dict) and isinstance(child_policy, dict)
    if both_policies and "strategy" in child_policy and child_policy["strategy"] != parent_policy.get("strategy"):
        merged["evolution"] = dict(child_policy)
    parent_operators = parent.get("operators")
    child_operators = child.get("operators")
    if isinstance(parent_operators, dict) and isinstance(child_operators, dict):
        merged["operators"] = _merge_operators(parent_operators, child_operators)
    parent_orchestrator = parent.get("orchestrator") or {}
    child_orchestrator = child.get("orchestrator") or {}
    both_flows = isinstance(parent_orchestrator, dict) and isinstance(child_orchestrator, dict)
    if (
        both_flows
        and isinstance(parent_orchestrator.get("operators"), dict)
        and isinstance(child_orchestrator.get("operators"), dict)
    ):
        merged["orchestrator"]["operators"] = _merge_operators(
            parent_orchestrator["operators"], child_orchestrator["operators"]
        )
    return merged


def _operator_bindings(config: dict[str, Any]) -> dict[str, Any]:
    return config.get("operators") or (config.get("orchestrator") or {}).get("operators") or {}


def _experiment_method(config: dict[str, Any]) -> str | None:
    flow = config.get("orchestrator") or {}
    if flow.get("use") == "artifact_group" or flow.get("module") == "corsi.orchestration.orchestrator.artifact_group":
        return "artifact_group"
    method = config.get("method") or (config.get("evolution") or {}).get("strategy")
    if method is None:
        use = flow.get("use")
        method = {
            "population": "gepa",
            "ace": "ace",
            "ahe": "ahe",
            "opro": "opro",
            "skillopt": "skillopt",
            "dgm": "dgm",
            "hyperagents": "hyperagents",
            "meta_harness": "meta_harness",
        }.get(use)
        if method is None and use == "default":
            ops = _operator_bindings(config)
            diagnose = _describe_operator(ops.get("diagnose")) or ""
            optimize = _describe_operator(ops.get("optimize")) or ""
            markers = (
                "component_rca",
                "ComponentDiagnose",
                "ComponentOptimize",
                "TraceComparisonDiagnose",
                "PairedComponentRCA",
            )
            is_comp_rca = any(marker in desc for desc in (diagnose, optimize) for marker in markers)
            if is_comp_rca:
                method = "component_rca"
    if method == "component_rca":
        return "component"
    return method if isinstance(method, str) and method in METHOD_DESCRIPTIONS else None


def _describe_operator(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    if isinstance(value.get("use"), str):
        return value["use"]
    module = value.get("module")
    name = value.get("name")
    if isinstance(module, str) and isinstance(name, str):
        return f"{module}.{name}"
    return None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _method_defaults(root):
    path = _corsi_root(root) / "lab/lab_method_defaults.yaml"
    return load_mapping(path)[0] if path.is_file() else {}


def _scope_request(root, config, policies, *, method="", expand=False, editable_paths=None):
    target = config.get("target")
    agent = config.get("agent") or (target if isinstance(target, dict) and target.get("kind") == "agent" else {})
    if not isinstance(agent, dict):
        raise LabError("SCOPE_DECLARATION", "实验 agent 必须是配置映射")
    declaration = agent.get("components_file")
    if isinstance(declaration, str) and not (root / declaration).resolve().is_relative_to(root.resolve()):
        raise LabError("SCOPE_DECLARATION", "组件清单须位于 CO-RSI 项目内")
    return dict(
        template=config,
        method_policies=policies,
        base_dir=str(root),
        method=method,
        expand=expand,
        editable_paths=editable_paths,
    )


def _has_scope_query(root):
    return (_corsi_root(root) / "application/recipe/scope.py").is_file()


def _scope_results(root, requests):
    if not requests:
        return []
    try:
        return framework_json(root, _SCOPE_QUERY, payload=requests)
    except LabError as error:
        return [dict(error=error.message) for _ in requests]


def _query_scope(root, base, method, *, expand=True, editable_paths=None):
    template = resolve_experiment(root, base, rebase_to=root)["config"]
    policies = _method_defaults(root) if method else {}
    if method and method not in policies:
        raise LabError("METHOD_INVALID", "该平台没有所选方法模板")
    request = _scope_request(
        root,
        template,
        {method: policies[method]} if method else {},
        method=method,
        expand=expand,
        editable_paths=editable_paths,
    )
    (result,) = _scope_results(root, [request])
    if result.get("error"):
        raise LabError("SCOPE_QUERY", result["error"])
    return result["selection"]


def experiment_scope(root, params):
    if not _has_scope_query(root):
        raise LabError("SCOPE_QUERY", "当前 CO-RSI 项目未提供实验范围查询")
    selection = _query_scope(root, str(params.get("base") or ""), str(params.get("method") or ""))
    return dict(success=True, selection=_public_selection(selection))


def _public_selection(selection):
    result = {key: value for key, value in selection.items() if key not in ("policy", "worker")}
    if "operators" in result:
        result["operators"] = {stage: _describe_operator(binding) for stage, binding in result["operators"].items()}
    return result


def _shortcut_epochs(examples: dict) -> dict[str, int | None]:
    """Map registered shortcut paths to budgets. None blocks only the affected card."""
    try:
        options = _parse_experiment_yaml(SHORTCUTS_PATH.read_text(encoding="utf-8"))
    except (LabError, OSError, ValueError):
        options = {}
    shortcuts = {}
    for key in REQUIRED_SHORTCUTS.union(options):
        entry = examples.get(key)
        recipe = entry.get("recipe") if isinstance(entry, dict) else None
        if not isinstance(recipe, str):
            continue
        settings = options.get(key)
        epochs = settings.get("num_epochs") if isinstance(settings, dict) else None
        shortcuts[recipe] = epochs if type(epochs) is int and epochs > 0 else None
    return shortcuts


def workspace_runtime(config, agent):
    """Project only public capability requirements for both catalog and launch checks."""
    runtime = agent.get("runtime") or {}
    values = ("transport", "acp_backend", "metering", "isolation_level")
    flags = (
        "model_only_network", "trusted_model_gateway", "max_calls", "upstream_stream",
        "gateway_url", "container_image", "acp_command",
    )
    requirements = {key: runtime[key] for key in values if key in runtime}
    requirements.update({key: True for key in flags if runtime.get(key)})
    if (config.get("broker") or {}).get("max_calls"):
        requirements["max_calls"] = True
    isolation = (config.get("sandbox") or {}).get("isolation_level")
    if isolation and isolation != "os_light":
        requirements["isolation_level"] = isolation
    return requirements


def list_experiments(root: Path) -> list[dict[str, Any]]:
    """List every selectable experiment preset with its effective benchmark and budget."""
    rows: list[dict[str, Any]] = []
    jiuwen_methods = (_corsi_root(root) / "application/native_methods.py").is_file()
    query_enabled = _has_scope_query(root)
    policies = _method_defaults(root) if query_enabled else {}
    requests, pending = [], []
    catalog = _official_cases(root)
    paths = list(_selectable_configs(root, catalog=catalog))
    shortcuts = _shortcut_epochs(catalog.get("examples") or {})
    paper_template = _paper_template(root)
    compose_paths = []
    if query_enabled:
        for path in paths:
            rel_parts = Path(_relative_to(root, path)).parts
            if any(part.startswith("_") for part in rel_parts):
                continue
            try:
                data, _ = load_mapping(path)
            except LabError:
                continue
            if _is_flat_experiment(data):
                compose_paths.append(path.resolve())
    composed = _composed_templates(root, compose_paths)
    for path in paths:
        rel = _relative_to(root, path)
        row: dict[str, Any] = {
            "path": rel,
            "origin": ("example" if rel.startswith("examples/") else "workspace"),
            "name": path.stem,
            "benchmark": None,
            "scoring": None,
            "counts": {},
            "max_attempts": None,
            "token_limit": None,
            "total_timeout": None,
            "backend": None,
            "operators": {},
            "error": None,
        }
        try:
            resolved = resolve_experiment(root, rel, rebase_to=root, composed=composed)
        except LabError as exc:
            row["error"] = exc.message
            rows.append(row)
            continue
        config = resolved["config"]
        benchmark = (config.get("evaluation") or {}).get("benchmark")
        if not isinstance(benchmark, dict) or not (benchmark.get("use") or benchmark.get("name")):
            if rel == paper_template.as_posix():
                loop = config["loop"]
                scope = config["scope"]
                rows.append(
                    {
                        **row,
                        "benchmark": "paper_refinement",
                        "paper_template": True,
                        "name": config["name"],
                        "optimization_objects": ["artifact"],
                        "max_attempts": loop["max_attempts"],
                        "scheduling": loop.get("scheduling", {}),
                        "editable_scope": [{"path": path, "component": "paper"} for path in scope["editable"]],
                        "operators": {
                            stage: _describe_operator(binding) for stage, binding in _operator_bindings(config).items()
                        },
                    }
                )
            continue
        loop = config.get("loop") if isinstance(config.get("loop"), dict) else {}
        budget = loop.get("budget") if isinstance(loop.get("budget"), dict) else {}
        raw_target = config.get("target")
        agent = raw_target if isinstance(raw_target, dict) and raw_target.get("kind") == "agent" else {}
        operators = _operator_bindings(config)
        if query_enabled:
            try:
                requests.append(_scope_request(root, config, policies))
                pending.append(row)
            except LabError as error:
                row["scope_error"] = error.message
        has_scope_or_evo = bool(config.get("scope"))
        exec_mode = (resolved.get("composition") or config).get("mode")
        if exec_mode is None:
            if loop.get("max_attempts") == 0 or (config.get("orchestrator") or {}).get("use") == "evaluation":
                exec_mode = "baseline"
            else:
                exec_mode = "evolution"
        row.update(
            {
                "name": config.get("name") or path.stem,
                "composed": "composition" in resolved,
                "official_variant": path.is_relative_to(_corsi_root(root) / "examples"),
                "research_group": "swebench" if rel.startswith("examples/swebench/") else None,
                "benchmark": benchmark.get("use") or benchmark.get("name"),
                "optimization_objects": ["harness"],
                "scoring": benchmark.get("variant"),
                "dataset_source": (benchmark.get("config") or {}).get("source"),
                "counts": (benchmark.get("config") or {}).get("counts")
                if isinstance((benchmark.get("config") or {}).get("counts"), dict)
                else {},
                "max_attempts": _int_or_none(loop.get("max_attempts")),
                "scheduling": loop.get("scheduling", {}),
                "token_limit": _int_or_none(budget.get("token_limit")),
                "cost_limit": budget.get("cost_limit"),
                "total_timeout": _int_or_none(loop.get("total_timeout")),
                "backend": agent.get("backend"),
                "worker_backend": models.worker_backend(config) if agent.get("backend") else "",
                "runtime_image": HARNESS_IMAGES.get(agent.get("backend")),
                "case_images": [
                    item["container_image"] for item in (agent.get("runtime"), models.active_worker(config))
                    if isinstance(item, dict) and item.get("container_image")
                ],
                "locked_operator_stages": ["diagnose", "optimize"]
                if jiuwen_methods and agent.get("backend") == "jiuwenswarm" and has_scope_or_evo
                else [],
                "operators": {stage: _describe_operator(operators.get(stage)) for stage in STAGES},
                "method": _experiment_method(config),
                "execution_mode": exec_mode,
                "extends": resolved["chain"][:-1],
                "parser": resolved["parser"],
            }
        )
        if row["benchmark"] == "swebench":
            row["workspace_runtime"] = workspace_runtime(config, agent)
            row["local_grading_images"] = bool((benchmark.get("config") or {}).get("local_images"))
        row.update(round_plan(row, config))
        if rel in shortcuts and row["method"] == "gepa" and row.get("rounds_per_epoch"):
            epochs = shortcuts.get(rel)
            if epochs is None:
                row["quick_error"] = "无法读取快捷模板预算，请检查 Lab 的 config/shortcuts.yaml。"
            else:
                row["quick_num_epochs"] = epochs
        rows.append(row)
    for row, result in zip(pending, _scope_results(root, requests), strict=True):
        if result.get("error"):
            row["scope_error"] = result["error"]
        else:
            row["method_availability"] = result["methods"]
            row["scope"] = _public_selection(result["selection"])
            if "operators" in row["scope"]:
                row["operators"] = row["scope"]["operators"]
                row["fixed_operator_stages"] = row["scope"]["fixed_operator_stages"]
            row["frozen_only"] = row["scope"]["kind"] == "frozen"
    return rows


def _module_summary(path: Path) -> str:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, OSError, UnicodeDecodeError):
        return ""
    doc = ast.get_docstring(tree) or ""
    first = doc.strip().splitlines()[0] if doc.strip() else ""
    return first[:90]


def _module_symbols(path: Path) -> tuple[list[str], list[str]]:
    """Return (defined classes, exported symbols including re-exported classes)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, OSError, UnicodeDecodeError):
        return [], []
    classes: list[str] = []
    symbols: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            classes.append(node.name)
            symbols.append(node.name)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                symbols.append(alias.asname or alias.name)
    return classes, symbols


def _registry_entries(root: Path) -> list[dict[str, str]]:
    """Read declared operator names from the selected checkout's registry and manifests."""
    corsi_dir = _corsi_root(root)
    registry_path = corsi_dir / "orchestration" / "registry.py"
    sources: list[Path] = [registry_path] if registry_path.is_file() else []
    algorithm_dir = corsi_dir / "algorithm"
    if algorithm_dir.is_dir():
        sources.extend(sorted(algorithm_dir.glob("*/manifest.py")))
    if not sources:
        return []
    entries: dict[tuple[str, str], dict[str, str]] = {}
    tuple_pattern = re.compile(
        r'\(\s*"(?P<stage>[a-z_]+)"\s*,\s*"(?P<name>[a-z0-9_]+)"\s*,\s*'
        r'(?:"(?P<module>[A-Za-z0-9_.]+)"\s*,\s*)?'
        r'"(?P<implementation>[A-Za-z0-9_.]+)"(?:\s*,\s*(?:True|False))?\s*,?\s*\)'
    )
    for source_path in sources:
        text = source_path.read_text(encoding="utf-8")
        for match in tuple_pattern.finditer(text):
            entry = match.groupdict(default="")
            entries.setdefault((entry["stage"], entry["name"]), entry)
        for match in re.finditer(r'register\(\s*"([a-z_]+)"\s*,\s*"([a-z0-9_]+)"', text):
            stage, name = match.groups()
            entries.setdefault((stage, name), dict(stage=stage, name=name, module="", implementation=""))
    return list(entries.values())


def operator_aliases(root: Path) -> dict[tuple[str, str], str]:
    """Reverse expanded bindings only when the stage and implementation match."""
    return {
        (entry["stage"], f"{entry['module']}.{entry['implementation']}"): entry["name"]
        for entry in _registry_entries(root)
        if entry["module"] and entry["implementation"]
    }


def list_operators(root: Path) -> list[dict[str, Any]]:
    """List each registered name once, with discoverable unregistered implementations."""
    sources: dict[tuple[str, str], tuple[Path, list[str], list[str]]] = {}
    definitions: dict[tuple[str, str], Path] = {}
    exports: dict[tuple[str, str], Path] = {}
    corsi_dir = _corsi_root(root)
    for stage in STAGES:
        paths = list((corsi_dir / "orchestration" / "operator" / stage).glob("*.py"))
        paths.extend((corsi_dir / "algorithm").glob(f"*/operators/{stage}/*.py"))
        for path in sorted(paths):
            if path.name.startswith("_"):
                continue
            classes, symbols = _module_symbols(path)
            sources[stage, path.stem] = (path, classes, symbols)
            for symbol in classes:
                definitions.setdefault((stage, symbol), path)
            for symbol in symbols:
                exports.setdefault((stage, symbol), path)

    rows: dict[tuple[str, str], dict[str, Any]] = {}
    registered_files: set[Path] = set()
    registered_symbols: set[tuple[str, str]] = set()
    for entry in _registry_entries(root):
        stage, name = entry["stage"], entry["name"]
        if stage not in STAGES:
            continue
        implementation = entry["implementation"].rsplit(".", 1)[-1]
        path = None
        if entry["module"]:
            module_parts = entry["module"].split(".")
            base_parent = corsi_dir.parent if module_parts[0] == "corsi" else root
            module_path = base_parent.joinpath(*module_parts).with_suffix(".py")
            if module_path.is_file():
                path = module_path
        if path is None:
            symbol = (stage, implementation)
            path = definitions.get(symbol) or exports.get(symbol)
        if path is None and (stage, name) in sources:
            path, classes, _ = sources[stage, name]
            if not implementation and classes:
                implementation = classes[0]
        if path is not None:
            registered_files.add(path)
        if implementation:
            registered_symbols.add((stage, implementation))
        rows[stage, name] = {
            "stage": stage,
            "name": name,
            "file": path.name if path is not None else "",
            "class": implementation,
            "registered": True,
            "summary": _module_summary(path) if path is not None else "",
        }

    for (stage, name), (path, classes, symbols) in sources.items():
        if (stage, name) in rows or path in registered_files:
            continue
        if any((stage, symbol) in registered_symbols for symbol in symbols):
            continue
        rows[stage, name] = {
            "stage": stage,
            "name": name,
            "file": path.name,
            "class": classes[0] if classes else "",
            "registered": False,
            "summary": _module_summary(path),
        }
    order = {stage: index for index, stage in enumerate(STAGES)}
    return sorted(rows.values(), key=lambda row: (order.get(row["stage"], len(order)), row["name"]))


def list_scenarios(root: Path) -> list[dict[str, Any]]:
    """List benchmark scenario directories present in the workspace."""
    scenarios_dir = root / "examples"
    rows: list[dict[str, Any]] = []
    if not scenarios_dir.is_dir():
        return rows
    for directory in sorted(scenarios_dir.iterdir()):
        if not directory.is_dir() or directory.name.startswith("_"):
            continue
        entries = sorted(item.name for item in directory.iterdir())
        if not (directory / "recipe.yaml").is_file() and scenarios_dir != (root / "examples"):
            continue
        title = ""
        readme = directory / "README.md"
        if readme.is_file():
            for line in readme.read_text(encoding="utf-8").splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()
                    break
        rows.append(
            {
                "id": directory.name,
                "title": title,
                "has_recipe": (directory / "recipe.yaml").is_file(),
                "entries": entries[:12],
            }
        )
    return rows


def list_recipes(root: Path) -> list[dict[str, Any]]:
    """List bundled method recipes and the common examples."""
    corsi_dir = _corsi_root(root)
    paths = [
        *(corsi_dir / "algorithm").glob("*/recipe.yaml"),
        *(corsi_dir / "orchestration").glob("**/*.example.yaml"),
    ]
    return [
        {
            "name": path.parent.name + ".yaml" if path.name == "recipe.yaml" else path.name,
            "path": _relative_to(root, path),
            "bytes": path.stat().st_size,
        }
        for path in sorted(paths)
    ]


ARTIFACT_PREFIX = "artifact:"
ARTIFACT_MANIFEST = "rsi-lab-artifact.yaml"
ARTIFACT_IMAGE = "corsi-artifact-runtime:local"
_LOCAL_MODEL_LOCK = threading.Lock()
_LOCAL_MODEL_MODULE = None


def _self_module():
    return sys.modules.get(__name__) or SimpleNamespace(**globals())


def _local_model_module():
    global _LOCAL_MODEL_MODULE
    if _LOCAL_MODEL_MODULE is not None:
        return _LOCAL_MODEL_MODULE
    with _LOCAL_MODEL_LOCK:
        if _LOCAL_MODEL_MODULE is not None:
            return _LOCAL_MODEL_MODULE
        path = Path(__file__).with_name("rsi_lab_local_model.py")
        module_name = "rsi_lab_local_model_" + hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
        existing = sys.modules.get(module_name)
        if existing is None:
            spec = importlib.util.spec_from_file_location(module_name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            existing = sys.modules.setdefault(module_name, module)
        _LOCAL_MODEL_MODULE = existing
    return _LOCAL_MODEL_MODULE


def model_template(root: Path, key: str) -> tuple[Path, Path, dict[str, Any]]:
    return _local_model_module().model_template(_self_module(), root, key)


def list_model_templates(root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    return _local_model_module().list_model_templates(_self_module(), root)


def create_model_experiment(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    return _local_model_module().create_model_experiment(_self_module(), root, payload)


def start_model_run(root: Path, run_name: str, experiment: str, payload: dict[str, Any]) -> dict[str, Any]:
    return _local_model_module().start_model_run(_self_module(), root, run_name, experiment, payload)


def _cannbench_runner():
    spec = importlib.util.spec_from_file_location("rsi_lab_cannbench", Path(__file__).with_name("rsi_lab_cannbench.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _artifact_runtime_roots(root: Path) -> tuple[list[Path], list[str]]:
    config = Path(__file__).resolve().parents[1] / "config.yaml"
    if not config.is_file():
        config = Path(__file__).resolve().parents[3] / "plugins/rsi-lab/config.yaml"
    settings = load_mapping(config)[0] if config.is_file() else {}
    extra = settings.get("artifact_runtime_root")
    try:
        runtime = resolve_platform_root(extra) if extra else root
    except LabError as exc:
        return [root], [exc.message]
    return list(dict.fromkeys((root, runtime, _example_source(root)))), []


artifact_runtime_roots = _artifact_runtime_roots


def _artifact_templates(root: Path) -> tuple[dict[str, tuple[Path, Path]], list[str]]:
    templates = {}
    roots, warnings = _artifact_runtime_roots(root)
    for runtime in roots:
        examples = runtime / "examples"
        scenarios = (examples if examples.is_dir() else runtime / "scenarios").resolve()
        has_catalog = (runtime / OFFICIAL_CASES).is_file() or (runtime / OFFICIAL_CASES_LEGACY).is_file()
        paths = (
            (runtime / relative for relative in (_official_cases(runtime).get("artifacts") or {}).values())
            if has_catalog
            else scenarios.glob(f"*/{ARTIFACT_MANIFEST}")
        )
        for path in sorted(paths):
            if not path.is_file():
                continue
            if not SAFE_NAME_RE.fullmatch(path.parent.name) or not path.resolve().is_relative_to(scenarios):
                continue
            key = f"{ARTIFACT_PREFIX}{path.parent.name}"
            templates.setdefault(key, (runtime, path))
    # Only the built-in workspace gets the wheel's host-only games. Explicit projects
    # retain their own templates, and a source checkout takes precedence.
    if models.owner.get() == "standalone" and root == models.storage.official_workspace():
        for path in sorted(GAME_TEMPLATES.glob("*/rsi-lab-artifact.yaml")):
            key = ARTIFACT_PREFIX + path.parent.name
            templates.setdefault(key, (GAME_TEMPLATES.parents[2], path))
    return templates, warnings


def _resolve_artifact_mode_manifest(
    path: Path,
    manifest: dict[str, Any],
    execution_mode: str | None = None,
) -> tuple[Path, dict[str, Any], str]:
    raw_modes = manifest.get("execution_modes")
    default_mode = manifest.get("default_execution_mode") or (
        "os_light" if _is_os_light_artifact(manifest) else "container"
    )
    if isinstance(raw_modes, dict) and raw_modes:
        selected = execution_mode or default_mode
        if selected not in raw_modes or not isinstance(raw_modes[selected], dict):
            allowed = ", ".join(raw_modes.keys())
            raise LabError("ARTIFACT_MODE", f"不支持的执行模式：{selected}（可选：{allowed}）")
        mode_cfg = raw_modes[selected]
        effective = deepcopy(manifest)
        for field, value in mode_cfg.items():
            effective[field] = deepcopy(value)
        effective["execution_mode"] = selected
        effective["default_execution_mode"] = default_mode
        if selected == "os_light":
            effective.pop("runtime_image", None)
            effective.pop("runtime_python", None)
        recipe_rel = effective.get("recipe", manifest.get("recipe", "recipe.yaml"))
    else:
        selected = execution_mode or default_mode
        if execution_mode is not None and execution_mode != default_mode:
            raise LabError("ARTIFACT_MODE", f"不支持的执行模式：{execution_mode}（可选：{default_mode}）")
        effective = deepcopy(manifest)
        effective["execution_mode"] = selected
        effective["default_execution_mode"] = default_mode
        recipe_rel = effective.get("recipe", "recipe.yaml")
    recipe = (path.parent / recipe_rel).resolve()
    if (
        not recipe.is_relative_to(path.parent.resolve())
        or recipe.suffix not in (".yaml", ".yml")
        or not recipe.is_file()
    ):
        raise LabError("ARTIFACT_RECIPE", f"产物模板的 Recipe 不可用：{path}")
    return recipe, effective, selected


def _artifact_execution_modes_summary(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    raw_modes = manifest.get("execution_modes")
    default_mode = manifest.get("default_execution_mode") or (
        "os_light" if _is_os_light_artifact(manifest) else "container"
    )
    if isinstance(raw_modes, dict) and raw_modes:
        items = []
        for mode_name, mode_cfg in raw_modes.items():
            if not isinstance(mode_cfg, dict):
                continue
            items.append(
                {
                    "mode": str(mode_name),
                    "default": mode_name == default_mode,
                    "recipe": mode_cfg.get("recipe"),
                    "runtime_image": mode_cfg.get("runtime_image"),
                    "dockerfile": mode_cfg.get("dockerfile"),
                    "docker_required": mode_name != "os_light",
                }
            )
        return items
    return [
        {
            "mode": default_mode,
            "default": True,
            "recipe": manifest.get("recipe", "recipe.yaml"),
            "runtime_image": manifest.get("runtime_image"),
            "dockerfile": manifest.get("dockerfile"),
            "docker_required": default_mode != "os_light",
        }
    ]


def _load_artifact_template(path: Path, *, execution_mode: str | None = None) -> tuple[Path, dict[str, Any]]:
    manifest = _parse_experiment_yaml(path.read_text(encoding="utf-8"))
    if manifest.get("runner") == "cannbench-product":
        return path, manifest
    if path.is_relative_to(GAME_TEMPLATES):
        # Container recipes and Dockerfiles are distributed with the full example.
        manifest["execution_modes"] = {"os_light": manifest["execution_modes"]["os_light"]}
        manifest["description"] = manifest.get("description", "").partition("。")[0] + "。游戏运行时随 CO-RSI 安装。"
    recipe, effective, _ = _resolve_artifact_mode_manifest(path, manifest, execution_mode=execution_mode)
    return recipe, effective


def _artifact_template(
    root: Path,
    key: str,
    *,
    execution_mode: str | None = None,
) -> tuple[Path, Path, dict[str, Any]]:
    templates, _ = _artifact_templates(root)
    if key == "artifact:cannbench_operator" and key not in templates:
        key = "artifact:cannbench"
    template = templates.get(key)
    if template is None:
        raise LabError("ARTIFACT_TEMPLATE", f"未找到已注册的产物模板：{key}")
    runtime, path = template
    recipe, manifest = _load_artifact_template(path, execution_mode=execution_mode)
    return runtime, recipe, manifest


artifact_template = _artifact_template


def _artifact_field(recipe: dict[str, Any], field: str) -> tuple[dict[str, Any], str]:
    *parts, key = field.split(".")
    section = recipe
    for part in parts:
        section = section.get(part)
        if not isinstance(section, dict):
            raise LabError("ARTIFACT_MANIFEST", f"Recipe 字段不存在：{field}")
    if key not in section:
        raise LabError("ARTIFACT_MANIFEST", f"Recipe 字段不存在：{field}")
    return section, key


def _artifact_path_rule(pattern: str) -> re.Pattern[str]:
    """Use the same segment boundaries as the core Surface matcher."""
    parts = pattern.split("/")
    if any(part in ("", ".", "..") for part in parts) or re.search(r"[\\:?\[\]{}!()|+^$]", pattern):
        raise LabError("ARTIFACT_SCOPE", f"无效的产物文件规则：{pattern}")
    expression = []
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part == "**":
            expression.append(r"[^/]+(?:/[^/]+)*" if last else r"(?:[^/]+/)*")
        else:
            if "**" in part:
                raise LabError("ARTIFACT_SCOPE", f"无效的产物文件规则：{pattern}")
            expression.append(re.escape(part).replace(r"\*", "[^/]*"))
            if not last:
                expression.append("/")
    return re.compile("".join(expression))


def _artifact_editable_files(recipe: dict[str, Any], source: Path) -> list[str]:
    target = recipe["target"]
    surface = recipe.get("scope") or {}
    include = [_artifact_path_rule(rule) for rule in target.get("include", ())]
    exclude = [_artifact_path_rule(rule) for rule in target.get("exclude", ())]
    read_only = [_artifact_path_rule(rule) for key in ("readonly", "no_access") for rule in surface.get(key, ())]
    editable = surface.get("editable", ())
    files = set()
    for pattern in editable:
        rule = _artifact_path_rule(pattern)
        expansion = f"{pattern}/*" if pattern.split("/")[-1] == "**" else pattern
        for path in source.glob(expansion):
            if not path.is_file() or path.resolve() != path:
                continue
            parts = path.relative_to(source).parts
            if "__pycache__" in parts[:-1] or parts[-1].endswith(".pyc"):
                continue
            name = "/".join(parts)
            if re.search(r"[\\:*?\[\]{}!()|+^$]", name):
                continue
            if not rule.fullmatch(name) or not any(item.fullmatch(name) for item in include):
                continue
            if any(item.fullmatch(name) for item in read_only):
                continue
            if any(item.fullmatch("/".join(parts[:end])) for item in exclude for end in range(1, len(parts) + 1)):
                continue
            files.add(name)
    return sorted(files)


def _artifact_operator_options(root: Path, recipe: dict[str, Any]) -> dict[str, list[str]]:
    """Use the registry of the checkout that will execute the Recipe."""
    registered = _registry_entries(root)
    group = recipe.get("orchestrator", {}).get("use") == "artifact_group"
    group_only = {"artifact_single_patch", "artifact_single_agent", "group_lexicographic"}
    choices = {stage: set() for stage in STAGES}
    for entry in registered:
        stage, name = entry["stage"], entry["name"]
        if stage not in choices or (group and stage in ("select", "rollout", "diagnose")):
            continue
        if not recipe.get("population") and name in GEPA_OPERATORS:
            continue
        if group or name not in group_only:
            choices[stage].add(name)
    return {stage: sorted(names) for stage, names in choices.items()}


def _apply_artifact_overrides(
    recipe: dict[str, Any], source: Path, overrides: dict[str, Any], operator_root: Path | None
) -> None:
    choices = overrides.get("operators")
    if choices is not None and not isinstance(choices, dict):
        raise LabError("ARTIFACT_OPERATORS", "阶段算子须按阶段指定已注册的名称")
    if choices:
        if operator_root is None:
            raise LabError("ARTIFACT_OPERATORS", "找不到阶段算子对应的平台注册表")
        stages = recipe if "operators" in recipe else recipe.setdefault("orchestrator", {})
        operators = stages.setdefault("operators", {})
        allowed = _artifact_operator_options(operator_root, recipe)
        for stage, choice in choices.items():
            _validate_operator_stage(stage)
            if not isinstance(choice, str):
                raise LabError("ARTIFACT_OPERATORS", f"{stage} 算子须为已注册的名称")
            if not choice or choice == "inherit" or choice == _describe_operator(operators.get(stage)):
                continue
            if choice not in allowed[stage]:
                raise LabError("OPERATOR_UNKNOWN", f"该阶段没有这个可选算子：{stage}/{choice}")
            operators[stage] = {"use": choice}
        _validate_gepa(operators)

    def merge(base, patch):
        for key, value in patch.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                merge(base[key], value)
            else:
                base[key] = value

    configs = overrides.get("operator_configs", {})
    if not isinstance(configs, dict):
        raise LabError("ARTIFACT_OPERATORS", "算子参数须为 JSON 对象")
    bindings = _operator_bindings(recipe)
    for stage, config in configs.items():
        _validate_operator_stage(stage)
        if not isinstance(config, dict) or not isinstance(bindings.get(stage), dict):
            raise LabError("ARTIFACT_OPERATORS", "每个阶段的参数须为 JSON 对象")
        merge(bindings[stage].setdefault("config", {}), config)
    config = overrides.get("orchestrator_config", {})
    if not isinstance(config, dict):
        raise LabError("ARTIFACT_CONFIG", "编排参数须为 JSON 对象")
    if config:
        merge(recipe.setdefault("orchestrator", {}).setdefault("config", {}), config)
    scheduling = overrides.get("scheduling")
    if scheduling is not None:
        validated_sched = _validate_scheduling(scheduling)
        if validated_sched:
            recipe.setdefault("loop", {}).update({"scheduling": validated_sched})
    concurrency = overrides.get("concurrency", {})
    if concurrency:
        if any(type(value) is not int or value < 1 for value in concurrency.values()):
            raise LabError("ARTIFACT_CONFIG", "并发数须为正整数")
        target_sched = recipe.setdefault("loop", {}).setdefault("scheduling", {})
        quotas = target_sched.setdefault("quotas", {})
        if "max_operator_calls" in concurrency:
            quotas.setdefault("search", {})["frontier"] = concurrency["max_operator_calls"]
        if "max_active_workers" in concurrency:
            quotas.setdefault("compute", {})["slots"] = concurrency["max_active_workers"]
        _validate_scheduling(target_sched)
    _reject_yaml_credentials(recipe)

    picked = overrides.get("editable_paths")
    if picked is not None:
        if not isinstance(picked, list) or not picked or any(not isinstance(item, str) for item in picked):
            raise LabError("SCOPE_REQUIRED", "请至少选择一个可编辑文件")
        allowed_paths = set(_artifact_editable_files(recipe, source))
        if any(item not in allowed_paths for item in picked):
            raise LabError("SCOPE_NOT_ALLOWED", "可编辑范围包含产物模板未开放的文件")
        surface = recipe["scope"]
        surface["editable"] = list(dict.fromkeys(picked))
        read_only = sorted(allowed_paths.difference(picked))
        if read_only:
            surface["readonly"] = list(dict.fromkeys([*surface.get("readonly", ()), *read_only]))


def artifact_method(root: Path, method: str) -> dict[str, Any]:
    if (
        method not in ("artifact_single", "artifact_group")
        or not (root / f"corsi/orchestration/artifact_methods/{method}.yaml").is_file()
    ):
        raise LabError("METHOD_INVALID", "该产物任务没有所选方法模板")
    return load_mapping(root / f"corsi/orchestration/artifact_methods/{method}.yaml")[0]


def _artifact_method_manifest(
    root: Path, manifest: dict[str, Any], method: str, recipe: dict[str, Any] | None = None
) -> dict[str, Any]:
    result = deepcopy(manifest)
    for key, value in artifact_method(root, method).get("runtime", {}).items():
        if recipe is not None and key in ("run_paths", "recipe_environment") and isinstance(value, dict):
            active = {}
            for field, setting in value.items():
                try:
                    _artifact_field(recipe, field)
                except LabError:
                    # Retained task Workers need only their own runtime fields.
                    continue
                active[field] = setting
            value = active
        result[key] = {**result.get(key, {}), **value} if isinstance(value, dict) else value
    for key, value in manifest.get("method_runtime", {}).get(method, {}).items():
        result[key] = deepcopy(value)
    return result


def _artifact_task_agents(source: Path, context: Path):
    case_task = source / "context/task.json"
    task = case_task if case_task.is_file() else context / "task.json"
    return (_read_json(task) or {}).get("agents", [])


def _corsi_package_root() -> Path:
    candidate = GAME_TEMPLATES.parents[1].resolve()
    if (candidate / "adapters").is_dir():
        return candidate
    try:
        import corsi as _corsi_pkg

        return Path(_corsi_pkg.__file__).resolve().parent
    except (ImportError, AttributeError, TypeError):
        return candidate


def _resolve_artifact_path(base_dir: Path, raw: Any) -> tuple[Path, bool]:
    if isinstance(raw, str) and raw.startswith("pkg:corsi/"):
        rel = raw.removeprefix("pkg:corsi/")
        parts = rel.split("/")
        if not rel or any(part in ("", ".", "..") for part in parts):
            raise LabError("ARTIFACT_RESOURCE", f"非法的包内资源路径：{raw}")
        pkg_root = _corsi_package_root()
        resolved = pkg_root.joinpath(*parts).resolve()
        if not resolved.is_relative_to(pkg_root):
            raise LabError("ARTIFACT_RESOURCE", f"包内资源路径越界：{raw}")
        return resolved, True
    return (base_dir / raw).resolve(), False


def _artifact_recipe(
    path: Path,
    manifest: dict[str, Any],
    overrides: dict[str, Any],
    runtime: Path | None = None,
    env: dict[str, str] | None = None,
    *,
    operator_root: Path | None = None,
) -> dict[str, Any]:
    recipe = _parse_experiment_yaml(path.read_text(encoding="utf-8"))
    _reject_yaml_credentials(recipe)
    target, source_key = _artifact_field(recipe, "target.source")
    if path.is_relative_to(GAME_TEMPLATES):
        # Resolve checkout-relative resources against the installed package.
        raw_ctx = target.get("context")
        if isinstance(raw_ctx, str) and raw_ctx.startswith("../../corsi/"):
            target["context"] = str(GAME_TEMPLATES.parents[1] / raw_ctx.removeprefix("../../corsi/"))
        service = _operator_bindings(recipe).get("optimize", {}).get("config", {}).get("session_service")
        if service and service["module"].startswith("examples."):
            service["module"] = "corsi.lab.game_templates." + service["module"].removeprefix("examples.")
    source, _ = _resolve_artifact_path(path.parent, target[source_key])
    raw_context = target.get("context")
    if raw_context is None:
        context, context_is_pkg = (source / "context").resolve(), False
    else:
        context, context_is_pkg = _resolve_artifact_path(path.parent, raw_context)
    owning_root = operator_root or runtime
    pkg_root = _corsi_package_root()
    context_allowed = context_is_pkg and context.is_relative_to(pkg_root)
    if owning_root is not None:
        source_invalid = not source.is_relative_to(owning_root)
        context_invalid = not context.is_relative_to(owning_root) and not context_allowed
        if source_invalid or context_invalid:
            raise LabError("ARTIFACT_RESOURCE", "产物目标和上下文须位于运行时目录内")
    if overrides.get("method"):
        method = artifact_method(owning_root, overrides["method"])
        agents = _artifact_task_agents(source, context)
        if overrides["method"] == "artifact_group" and (not isinstance(agents, list) or len(agents) < 2):
            raise LabError("METHOD_INCOMPATIBLE", "群体方法要求任务提供至少两个 Agent 的目标文件和编辑范围")
        previous = _operator_bindings(recipe)
        flow = deepcopy(method["orchestrator"])
        same_method = _orchestrator_key(recipe.get("orchestrator")) == _orchestrator_key(flow)
        if same_method:
            flow["config"].update(deepcopy(recipe["orchestrator"].get("config", {})))
        for stage, binding in previous.items():
            keep_gate = stage == "gate" and overrides["method"] == "artifact_single"
            if same_method or stage == "filter" or keep_gate:
                flow["operators"][stage] = binding
            elif isinstance(binding, dict) and _describe_operator(binding) == _describe_operator(
                flow["operators"].get(stage)
            ):
                flow["operators"][stage] = binding
        if overrides["method"] == "artifact_group":
            flow["config"]["num_agents"] = len(agents)
        flow["operators"].update(deepcopy(manifest.get("method_operators", {}).get(overrides["method"], {})))
        recipe["orchestrator"] = flow
        recipe.pop("operators", None)
        if method.get("loop", {}).get("scheduling"):
            recipe.setdefault("loop", {}).setdefault("scheduling", deepcopy(method["loop"]["scheduling"]))
        manifest = _artifact_method_manifest(owning_root, manifest, overrides["method"], recipe)
    roots = ("target.source", "target.context") if "context" in target else ("target.source",)
    for field in dict.fromkeys((*roots, *manifest.get("relative_paths", []))):
        section, key = _artifact_field(recipe, field)
        resolved, _ = _resolve_artifact_path(path.parent, section[key])
        if runtime is not None:
            if not resolved.is_relative_to(runtime):
                raise LabError("ARTIFACT_RESOURCE", f"资源须位于运行时目录内：{field}")
            section[key] = (PurePosixPath("/rsi-platform") / resolved.relative_to(runtime).as_posix()).as_posix()
        else:
            section[key] = str(resolved)
    for field, relative in (manifest.get("run_paths") or {}).items():
        section, key = _artifact_field(recipe, field)
        if not isinstance(relative, str) or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise LabError("ARTIFACT_MANIFEST", f"运行路径超出运行目录：{field}")
        if runtime is not None:
            relative = (PurePosixPath("/work") / Path(relative).as_posix().lstrip("/")).as_posix()
        section[key] = relative
    for field, variable in (manifest.get("recipe_environment") or {}).items():
        section, key = _artifact_field(recipe, field)
        if env is not None:
            if not env.get(variable):
                raise LabError("ARTIFACT_ENV", f"缺少运行配置：{variable}")
            section[key] = env[variable]
    loop = recipe.setdefault("loop", {})
    if "max_attempts" in overrides:
        loop["max_attempts"] = overrides["max_attempts"]
    if "token_limit" in overrides:
        loop.setdefault("budget", {})["token_limit"] = overrides["token_limit"]
    _apply_artifact_overrides(recipe, source, overrides, owning_root)
    if overrides.get("method") == "artifact_single":
        for stage in ("diagnose", "optimize"):
            agent = _operator_bindings(recipe).get(stage, {}).get("config", {}).get("agent", {})
            if agent.get("backend") == "command" and agent.get("args", [])[:2] == [
                "-m",
                "corsi.adapters.worker.native_edit",
            ]:
                paths = [".diagnosis/REPORT.md"] if stage == "diagnose" else _artifact_editable_files(recipe, source)
                agent["args"] += [part for path in paths for part in ("--editable", path)]
    # Managed state directories belong to this run, including after JSON patches.
    for field, relative in (manifest.get("run_paths") or {}).items():
        section, key = _artifact_field(recipe, field)
        if runtime is not None:
            relative = (PurePosixPath("/work") / Path(relative).as_posix().lstrip("/")).as_posix()
        section[key] = relative
    # Bind native sessions to the task inputs selected by this configuration.
    session = _operator_bindings(recipe).get("optimize", {}).get("config", {}).get("session")
    if isinstance(session, dict) and session.get("input_fingerprint") == "task_snapshot":
        digest = hashlib.sha256()
        includes = [_artifact_path_rule(p) for p in recipe["target"].get("include", [])]
        excludes = [_artifact_path_rule(p) for p in recipe["target"].get("exclude", [])]
        for path in sorted(source.rglob("*")):
            is_cache = "__pycache__" in path.parts or path.suffix == ".pyc"
            if not path.is_file() or path.is_symlink() or is_cache:
                continue
            name = path.relative_to(source).as_posix()
            if any(p.fullmatch(name) for p in includes) and not any(p.fullmatch(name) for p in excludes):
                digest.update(name.encode() + b"\0" + path.read_bytes())
        session["input_fingerprint"] = digest.hexdigest()
    return recipe


def list_artifact_templates(root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    rows = []
    try:
        templates, warnings = _artifact_templates(root)
    except (LabError, OSError, ValueError, TypeError) as exc:
        return rows, [str(exc)]
    for key, (runtime, path) in templates.items():
        try:
            source, manifest = _load_artifact_template(path)
            if manifest.get("runner") == "cannbench-product":
                rows.append(_cannbench_runner().catalog(sys.modules[__name__], runtime, key, manifest))
                continue
            recipe = _artifact_recipe(source, manifest, {})
            surface = recipe.get("scope") or {}
            loop = recipe.get("loop") or {}
            operators = _operator_bindings(recipe)
            target_source = Path(recipe["target"]["source"])
            task_context = Path(recipe["target"].get("context", target_source / "context"))
            agents = _artifact_task_agents(target_source, task_context)
            editable_files = (
                _artifact_editable_files(recipe, target_source) if target_source.is_relative_to(runtime) else []
            )
            label = manifest.get("title") or key.removeprefix(ARTIFACT_PREFIX)
            rows.append(
                {
                    "path": key,
                    "name": label,
                    "benchmark": key.removeprefix(ARTIFACT_PREFIX),
                    "scenario_label": label,
                    "optimization_objects": [manifest.get("optimization_object", "artifact")],
                    "configuration_kind": "file_recipe",
                    "description": manifest.get("description") or "",
                    "editable_scope": [{"path": item, "component": "artifact"} for item in surface.get("editable", [])],
                    "editable_files": editable_files,
                    "max_attempts": loop.get("max_attempts"),
                    "token_limit": (loop.get("budget") or {}).get("token_limit"),
                    "total_timeout": loop.get("total_timeout"),
                    "scoring": (recipe.get("evaluation") or {}).get("primary_metric"),
                    "operators": {stage: _describe_operator(operators.get(stage)) for stage in STAGES},
                    "operator_choices": _artifact_operator_options(runtime, recipe),
                    "operator_configs": {
                        stage: binding.get("config", {})
                        for stage, binding in operators.items()
                        if isinstance(binding, dict)
                    },
                    "orchestrator_config": recipe.get("orchestrator", {}).get("config", {}),
                    "scheduling": loop.get("scheduling", {}),
                    "runtime_image": manifest.get("runtime_image"),
                    "execution_mode": "os_light" if _is_os_light_artifact(manifest) else "container",
                    "default_execution_mode": manifest.get("default_execution_mode")
                    or ("os_light" if _is_os_light_artifact(manifest) else "container"),
                    "execution_modes": _artifact_execution_modes_summary(manifest),
                    "task_agents": agents,
                    "method_operators": {
                        method: {stage: _describe_operator(binding) for stage, binding in bindings.items()}
                        for method, bindings in manifest.get("method_operators", {}).items()
                    },
                    "method_availability": {
                        "artifact_single": {"available": True},
                        "artifact_group": {
                            "available": len(agents) >= 2,
                            "reason": "需要任务提供多个目标文件、编辑范围及群体评价接口",
                        },
                    },
                }
            )
        except (LabError, OSError, ValueError, TypeError, AttributeError) as exc:
            warnings.append(f"{key}: {exc}")
    return rows, warnings


def _artifact_descriptor(root: Path, name: str) -> Path:
    state = lab_state_dir(root).resolve()
    directory = (state / "artifact-configs").resolve()
    if directory.parent != state:
        raise LabError("ARTIFACT_CONFIG", "产物配置目录超出实验室工作区")
    return directory / f"{_safe_name(name, '实验名')}.json"


def create_artifact_experiment(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    action = payload.get("action")
    if action not in (None, "", "preview-yaml"):
        raise LabError("ARTIFACT_CONFIG", "产物 Recipe 仅支持表单配置与 YAML 预览")
    if payload.get("counts"):
        raise LabError("ARTIFACT_CONFIG", "任务划分和方法模板由产物 Recipe 固定")
    name = _safe_name(payload.get("name"), "实验名")
    template = str(payload.get("base") or "")
    requested_mode = payload.get("execution_mode")
    if requested_mode is not None and not isinstance(requested_mode, str):
        raise LabError("ARTIFACT_MODE", "execution_mode 须为字符串")
    requested_mode = requested_mode.strip() or None if isinstance(requested_mode, str) else None
    runtime, path, manifest = _artifact_template(root, template, execution_mode=requested_mode)
    effective_mode = manifest.get("execution_mode") or ("os_light" if _is_os_light_artifact(manifest) else "container")
    if manifest.get("runner") == "cannbench-product":
        values = _cannbench_runner().configuration(sys.modules[__name__], runtime, payload)
        result = dict(
            success=True,
            path=f"{ARTIFACT_PREFIX}{name}",
            chain=[template],
            preview=action == "preview-yaml",
            surface=values["scope"],
        )
        if result.get("preview"):
            return dict(
                result,
                content=_yaml_module().safe_dump(values, allow_unicode=True, sort_keys=False),
            )
        descriptor = _artifact_descriptor(root, name)
        with _JOBS_LOCK:
            if descriptor.exists() and not payload.get("overwrite"):
                raise LabError("EXPERIMENT_EXISTS", f"产物实验配置已存在：{name}")
            _write_json(descriptor, dict(template=template, overrides=values))
        return result
    overrides = {}
    for key in ("max_attempts", "token_limit"):
        if key not in payload:
            continue
        value = payload[key]
        if key == "token_limit" and value is None:
            overrides[key] = value
        elif type(value) is int and value >= 0:
            overrides[key] = value
        else:
            raise LabError("ARTIFACT_CONFIG", f"{key} 须为非负整数")
    for key in ("operators", "editable_paths", "operator_configs", "orchestrator_config", "method"):
        if payload.get(key) is not None:
            overrides[key] = payload[key]
    if "scheduling" in payload and payload["scheduling"] is not None:
        overrides["scheduling"] = _validate_scheduling(payload["scheduling"])
    overrides["concurrency"] = {
        key: payload[key] for key in ("max_operator_calls", "max_active_workers") if key in payload
    }
    descriptor = {"template": template, "overrides": overrides}
    if requested_mode is not None:
        overrides["execution_mode"] = effective_mode
        descriptor["execution_mode"] = effective_mode
    recipe = _artifact_recipe(path, manifest, overrides, operator_root=runtime)
    result = {
        "success": True,
        "path": f"{ARTIFACT_PREFIX}{name}",
        "chain": [template],
        "preview": action == "preview-yaml",
        "execution_mode": effective_mode,
        "surface": recipe.get("scope"),
    }
    if result.get("preview"):
        return dict(result, content=_yaml_module().safe_dump(recipe, allow_unicode=True, sort_keys=False))
    descriptor_path = _artifact_descriptor(root, name)
    with _JOBS_LOCK:
        if descriptor_path.exists() and not payload.get("overwrite"):
            raise LabError("EXPERIMENT_EXISTS", f"产物实验配置已存在：{name}")
        _write_json(descriptor_path, descriptor)
    return result


def reviewed_artifact(root: Path, experiment: str) -> tuple[Path, str]:
    """Render the descriptor the artifact runner will consume for a new run."""
    path = _artifact_descriptor(root, experiment.removeprefix(ARTIFACT_PREFIX))
    descriptor = _read_json(path)
    runtime, source, manifest = _artifact_template(
        root, descriptor["template"], execution_mode=descriptor.get("execution_mode")
    )
    recipe = descriptor["overrides"]
    if manifest.get("runner") != "cannbench-product":
        recipe = _artifact_recipe(source, manifest, recipe, operator_root=runtime)
    return path, _yaml_module().safe_dump(recipe, allow_unicode=True, sort_keys=False)


def _read_env_file_values(env_file: Path | None, allowed: set[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    if env_file is None:
        return values
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        match = re.fullmatch(r"(?:export\s+)?([a-zA-Z_][a-zA-Z_0-9]*)\s*=\s*(.*)", line.strip())
        if match:
            key, value = match.groups()
            if key in allowed:
                value = value.strip()
                values[key] = value[1:-1] if value[:1] in ("'", '"') and value[-1:] == value[:1] else value
    return values


def read_model_probe_env(env_file: Path) -> dict[str, str]:
    values = _read_env_file_values(env_file, {"OPENAI_API_KEY", "CORSI_MODEL_API_KEY"})
    key = values.get("OPENAI_API_KEY") or values.get("CORSI_MODEL_API_KEY")
    if key:
        values.setdefault("OPENAI_API_KEY", key)
        values.setdefault("CORSI_MODEL_API_KEY", key)
    return values


def _artifact_allowed_env_keys(manifest: dict[str, Any]) -> tuple[set[str], dict[str, str]]:
    required = set(manifest.get("required_environment", []))
    mappings = dict(manifest.get("environment_fallbacks") or {})
    fields = set((manifest.get("recipe_environment") or {}).values())
    allowed = required | set(mappings) | set(mappings.values()) | fields
    return allowed, mappings


def _artifact_environment(
    env_file: Path | None, manifest: dict[str, Any], *, overrides: dict[str, str] | None = None
) -> tuple[dict[str, str], list[str]]:
    env = models.pipeline_environment(env_file)
    allowed, mappings = _artifact_allowed_env_keys(manifest)
    explicit = _read_env_file_values(env_file, allowed)
    env.update(explicit)
    if overrides:
        override_values = {key: value for key, value in overrides.items() if key in allowed}
        explicit.update(override_values)
        env.update(override_values)
    for key, fallback in mappings.items():
        if key not in explicit and fallback in explicit and explicit[fallback]:
            env[key] = explicit[fallback]
        elif not env.get(key) and env.get(fallback):
            env[key] = env[fallback]
    # Read CORSI_MODEL_* alias candidates from env_file without expanding returned keys.
    alias_pairs = (
        ("OPENAI_API_KEY", "CORSI_MODEL_API_KEY"),
        ("OPENAI_BASE_URL", "CORSI_MODEL_BASE_URL"),
        ("MODEL_NAME", "CORSI_MODEL_NAME"),
    )
    alias_explicit = _read_env_file_values(env_file, {fallback for _, fallback in alias_pairs})
    for target, fallback in alias_pairs:
        fallback_val = alias_explicit.get(fallback)
        if target in allowed and target not in explicit and fallback_val:
            env[target] = fallback_val
    return env, sorted(allowed)


def _artifact_container(
    run_root: Path,
    runtime: Path,
    image: str,
    container: str | None = None,
    *,
    docker_images: list[str] | None = None,
    keys: tuple[str, ...] = (),
    python: str | None = None,
) -> list[str]:
    hostname = f"rsi-artifact-{hashlib.sha256(str(run_root).encode()).hexdigest()[:16]}"
    argv = [
        "docker",
        "run",
        "--rm",
        "--init",
        "--entrypoint",
        python or _image_python(image),
        "--hostname",
        hostname,
        "--workdir",
        "/rsi-platform",
        "--env",
        "PYTHONPATH=/rsi-platform",
        "--env",
        "PYTHONUTF8=1",
        "--env",
        "PYTHONUNBUFFERED=1",
        "--env",
        "CORSI_EXECUTION_MODE=container",
        "--env",
        "CORSI_ENTRY_SOURCE=lab",
        "--mount",
        docker_mount(runtime, "/rsi-platform", readonly=True),
        "--mount",
        docker_mount(run_root, "/work"),
    ]
    if container:
        argv += ["--name", container]
    if docker_images:
        argv += [
            "--mount",
            "type=bind,source=/var/run/docker.sock,target=/var/run/docker.sock",
            "--env",
            f"CORSI_DOCKER_BIND_ROOT={_artifact_docker_bind_root(run_root)}",
        ]
    for key in keys:
        argv += ["--env", key]
    return [*argv, image]


def _artifact_docker_bind_root(path: Path) -> str:
    if os.name == "nt":
        drive = path.drive
        if not re.fullmatch(r"[a-zA-Z]:", drive):
            raise LabError("ARTIFACT_DOCKER_PATH", "Docker 编译要求产物工作区位于本机盘符下")
        return f"/run/desktop/mnt/host/{drive[0].lower()}/{path.as_posix()[3:]}"
    return path.as_posix()


def _is_os_light_artifact(manifest: dict[str, Any]) -> bool:
    if manifest.get("runner") == "cannbench-product":
        return False
    return manifest.get("execution_mode") == "os_light"


def _adapt_os_light_private_artifact(recipe: dict[str, Any], python_executable: str) -> None:
    """Rewrite isolated-UID game optimizer config to OS-light directory-view + liteagent."""
    optimize = _operator_bindings(recipe).get("optimize")
    if not isinstance(optimize, dict):
        return
    if optimize.get("module") != "corsi.orchestration.operator.optimize.private_artifact":
        return
    if optimize.get("name") != "PrivateArtifactAgent":
        return
    opt_config = optimize.get("config")
    if not isinstance(opt_config, dict):
        return
    agent = opt_config.get("agent")
    if not isinstance(agent, dict) or agent.get("backend") != "jiuwenswarm_isolated":
        return
    opt_config["uid_base"] = None
    opt_config["benchmark_tools"] = []
    opt_config["session_service"] = None
    opt_config["agent"] = {
        "backend": "command",
        "command": python_executable,
        "model": str(agent.get("model") or ""),
        "env": [
            "PYTHONPATH",
            "PYTHONDONTWRITEBYTECODE",
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "MODEL_NAME",
            "CORSI_MODEL_API_KEY",
            "CORSI_MODEL_BASE_URL",
            "CORSI_MODEL_NAME",
        ],
        "args": [
            "-m",
            "corsi.adapters.worker.native_edit",
            "--backend",
            "liteagent",
            "--workspace",
            "{workspace}",
            "--prompt-file",
            "{prompt_file}",
            "--state-dir",
            "{state_dir}",
            "--seconds",
            "1800",
            "--max-tokens",
            "none",
        ],
    }


def _rewrite_os_light_python_commands(value: Any, python_executable: str) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                python_executable
                if key == "command" and item == "/opt/corsi-env/bin/python"
                else _rewrite_os_light_python_commands(item, python_executable)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_rewrite_os_light_python_commands(item, python_executable) for item in value]
    return value


def _os_light_host_recipe(
    source: Path,
    task_manifest: dict[str, Any],
    overrides: dict[str, Any],
    runtime: Path,
    run_root: Path,
    env: dict[str, str],
    *,
    merged_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    recipe = _artifact_recipe(
        source,
        task_manifest,
        overrides,
        runtime=None,
        env=env,
        operator_root=runtime,
    )
    if overrides.get("method"):
        active_manifest = _artifact_method_manifest(runtime, task_manifest, overrides["method"], recipe)
    else:
        active_manifest = merged_manifest if merged_manifest is not None else task_manifest
    for field, relative in (active_manifest.get("run_paths") or {}).items():
        if not isinstance(relative, str) or Path(relative).is_absolute() or ".." in Path(relative).parts:
            continue
        section, key = _artifact_field(recipe, field)
        section[key] = str((run_root / relative).resolve())
    python_executable = _framework_python(runtime)
    _adapt_os_light_private_artifact(recipe, python_executable)
    recipe = _rewrite_os_light_python_commands(recipe, python_executable)
    return recipe


def _artifact_pipeline(
    root: Path, run_root: Path, experiment: str, env_file: Path | None, dry_run: bool
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, str]]:
    descriptor = _read_json(_artifact_descriptor(root, experiment.removeprefix(ARTIFACT_PREFIX)))
    recipe_path = run_root / "input" / "recipe.yaml"
    running_input = _read_json(run_root / "input" / "artifact.json")
    if running_input:
        if running_input.get("experiment") != experiment:
            raise LabError("RUN_EXISTS", "运行名已绑定到另一份产物实验配置")
        descriptor = running_input
    if not isinstance(descriptor, dict):
        raise LabError("ARTIFACT_CONFIG", f"产物实验配置不存在：{experiment}")
    requested_mode = descriptor.get("execution_mode") or (descriptor.get("overrides") or {}).get("execution_mode")
    runtime, source, manifest = _artifact_template(root, descriptor["template"], execution_mode=requested_mode)
    task_manifest = manifest
    if descriptor["overrides"].get("method"):
        manifest = _artifact_method_manifest(runtime, manifest, descriptor["overrides"]["method"])
    env, keys = _artifact_environment(env_file, manifest)
    is_os_light = _is_os_light_artifact(manifest)
    run_dir = run_root / "run"
    identity = (run_dir / RECIPE_IDENTITY).is_file()
    prepared = f"runtime/{hashlib.sha256(b'recipe:prepared').hexdigest()}.json"
    steps = ("run",) if identity and (run_dir / prepared).is_file() else ("init", "run")
    commands = []
    if is_os_light:
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{runtime}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(runtime)
        )
        env["CORSI_ENTRY_SOURCE"] = "lab"
        env["CORSI_EXECUTION_MODE"] = "os_light"
        allowed_keys, _ = _artifact_allowed_env_keys(manifest)
        alias_keys = {
            "CORSI_MODEL_API_KEY",
            "CORSI_MODEL_BASE_URL",
            "CORSI_MODEL_NAME",
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "MODEL_NAME",
        }
        explicit_values = _read_env_file_values(env_file, allowed_keys | alias_keys)
        for target, fallback in (
            ("OPENAI_API_KEY", "CORSI_MODEL_API_KEY"),
            ("OPENAI_BASE_URL", "CORSI_MODEL_BASE_URL"),
            ("MODEL_NAME", "CORSI_MODEL_NAME"),
        ):
            if fallback in explicit_values and target not in explicit_values and explicit_values[fallback]:
                env[target] = explicit_values[fallback]
            elif not env.get(target) and env.get(fallback):
                env[target] = env[fallback]
        python_executable = _framework_python(runtime)
        for step in steps:
            command = "prepare" if step == "init" else "run"
            argv = [python_executable, "-m", "corsi", command, "--output", str(run_dir), "--format", "json"]
            if step == "init" and not identity:
                argv += ["--recipe", str(recipe_path)]
            if run_dir.is_dir() or step == "run":
                argv.append("--resume")
            commands.append(
                {
                    "step": step,
                    "argv": argv,
                    "container": None,
                    "host": True,
                    "execution_mode": "os_light",
                    "cwd": str(runtime),
                    "display": " ".join(_quote(item) for item in argv),
                    "log": str(run_root / "logs" / f"lab-{step}.log"),
                }
            )
        if dry_run:
            return commands, None, env
        missing = [key for key in manifest.get("required_environment", []) if not env.get(key)]
        if missing:
            raise LabError("ARTIFACT_ENV", f"缺少运行配置：{', '.join(missing)}")
        saved = (
            None
            if recipe_path.is_file() and running_input
            else {
                "recipe": _os_light_host_recipe(
                    source,
                    task_manifest,
                    descriptor["overrides"],
                    runtime,
                    run_root,
                    env,
                    merged_manifest=manifest,
                ),
                "descriptor": dict(
                    descriptor,
                    experiment=experiment,
                    scenario_label=manifest.get("title"),
                    execution_mode="os_light",
                ),
            }
        )
        return commands, saved, env
    image = manifest.get("runtime_image") or ARTIFACT_IMAGE
    docker_images = manifest.get("docker_images") or []
    for step in steps:
        container = f"rsi-artifact-{hashlib.sha256(str(run_root).encode()).hexdigest()[:16]}-{step}"
        argv = _artifact_container(
            run_root,
            runtime,
            image,
            container,
            docker_images=docker_images,
            keys=tuple(keys),
            python=manifest.get("runtime_python"),
        )
        command = "prepare" if step == "init" else "run"
        argv += ["-m", "corsi", command, "--output", "/work/run", "--format", "json"]
        if step == "init" and not identity:
            argv += ["--recipe", "/work/input/recipe.yaml"]
        if run_dir.is_dir() or step == "run":
            argv.append("--resume")
        commands.append(
            {
                "step": step,
                "argv": argv,
                "container": container,
                "display": " ".join(_quote(item) for item in argv),
                "log": str(run_root / "logs" / f"lab-{step}.log"),
            }
        )
    if dry_run:
        return commands, None, env
    missing = [key for key in manifest.get("required_environment", []) if not env.get(key)]
    if missing:
        raise LabError("ARTIFACT_ENV", f"缺少运行配置：{', '.join(missing)}")
    for required_image in [image, *docker_images]:
        if not docker_text(["image", "inspect", required_image, "--format", "{{.Id}}"]):
            raise LabError("ARTIFACT_DOCKER", f"无法访问 Docker 或缺少镜像：{required_image}")
    saved = (
        None
        if recipe_path.is_file() and running_input
        else {
            "recipe": _artifact_recipe(source, task_manifest, descriptor["overrides"], runtime, env),
            "descriptor": dict(
                descriptor,
                experiment=experiment,
                scenario_label=manifest.get("title"),
                execution_mode="container",
            ),
        }
    )
    return commands, saved, env


def start_artifact_run(root: Path, run_name: str, experiment: str, payload: dict[str, Any]) -> dict[str, Any]:
    dry_run = bool(payload.get("dry_run", True))
    if not dry_run and payload.get("confirm") is not True:
        raise LabError("CONFIRM_REQUIRED", "启动真实运行需要 confirm=true")
    run_root = run_directory(root, run_name)
    if not is_run_directory(root, run_root):
        raise LabError("ARTIFACT_RUN_PATH", "产物运行目录超出工作区")
    configured = _read_json(_artifact_descriptor(root, experiment.removeprefix(ARTIFACT_PREFIX)))
    frozen = _read_json(run_root / "input" / "artifact.json")
    if isinstance(frozen, dict) and frozen.get("runner") == "cannbench-product":
        if frozen.get("experiment") != experiment:
            raise LabError("RUN_EXISTS", "运行名已绑定到另一份产物实验配置")
        if not payload.get("resume") and configured:
            if any(configured.get(key) != frozen.get(key) for key in ("template", "overrides")):
                raise LabError("RUN_EXISTS", "运行配置已变化，请使用新的运行名")
        configured = frozen
    if isinstance(configured, dict):
        runtime, _, manifest = _artifact_template(
            root, configured["template"], execution_mode=configured.get("execution_mode")
        )
        if manifest.get("runner") == "cannbench-product":
            return _cannbench_runner().start(
                sys.modules[__name__],
                root,
                runtime,
                run_root,
                run_name,
                experiment,
                configured,
                manifest,
                payload,
            )
    env_file = models.artifact_environment(root, payload, manifest) if isinstance(configured, dict) else None
    env_file = env_file or resolve_env_file(root, payload)
    if not dry_run and not payload.get("resume") and isinstance(configured, dict):
        example_id = configured["template"].removeprefix(ARTIFACT_PREFIX)
        entry = _official_cases(_example_source(root)).get("examples", {}).get(example_id) or {}
        if entry.get("execution_modes"):
            probes = example_preflight(
                root, example_id, configured.get("execution_mode"), entry=entry, env_file=env_file
            )
            if not probes["runnable"]:
                raise LabError("EXAMPLE_NOT_READY", "；".join(_example_issues(probes)))
    commands, saved, env = _artifact_pipeline(root, run_root, experiment, env_file, dry_run)
    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "run_name": run_name,
            "run_root": str(run_root),
            "experiment": experiment,
            "commands": commands,
        }
    with _JOBS_LOCK:
        jobs = read_jobs(root)
        previous = jobs["jobs"].get(run_name) or {}
        if previous.get("status") in ("running", "stopping"):
            observed = execution_state(root, run_name, previous)
            if observed.get("status") in ("running", "stopping", "unknown"):
                raise LabError("RUN_BUSY", f"运行 {run_name} 仍在执行中或状态未确认")
        if previous.get("status") == "completed":
            raise LabError("RUN_EXISTS", "运行已完成，新实验请使用新的运行名")
        if saved and (run_root / "run").exists():
            raise LabError("RUN_EXISTS", "已有不同运行，请使用新的运行名")
        if saved:
            recipe_path = run_root / "input" / "recipe.yaml"
            recipe_path.parent.mkdir(parents=True, exist_ok=True)
            recipe_path.write_text(
                _yaml_module().safe_dump(saved["recipe"], allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
            _write_json(run_root / "input" / "artifact.json", saved["descriptor"])
        is_os_light = bool(commands) and all(item.get("execution_mode") == "os_light" for item in commands)
        job = {
            "run_name": run_name,
            "run_root": str(run_root),
            "experiment": experiment,
            "kind": "artifact",
            "host": is_os_light,
            "execution_mode": "os_light" if is_os_light else "container",
            "env_file": str(env_file) if env_file else None,
            "status": "running",
            "current_step": commands[0]["step"],
            "started_at": now_iso(),
            "steps": [item["step"] for item in commands],
            "logs": {item["step"]: item["log"] for item in commands},
            "containers": {} if is_os_light else {item["step"]: item["container"] for item in commands},
        }
        jobs["jobs"][run_name] = job
        save_jobs(root, jobs)
    launch_pipeline(root, run_name, commands, env)
    return {"success": True, "dry_run": False, "job": job, "commands": commands}


def export_artifact(root: Path, raw_name: str) -> dict[str, Any]:
    name = _safe_name(raw_name, "运行名")
    run_root = run_directory(root, name)
    if not is_run_directory(root, run_root):
        raise LabError("ARTIFACT_RUN_PATH", "产物运行目录超出工作区")
    descriptor = _read_json(run_root / "input" / "artifact.json")
    if not isinstance(descriptor, dict):
        raise LabError("ARTIFACT_RUN", "该运行没有已记录的产物配置")
    if descriptor.get("runner") == "cannbench-product":
        runtime, _, _ = _artifact_template(root, descriptor["template"])
        return _cannbench_runner().export(sys.modules[__name__], runtime, run_root, name, descriptor)
    result = _read_json(run_root / "result.json") or {}
    selected = result.get("selected_version")
    if not selected or not re.fullmatch(r"[a-f0-9]{64}", selected):
        raise LabError("ARTIFACT_NOT_READY", "运行还没有选中版本可导出")
    runtime, _, manifest = _artifact_template(root, descriptor["template"])
    target = run_root / "exports" / f"{name}-{selected[:12]}.zip"
    target.parent.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).with_name("rsi_lab_snapshot_export.py")
    if _is_os_light_artifact(manifest):
        export_env = dict(os.environ)
        existing_pythonpath = export_env.get("PYTHONPATH")
        export_env["PYTHONPATH"] = (
            f"{runtime}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(runtime)
        )
        exported = subprocess.run(
            [_framework_python(runtime), str(script), str(run_root / "run"), selected, str(target)],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            env=export_env,
            check=False,
        )
    else:
        image = manifest.get("runtime_image") or ARTIFACT_IMAGE
        argv = _artifact_container(run_root, runtime, image, python=manifest.get("runtime_python"))
        argv[-1:-1] = ["--network", "none", "--mount", docker_mount(script, "/rsi-export.py", readonly=True)]
        exported = subprocess.run(
            [
                *argv,
                "/rsi-export.py",
                "/work/run",
                selected,
                (PurePosixPath("/work") / target.relative_to(run_root).as_posix()).as_posix(),
            ],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    if exported.returncode:
        raise LabError("ARTIFACT_EXPORT", f"快照导出失败：{exported.stderr.strip()[-500:]}")
    return {"success": True, "path": str(target), "selected_version": selected}


CATALOG_TTL = 60.0
_CATALOG_LOCK = threading.Lock()
_CATALOG_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CATALOG_LOADING: dict[str, threading.Event] = {}
_CATALOG_VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def build_catalog(root: Path, *, force: bool = False) -> dict[str, Any]:
    """Serve cached directory metadata; revalidate at most once per root in background.

    Launch-time validation remains authoritative. Settings and credentials are
    attached by the API after this cache, and must never be persisted here.
    """
    root = root.resolve()
    key = str(root)
    cache_file = lab_state_dir(root) / "catalog-cache.json"
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(key)
        if cached is None:
            disk = _read_json(cache_file) or {}
            if not isinstance(disk, dict):
                disk = {}
            matches_checkout = disk.get("version") == _CATALOG_VERSION and disk.get("root") == key
            catalog = disk.get("catalog")
            saved_at = disk.get("saved_at")
            if matches_checkout and isinstance(catalog, dict) and type(saved_at) in (int, float):
                age = max(0, time.time() - saved_at)
                cached = (time.monotonic() - age, catalog)
                _CATALOG_CACHE[key] = cached
        event = _CATALOG_LOADING.get(key)
        fresh = cached is not None and time.monotonic() - cached[0] < CATALOG_TTL
        if cached is not None and not force:
            response = deepcopy(cached[1])
            response["catalog_cached"] = True
            response["catalog_refreshing"] = not fresh or event is not None
            if fresh or event is not None:
                return response
        else:
            response = None
        owner = event is None
        if owner:
            event = threading.Event()
            _CATALOG_LOADING[key] = event

    def refresh():
        try:
            value = _build_catalog(root)
            # Publish memory only after a successful complete build; old cache
            # survives failed refreshes and plugin restarts.
            _write_json(cache_file, dict(version=_CATALOG_VERSION, root=key, saved_at=time.time(), catalog=value))
            with _CATALOG_LOCK:
                _CATALOG_CACHE[key] = (time.monotonic(), value)
        finally:
            with _CATALOG_LOCK:
                _CATALOG_LOADING.pop(key, None)
                event.set()

    if response is not None:

        def background():
            try:
                refresh()
            except Exception:
                # Keep the last successful directory; explicit refresh reports errors.
                logging.getLogger(__name__).debug("Background catalog refresh failed", exc_info=True)

        threading.Thread(target=background, name="rsi-catalog-refresh", daemon=True).start()
        return response
    if owner:
        refresh()
    else:
        if not event.wait(90):
            raise LabError("CATALOG_TIMEOUT", "模板目录刷新超时，请重试")
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(key)
        if cached is None:
            raise LabError("CATALOG_UNAVAILABLE", "模板目录刷新失败，请重试")
        return deepcopy(cached[1])


def _build_catalog(root: Path) -> dict[str, Any]:
    """Collect everything the lab UI needs to populate its selectors."""
    # These readers are independent; Docker health must not serialize template reads.
    readers = dict(
        artifacts=list_artifact_templates,
        models=list_model_templates,
        scenarios=list_scenarios,
        health=platform_health,
        experiments=list_experiments,
        operators=list_operators,
        recipes=list_recipes,
        methods=list_method_templates,
        recent=list_recent_templates,
    )
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="rsi-catalog") as pool:
        tasks = {key: pool.submit(reader, root) for key, reader in readers.items()}
        loaded = {key: task.result() for key, task in tasks.items()}
    artifacts, artifact_warnings = loaded["artifacts"]
    model_entries, model_warnings = loaded.get("models") or ([], [])
    scenarios = {row["id"]: row for row in loaded["scenarios"]}
    for row in artifacts + model_entries:
        scenario = scenarios.setdefault(row["benchmark"], {"id": row["benchmark"], "entries": []})
        scenario.update(title=row["scenario_label"], has_recipe=True, optimization_objects=row["optimization_objects"])
    return {
        "success": True,
        "platform_root": str(root),
        "health": loaded["health"],
        "experiments": loaded["experiments"] + artifacts + model_entries,
        "artifact_warnings": artifact_warnings,
        "model_warnings": model_warnings,
        "operators": loaded["operators"],
        "stages": [{"stage": stage, "label": STAGE_LABELS[stage]} for stage in STAGES],
        "scenarios": list(scenarios.values()),
        "recipes": loaded["recipes"],
        "method_templates": loaded["methods"],
        "recent_templates": loaded["recent"],
        "yaml_editor": True,
        "scope_control": _has_scope_query(root),
        "scale_defaults": {"max_attempts": 3, "full_pool_benchmarks": list(FULL_POOL_BENCHMARKS)},
    }


def list_recent_templates(root: Path) -> list[str]:
    jobs = read_jobs(root)["jobs"]
    ordered = sorted(
        (job for job in jobs.values() if isinstance(job, dict) and job.get("experiment")),
        key=lambda job: str(job.get("started_at") or ""),
        reverse=True,
    )
    return list(dict.fromkeys(str(job["experiment"]).replace("\\", "/") for job in ordered))


METHOD_DESCRIPTIONS = {
    "gepa": "适合问答、检索或代码生成等有逐题反馈的任务。通过反思与"
    " Pareto 候选选择优化系统提示词，按评测调用预算停止。",
    "opro": "适合能够重复打分的问答、推理或代码生成任务。利用候选提示词的历史成绩，批量搜索更好的系统提示词。",
    "ace": "适合反复遇到类似失败模式的问答、推理或工具任务。把成功策略和失败教训积累到系统提示词中的经验手册。",
    "ahe": "适合工具调用、代码等 Agent 任务。优化 Harness 的运行流程、工具、配置和提示词，需要场景开放这些资源供编辑。",
}


def list_method_templates(root: Path) -> list[dict[str, Any]]:
    presets = {}
    corsi_dir = _corsi_root(root)
    for key in METHOD_DESCRIPTIONS:
        path = corsi_dir / "algorithm" / key / "recipe.yaml"
        if path.is_file():
            preset, _parser = load_mapping(path)
            presets[key] = preset
    fixed_by_method = {}
    if presets:
        try:
            fixed_by_method = framework_json(
                root,
                """
import json, sys
from corsi.orchestration.assembly import operator_slots
print(json.dumps({key: operator_slots(use)[1] for key, use in json.load(sys.stdin).items()}))
""",
                payload={key: preset["orchestrator"]["use"] for key, preset in presets.items()},
            )
        except LabError:
            pass
    templates = []
    for key, preset in presets.items():
        bindings = {**_operator_bindings(preset), **fixed_by_method.get(key, {})}
        templates.append(
            dict(
                id=key,
                label=key.upper(),
                description=METHOD_DESCRIPTIONS[key],
                scope_limit=preset.get("scope_limit"),
                operators={stage: _describe_operator(binding) for stage, binding in bindings.items()},
                fixed_operator_stages=list(fixed_by_method.get(key, {})),
            )
        )
    for method in ("artifact_single", "artifact_group"):
        if not (root / f"corsi/orchestration/artifact_methods/{method}.yaml").is_file():
            continue
        preset = artifact_method(root, method)
        bindings = _operator_bindings(preset)
        operator_configs = {stage: binding.get("config", {}) for stage, binding in bindings.items()}
        templates.append(
            dict(
                id=method,
                label=preset["label"],
                description=preset["description"],
                optimization_objects=list(dict.fromkeys([*preset["optimization_objects"], "harness"])),
                orchestrator_config=preset["orchestrator"]["config"],
                operator_configs=operator_configs,
                operator_choices=_artifact_operator_options(root, preset),
                operators={stage: _describe_operator(binding) for stage, binding in bindings.items()},
            )
        )
    templates.append(_cannbench_runner().parallel_method())
    return templates


def local_runs_dir(root: Path) -> Path:
    """Return the platform's run workspace directory."""
    return models.storage.run_parent(root)


def run_directory(root: Path, name: str) -> Path:
    return models.storage.run_directory(root, name)


def _run_parents(root: Path) -> tuple[Path, ...]:
    primary = local_runs_dir(root)
    if root.resolve() == models.storage.official_workspace():
        legacy = root / "local_runs"
        return (primary,) if primary == legacy else (primary, legacy)
    try:
        legacy = models.storage.legacy_host_archive(root)
    except ValueError:
        return (primary,)
    if legacy != primary and legacy.exists() and not legacy.is_symlink():
        return (primary, legacy)
    return (primary,)


def is_run_directory(root: Path, path: Path) -> bool:
    return any(path.resolve().parent == folder.resolve() for folder in _run_parents(root))


def _run_folders(root: Path):
    parents = _run_parents(root)
    for folder in parents:
        if not folder.is_dir() or folder.is_symlink():
            continue
        for child in folder.iterdir():
            if child.name.startswith(".") or not child.is_dir():
                continue
            if child.is_symlink():
                continue
            if folder == parents[0] or not (parents[0] / child.name).exists():
                yield child


def lab_state_dir(root: Path) -> Path:
    """Return the lab's own state directory inside the run workspace."""
    return root / "local_runs" / LAB_STATE_DIR


# ---------------------------------------------------------------------------
# 容器型运行：run 目录落在 docker volume 里，宿主机看不到
# ---------------------------------------------------------------------------

CONTAINER_PREFIX = "corsi-"
CONTAINER_WORK_PATH = "/work"
CONTAINER_RUNS_PATH = "/work/runs"
CONTAINER_SYNC_TTL = 5.0
RECIPE_IDENTITY = f"runtime/{hashlib.sha256(b'recipe:identity').hexdigest()}.json"
CONTAINER_COPY_ENTRIES = (
    "archive.jsonl",
    "runtime",
    "logs",
    "evaluations",
    "usage",
    "observability",
    "run-format.json",
)
MIRROR_META_NAME = ".mirror.json"
_CONTAINER_CACHE: dict[str, float] = {}
_CONTAINER_LOCK = threading.Lock()


def container_mirror_root(root: Path) -> Path:
    """Return where container run directories are mirrored for reading."""
    return lab_state_dir(root) / "containers"


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _count_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    total = 0
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                total += chunk.count(b"\n")
    except OSError:
        return 0
    return total


def _read_mirror_meta(mirror: Path) -> dict[str, Any]:
    payload = _read_json(mirror / MIRROR_META_NAME)
    return payload if isinstance(payload, dict) else {}


def _write_mirror_meta(mirror: Path, payload: dict[str, Any]) -> None:
    archive = mirror / "run" / "archive.jsonl"
    meta = dict(payload)
    meta["archive_bytes"] = archive.stat().st_size if archive.is_file() else 0
    meta["archive_lines"] = _count_lines(archive)
    meta["refreshed_at"] = now_iso()
    try:
        _write_json(mirror / MIRROR_META_NAME, meta)
    except OSError:
        pass


def _docker_bin() -> str | None:
    docker = shutil.which("docker")
    return str(Path(docker).absolute()) if docker else None


def docker_text(args: list[str], timeout: int = 30) -> str | None:
    """Run docker and return stdout, or ``None`` when the call fails."""
    docker = _docker_bin()
    if docker is None:
        return None
    try:
        done = subprocess.run(
            [docker, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout


# Legacy internal entry used by previously archived behavior tests.
_docker_text = docker_text


def _docker_bytes(args: list[str], timeout: int = 120) -> bytes | None:
    """Run docker and return raw stdout bytes (used for tar streams)."""
    docker = _docker_bin()
    if docker is None:
        return None
    try:
        done = subprocess.run([docker, *args], capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 and not done.stdout:
        return None
    return done.stdout


def _volume_reader_image() -> str | None:
    """Pick an image that can read a volume with ``sh`` (only needs tar)."""
    now = time.monotonic()
    with _CONTAINER_LOCK:
        cached = _READER_IMAGE_CACHE.get("reader")
    if cached is not None and now - cached[0] < VOLUME_CACHE_TTL:
        return cached[1]
    chosen: str | None = None
    for candidate in (
        *(item for item in (DEFAULT_IMAGE,) if item),
        "corsi-cannbench-product:local",
        "corsi-agentic-runtime:local",
    ):
        if docker_text(["image", "inspect", candidate, "--format", "{{.Id}}"], timeout=20):
            chosen = candidate
            break
    if chosen is None:
        listing = docker_text(["images", "--format", "{{.Repository}}:{{.Tag}}"], timeout=30) or ""
        for line in listing.splitlines():
            name = line.strip()
            if name.startswith(CONTAINER_PREFIX) and ":<none>" not in name:
                chosen = name
                break
    with _CONTAINER_LOCK:
        _READER_IMAGE_CACHE["reader"] = (time.monotonic(), chosen)
    return chosen


_STOPPED_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_VOLUME_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
VOLUME_CACHE_TTL = 60.0
_READER_IMAGE_CACHE: dict[str, tuple[float, str | None]] = {}
RUNNING_CACHE_TTL = 2.0
STOPPED_CACHE_TTL = 180.0


def _inspect_containers(names: list[str]) -> list[dict[str, Any]]:
    """Return raw ``docker inspect`` objects for ``names``, in batches."""
    items: list[dict[str, Any]] = []
    for offset in range(0, len(names), 40):
        batch = names[offset:offset + 40]
        payload = docker_text(["inspect", *batch], timeout=60)
        if not payload:
            continue
        try:
            parsed = json.loads(payload)
        except ValueError:
            continue
        if isinstance(parsed, list):
            items.extend(item for item in parsed if isinstance(item, dict))
    return items


def _describe_container(item: dict[str, Any]) -> dict[str, Any] | None:
    """Turn one ``docker inspect`` payload into the fields the lab needs."""
    name = str(item.get("Name") or "").lstrip("/")
    if not name:
        return None
    state = item.get("State") or {}
    status = str(state.get("Status") or "")
    config = item.get("Config") or {}
    volume = ""
    work_source = ""
    for mount in item.get("Mounts") or []:
        if not isinstance(mount, dict):
            continue
        if str(mount.get("Destination") or "") != CONTAINER_WORK_PATH:
            continue
        work_source = str(mount.get("Source") or "")
        volume = str(mount.get("Name") or "") or work_source
    if not work_source:
        return None
    command = config.get("Cmd") if isinstance(config.get("Cmd"), list) else []
    tokens = [str(token) for token in command]
    options: dict[str, str] = {}
    for index, token in enumerate(tokens):
        if token.startswith("--") and index + 1 < len(tokens):
            options[token] = tokens[index + 1]
    prefix_len = len(CONTAINER_PREFIX)
    run_dir = options.get("--output") or options.get("--run-dir") or f"{CONTAINER_RUNS_PATH}/{name[prefix_len:]}"
    return {
        "container": name,
        "image": str(config.get("Image") or ""),
        "resume_entry": _framework_run_entry(item),
        "state": status,
        "running": status == "running",
        "volume": volume,
        "work_source": work_source,
        "run_dir": run_dir,
        "run_name": run_dir.rstrip("/").split("/")[-1] or name,
        "operator": options.get("--operator", ""),
        "method": options.get("--method", ""),
        "model": options.get("--model", ""),
        "max_attempts": _int_or_none(options.get("--max-attempts")),
        "started_ts": iso_to_ts(state.get("StartedAt")) or iso_to_ts(item.get("Created")),
        "finished_ts": iso_to_ts(state.get("FinishedAt")),
    }


_PS_CACHE: dict[str, tuple[float, str]] = {}
PS_CACHE_TTL = 12.0


def _ps_listing() -> str:
    """Cached `docker ps -a` listing (name, state, created) shared by all callers."""
    now = time.monotonic()
    cached = _PS_CACHE.get("ps")
    if cached and now - cached[0] < PS_CACHE_TTL:
        return cached[1]
    listing = docker_text(["ps", "-a", "--format", "{{.Names}}\t{{.State}}\t{{.CreatedAt}}"]) or ""
    _PS_CACHE["ps"] = (time.monotonic(), listing)
    return listing


def list_containers(recent_days: float = 1.0, include_stopped: bool = True) -> list[dict[str, Any]]:
    """Describe local containers that keep their run workspace in ``/work``.

    Only containers that mount a work directory are returned. Running ones are
    probed on every call (cheap, always current); finished ones are cached for a
    minute because inspecting every historical container costs seconds.
    """
    # One listing gives names, states and creation time: two separate `docker ps`
    # calls cost ~4s on Docker Desktop, one call ~2s (and `docker ps` alone ~0.3s).
    if include_stopped:
        listing = _ps_listing()
    else:
        listing = docker_text(["ps", "--format", "{{.Names}}\t{{.State}}\t{{.CreatedAt}}"]) or ""
    states: dict[str, str] = {}
    created: dict[str, str] = {}
    for line in listing.splitlines():
        parts = line.split("\t")
        name = (parts[0] or "").strip()
        if not name.startswith(CONTAINER_PREFIX):
            continue
        states[name] = (parts[1] if len(parts) > 1 else "").strip()
        created[name] = (parts[2] if len(parts) > 2 else "").strip()
    running_names = [name for name, state in states.items() if state == "running"]
    containers: list[dict[str, Any]] = []
    for item in _inspect_containers(running_names):
        described = _describe_container(item)
        if described is not None:
            containers.append(described)
    if not include_stopped:
        return containers
    key = f"{recent_days}"
    now = time.monotonic()
    with _CONTAINER_LOCK:
        cached = _STOPPED_CACHE.get(key)
    if cached is not None and now - cached[0] < STOPPED_CACHE_TTL:
        stopped = list(cached[1])
    else:
        running_set = set(running_names)
        cutoff_date = ""
        if recent_days:
            cutoff_date = time.strftime("%Y-%m-%d", time.localtime(time.time() - recent_days * 86400))
        stopped_names = [
            name
            for name, stamp in created.items()
            if name not in running_set and (not cutoff_date or stamp[:10] >= cutoff_date)
        ]
        cutoff = time.time() - recent_days * 86400 if recent_days else 0.0
        stopped = []
        for item in _inspect_containers(stopped_names):
            described = _describe_container(item)
            if described is None:
                continue
            if cutoff and (described.get("started_ts") or 0) < cutoff:
                continue
            stopped.append(described)
        with _CONTAINER_LOCK:
            _STOPPED_CACHE[key] = (time.monotonic(), stopped)
    known = {item["container"] for item in containers}
    containers.extend(item for item in stopped if item["container"] not in known)
    return containers


def _extract_tar(payload: bytes, target: Path) -> int:
    """Extract a tar stream into ``target`` while refusing unsafe members."""
    import io
    import tarfile

    if not payload:
        return 0
    target.mkdir(parents=True, exist_ok=True)
    written = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
            for member in archive.getmembers():
                relative = Path(member.name)
                if relative.is_absolute() or ".." in relative.parts:
                    continue
                destination = target / relative
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                stream = archive.extractfile(member)
                if stream is None:
                    continue
                data = stream.read()
                destination.write_bytes(data)
                written += len(data)
    except (tarfile.TarError, OSError, ValueError):
        return written
    return written


def _copy_native_usage(container: dict[str, Any], target: Path) -> None:
    """Copy only small, immutable usage artifacts, not complete worker workspaces."""
    for event in records.events(target):
        for reference in event.get("artifacts") or []:
            relative = reference.get("path", "")
            if not relative.endswith("/native-usage.json"):
                continue
            destination = target / relative
            if Path(relative).is_absolute() or not destination.resolve().is_relative_to(target.resolve()):
                continue
            if destination.is_file() and hashlib.sha256(destination.read_bytes()).hexdigest() == reference.get(
                "sha256"
            ):
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                subprocess.run(
                    [
                        _docker_bin(),
                        "cp",
                        f"{container['container']}:{container['run_dir'].rstrip('/')}/{relative}",
                        str(destination),
                    ],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass  # The reader reports missing usage without hiding formal results.


def _summary_copy_program():
    # A long-lived Gateway can retain the previous module after deployment.
    # Resolve the function by name in current source, never by stale co_firstlineno.
    source = Path(records.__file__).read_text(encoding="utf-8")
    node = next(
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.FunctionDef) and node.name == "summary_runtime_key"
    )
    predicate = ast.get_source_segment(source, node)
    return (
        "import sys,json,tarfile\nfrom pathlib import Path\n"
        + predicate
        + "\n"
        + r"""
r = Path(sys.argv[1])
selected = None
names = {'archive.jsonl', 'run-format.json', 'logs/native-usage.json', 'logs/runtime.log'}
for line in (r/'archive.jsonl').open():
 try:
  row=json.loads(line)['event']; key=(row.get('metadata') or {}).get('key','')
  if row['kind']=='snapshot_recorded' and selected is None:
   selected=(row.get('snapshot') or {}).get('snapshot_id')
  if row['kind']=='version_promoted':
   selected=(row.get('snapshot') or {}).get('snapshot_id') or selected
  if row['kind']=='runtime_recorded' and (key=='run:finished' or key.endswith('-group:finished')
      or (key.startswith('evolution-round:') and key.endswith(':commit'))):
   for a in row.get('artifacts',[]):
    p=r/a.get('path','')
    if p.is_file() and p.resolve().is_relative_to(r.resolve()):
     v=json.loads(p.read_bytes())
     selected=(v.get('selected_version') or v.get('selected') or v.get('snapshot_id') or selected)
  if (row['kind']=='usage_recorded' or row['kind']=='runtime_recorded' and summary_runtime_key(key)
      or row['kind']=='checkpoint_imported'
      and row.get('metadata',{}).get('method')=='tree_exploration'):
   names.update(a['path'] for a in row.get('artifacts',[]) if a.get('path'))
  names.update(a['path'] for a in row.get('artifacts',[])
               if a.get('path','').endswith('/native-usage.json'))
 except (ValueError,KeyError,TypeError): pass
names.update(str(p.relative_to(r)) for p in (r/'observability').glob('*.jsonl'))
if selected and all(c in '0123456789abcdef' for c in selected):
 manifests=[]
 for p in (r/'game-rollouts'/selected).glob('*/manifest.json'):
  try:
   v=json.loads(p.read_bytes())
   if v.get('snapshot_id')==selected and v.get('complete') is True:
    manifests.append((p,v))
  except (OSError,ValueError): pass
 if manifests:
  latest,value=max(manifests,key=lambda pair:(pair[1].get('purpose')=='showcase',pair[0].stat().st_mtime_ns))
  replay='replay.json.gz' if value.get('schema_version')==2 else 'replay.html'
  names.update(str((latest.parent/n).relative_to(r)) for n in ('manifest.json',replay))
with tarfile.open(fileobj=sys.stdout.buffer,mode='w|') as out:
 for name in sorted(names):
  p=r/name
  if (not Path(name).is_absolute() and '..' not in Path(name).parts
      and p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(r.resolve())):
   out.add(p,arcname=name,recursive=False)
"""
    )


_CHECKPOINT_COPY_PROGRAM = r"""
import sys, tarfile
from pathlib import Path

root = Path(sys.argv[1]).resolve()
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
    for entry in sys.argv[2:]:
        path = root / entry
        if path.exists() and not path.is_symlink() and path.resolve().is_relative_to(root):
            archive.add(path, arcname=entry)
"""


def _copy_container_run(container: dict[str, Any], target: Path, *, entries=None) -> dict[str, Any]:
    """Mirror one container run directory into ``target`` (no host bind mount needed)."""
    docker = _docker_bin()
    if docker is None:
        return {"success": False, "error": "docker-not-found"}
    run_dir = str(container.get("run_dir") or "").rstrip("/")
    if not run_dir:
        return {"success": False, "error": "run-dir-unknown"}
    full = entries is not None
    program = _CHECKPOINT_COPY_PROGRAM if full else _summary_copy_program()
    arguments = [run_dir, *(entries or ())]
    command = None
    volume = container.get("volume")
    if container.get("running"):
        command = [docker, "exec", str(container["container"]), "python", "-c", program, *arguments]
    elif volume and (not full or not Path(volume).is_absolute()):
        command = [
            docker,
            "run",
            "--rm",
            "--network",
            "none",
            "--memory",
            "256m",
            "--cpus",
            "1",
            "--mount",
            f"type=volume,source={volume},target={container.get('volume_target', '/work')},readonly",
            "--entrypoint",
            "python",
            container.get("image") or _volume_reader_image(),
            "-c",
            program,
            *arguments,
        ]
    if command is not None:
        try:
            done = subprocess.run(command, capture_output=True, timeout=180 if full else 45, check=False)
        except (OSError, subprocess.SubprocessError) as error:
            return {"success": False, "error": str(error)}
        written = _extract_tar(done.stdout, target) if done.returncode == 0 else 0
        if written and (target / "archive.jsonl").is_file():
            if not full:
                _copy_native_usage(container, target)
            return {"success": True, "bytes": written, "mode": "checkpoint" if full else "summary"}
        copy_kind = "Checkpoint" if full else "Summary"
        return {"success": False, "error": f"{copy_kind} archive synchronization failed"}
    entries = CONTAINER_COPY_ENTRIES if entries is None else entries
    target.mkdir(parents=True, exist_ok=True)
    copied = 0
    errors: list[str] = []
    for entry in entries:
        source = f"{str(container['container'])}:{run_dir}/{entry}"
        destination = target / entry
        if entry in ("archive.jsonl", "run-format.json"):
            destination.parent.mkdir(parents=True, exist_ok=True)
            arguments = [docker, "cp", source, str(destination)]
        else:
            destination.mkdir(parents=True, exist_ok=True)
            arguments = [docker, "cp", f"{source}/.", str(destination)]
        try:
            done = subprocess.run(
                arguments,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            errors.append(str(error))
            continue
        if done.returncode == 0:
            copied += 1
        else:
            errors.append((done.stderr or "").strip()[:160])
    if copied and (target / "archive.jsonl").is_file():
        if not full:
            _copy_native_usage(container, target)
        return {"success": True, "bytes": 0, "mode": "cp", "entries": copied}
    return {"success": False, "error": (errors[0] if errors else "docker-cp-failed")}


_RUN_SYNC_LOCKS = {}
_RUN_SYNC_GUARD = threading.Lock()


def _run_sync_lock(key):
    with _RUN_SYNC_GUARD:
        return _RUN_SYNC_LOCKS.setdefault(key, threading.RLock())


def _container_revision(container):
    if not container.get("running"):
        return None
    program = (
        "from pathlib import Path;import json,sys;r=Path(sys.argv[1]);"
        "ps=[r/'archive.jsonl',r/'logs/native-usage.json',*sorted((r/'observability').glob('*.jsonl'))];"
        "print(json.dumps([(str(p.relative_to(r)),p.stat().st"
        "_size,p.stat().st_mtime_ns) for p in ps if p.is_file()]))"
    )
    return docker_text(["exec", container["container"], "python", "-c", program, container["run_dir"]], timeout=5)


def sync_container_run(root: Path, container: dict[str, Any], force: bool = False) -> dict[str, Any]:
    run_name = str(container.get("run_name") or "")
    if not SAFE_NAME_RE.fullmatch(run_name):
        return dict(success=False, error="Invalid container run name")
    mirror = container_mirror_root(root) / run_name
    key = str(mirror)
    container = dict(container)
    inspected = _inspect_containers([container["container"]]) if container.get("container") else []
    item = inspected[0] if inspected else {}
    state = item.get("State") or {}
    if state:
        container["running"] = bool(state.get("Running"))
        container["image"] = item.get("Image") or container.get("image")
        for mount in item.get("Mounts") or []:
            if mount.get("Type") != "volume":
                continue
            prefix = mount["Destination"].rstrip("/") + "/"
            if str(container.get("run_dir", "")).startswith(prefix):
                container.update(volume=mount["Name"], volume_target=mount["Destination"])
                break
    stopped_identity = state.get("FinishedAt") if state and not state.get("Running") else None
    revision = _container_revision(container) if container.get("run_dir") else None
    with _run_sync_lock(key):
        meta = _read_mirror_meta(mirror)
        valid_summary = meta.get("summary_version") == 1 and not meta.get("sync_error")
        if not force and valid_summary and (mirror / "run/archive.jsonl").is_file():
            if revision and meta.get("remote_revision") == revision:
                return dict(success=True, cached=True, **meta)
            if stopped_identity and meta.get("stopped_identity") == stopped_identity:
                return dict(success=True, cached=True, **meta)
        last = _CONTAINER_CACHE.get(key)
        if not force and last is not None and time.monotonic() - last < CONTAINER_SYNC_TTL:
            return dict(success=not meta.get("sync_error"), cached=True, **meta)
        mirror.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".sync-", dir=mirror) as temporary:
            staging = Path(temporary) / "run"
            outcome = _copy_container_run(container, staging)
            if outcome.get("success") and (staging / "archive.jsonl").is_file():
                checked = _read_archive(staging)
                if checked.get("error") or checked["usage"].get("errors"):
                    outcome = dict(
                        success=False,
                        error=checked.get("error") or "; ".join(checked["usage"]["errors"]),
                    )
                else:
                    target, previous = mirror / "run", mirror / ".previous"
                    if previous.exists():
                        shutil.rmtree(previous)
                    if target.exists():
                        target.rename(previous)
                    staging.rename(target)
                    if previous.exists():
                        shutil.rmtree(previous)
                    _write_mirror_meta(
                        mirror,
                        dict(
                            source="container",
                            volume=container.get("volume"),
                            run_name=run_name,
                            mode=outcome.get("mode"),
                            stopped_identity=stopped_identity,
                            summary_version=1,
                            remote_revision=revision,
                            sync_error=None,
                        ),
                    )
            else:
                outcome = dict(success=False, error=outcome.get("error") or "Archive not synchronized")
            if not outcome.get("success"):
                _write_json(
                    mirror / MIRROR_META_NAME,
                    dict(meta, sync_error=outcome.get("error"), attempted_at=now_iso()),
                )
        _CONTAINER_CACHE[key] = time.monotonic()
        return dict(outcome, mirror=str(mirror), cached=False)


def _mirror_descriptor(name: str) -> dict[str, Any]:
    return {
        "container": f"{CONTAINER_PREFIX}{name}",
        "run_name": name,
        "running": False,
        "state": "mirror",
        "volume": f"{CONTAINER_PREFIX}{name}-runs",
        "operator": None,
        "method": None,
        "max_attempts": None,
        "started_ts": 0.0,
        "mirror_only": True,
    }


def _mirror_descriptors(root: Path) -> list[dict[str, Any]]:
    base = container_mirror_root(root)
    if not base.is_dir():
        return []
    return [_mirror_descriptor(child.name) for child in sorted(base.iterdir()) if (child / "run").is_dir()]


def list_run_volumes() -> list[dict[str, Any]]:
    """Every ``corsi-<run>-runs`` volume: one container experiment each."""
    now = time.monotonic()
    with _CONTAINER_LOCK:
        cached = _VOLUME_CACHE.get("volumes")
    if cached is not None and now - cached[0] < VOLUME_CACHE_TTL:
        return list(cached[1])
    listing = docker_text(["volume", "ls", "-q"], timeout=30) or ""
    names = [
        line.strip()
        for line in listing.splitlines()
        if line.strip().startswith(CONTAINER_PREFIX) and line.strip().endswith("-runs")
    ]
    created: dict[str, str] = {}
    if names:
        payload = docker_text(["volume", "inspect", *names, "--format", "{{.Name}}|{{.CreatedAt}}"], timeout=90) or ""
        for line in payload.splitlines():
            name, _, stamp = line.partition("|")
            if name.strip():
                created[name.strip()] = stamp.strip()
    items: list[dict[str, Any]] = []
    for name in names:
        run_name = name[len(CONTAINER_PREFIX):-len("-runs")]
        if not run_name:
            continue
        items.append(
            {
                "volume": name,
                "run_name": run_name,
                "created_at": created.get(name),
                "created_ts": iso_to_ts(created.get(name)) or 0.0,
            }
        )
    with _CONTAINER_LOCK:
        _VOLUME_CACHE["volumes"] = (time.monotonic(), items)
    return list(items)


def _volume_descriptors(root: Path, known_runs: set[str], known_containers: set[str]) -> list[dict[str, Any]]:
    """Container runs we only know through their docker volume (container may be gone)."""
    if _is_standalone_workspace(root):
        return []
    items: list[dict[str, Any]] = []
    for item in list_run_volumes():
        run_name = str(item["run_name"])
        container = f"{CONTAINER_PREFIX}{run_name}"
        if run_name in known_runs or container in known_containers:
            continue
        items.append(
            {
                "container": container,
                "run_name": run_name,
                "running": False,
                "state": "volume",
                "volume": item["volume"],
                "operator": None,
                "method": None,
                "max_attempts": None,
                "started_ts": item["created_ts"] or 0.0,
                "mirror_only": True,
                "needs_pull": True,
            }
        )
    return items


def _pull_volume_run(root: Path, container: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """Read one run out of its volume with a throwaway container (no live container needed)."""
    run_name = str(container.get("run_name") or "")
    volume = str(container.get("volume") or "")
    if not run_name or not volume:
        return {"success": False, "error": "volume-unknown"}
    mirror = container_mirror_root(root) / run_name
    run_dir = mirror / "run"
    if not force and (run_dir / "archive.jsonl").is_file():
        return {"success": True, "mirror": str(mirror), "cached": True}
    image = _volume_reader_image()
    if image is None or _docker_bin() is None:
        return {"success": False, "error": "no-image-for-volume"}
    entries = " ".join(CONTAINER_COPY_ENTRIES)

    def tar_dir(source_dir: str) -> bytes | None:
        return _docker_bytes(
            [
                "run",
                "--rm",
                "--entrypoint",
                "sh",
                "-v",
                f"{volume}:/src",
                image,
                "-c",
                f"cd {source_dir} 2>/dev/null && tar cf - {entries} 2>/dev/null",
            ],
            timeout=240,
        )

    payload = tar_dir(f"/src/runs/{run_name}")
    if not payload:
        payload = tar_dir("/src/run")
    if not payload:
        listing = (
            docker_text(
                [
                    "run",
                    "--rm",
                    "--entrypoint",
                    "sh",
                    "-v",
                    f"{volume}:/src",
                    image,
                    "-c",
                    "ls -1 /src/runs 2>/dev/null",
                ],
                timeout=150,
            )
            or ""
        )
        names = [line.strip() for line in listing.splitlines() if line.strip()]
        target = (
            run_name
            if run_name in names
            else next((n for n in names if n.startswith(run_name) or run_name.startswith(n)), "")
        )
        if not target and names:
            target = names[-1]
        if target:
            payload = tar_dir(f"/src/runs/{target}")
    with _SYNC_LOCK:
        mirror.mkdir(parents=True, exist_ok=True)
        meta = _read_mirror_meta(mirror)
        with tempfile.TemporaryDirectory(prefix=".volume-sync-", dir=mirror) as temporary:
            staging = Path(temporary) / "run"
            written = _extract_tar(payload or b"", staging)
            if (staging / "archive.jsonl").is_file():
                checked = _read_archive(staging)
                error = checked.get("error") or "; ".join(checked["usage"].get("errors") or [])
                if not error:
                    previous = mirror / ".previous"
                    if previous.exists():
                        shutil.rmtree(previous)
                    if run_dir.exists():
                        run_dir.rename(previous)
                    staging.rename(run_dir)
                    if previous.exists():
                        shutil.rmtree(previous)
                    _write_mirror_meta(
                        mirror,
                        dict(source="volume", volume=volume, run_name=run_name, sync_error=None),
                    )
                    return dict(success=True, mirror=str(mirror), bytes=written, mode="volume")
            else:
                error = "volume-empty"
            _write_json(mirror / MIRROR_META_NAME, dict(meta, sync_error=error, attempted_at=now_iso()))
            return dict(success=False, error=error, volume=volume, run=run_name)


def _container_index(root: Path) -> dict[str, dict[str, Any]]:
    """Map run name and container name to a container descriptor."""
    index: dict[str, dict[str, Any]] = {}
    adopted = _adopted_containers(root)
    for item in adopted:
        index[str(item["run_name"])] = item
    for item in ([] if _is_standalone_workspace(root) else list_containers()):
        if any(item["container"] == entry.get("container_name") for entry in adopted):
            continue
        if str(item["run_name"]) in index:
            continue
        index[str(item["run_name"])] = item
        index[str(item["container"])] = item
    for item in _mirror_descriptors(root):
        index.setdefault(str(item["run_name"]), item)
        index.setdefault(str(item["container"]), item)
    known_runs = {str(item["run_name"]) for item in index.values()}
    known_containers = {str(item["container"]) for item in index.values()}
    for item in _volume_descriptors(root, known_runs, known_containers):
        index.setdefault(str(item["run_name"]), item)
        index.setdefault(str(item["container"]), item)
    return index


def resolve_run_root(root: Path, name: str, *, refresh: bool = False) -> tuple[Path, dict[str, Any] | None]:
    """Use host artifacts directly and mirror Docker artifacts only when needed."""
    job = read_jobs(root)["jobs"].get(name) or {}
    if job.get("source") == "adopted":
        container = _adopted_descriptor(name, job)
        run_root = container_mirror_root(root) / name
        sync_container_run(root, container, force=refresh)
        return run_root, container
    host_root = run_directory(root, name)
    if host_root.is_dir():
        has_root_files = (
            (host_root / "input" / "recipe.yaml").is_file()
            or (host_root / "logs").is_dir()
            or (host_root / "result.json").is_file()
        )
        if has_root_files or discover_run_dirs(host_root):
            return host_root, None
    mirror = container_mirror_root(root)
    container = None
    if SAFE_NAME_RE.fullmatch(name):
        for candidate in (name, name.removeprefix(CONTAINER_PREFIX)):
            run_root = mirror / candidate
            if not (run_root / "run" / "archive.jsonl").is_file():
                continue
            cached = _mirror_descriptor(candidate)
            inspected = _inspect_containers([cached["container"]])
            container = _describe_container(inspected[0]) if inspected else None
            if container is None or container["run_name"] != candidate:
                volume = _read_mirror_meta(run_root).get("volume")
                container = {**cached, "volume": volume or cached["volume"]}
            break
    if container is None:
        container = _container_index(root).get(name)
    if container is None:
        return host_root, None
    run_root = mirror / str(container["run_name"])
    has_archive = (run_root / "run" / "archive.jsonl").is_file()
    if container.get("mirror_only"):
        if refresh or not has_archive:
            outcome = _pull_volume_run(root, container, force=refresh)
            if not outcome.get("success"):
                meta = _read_mirror_meta(run_root)
                _write_json(
                    run_root / MIRROR_META_NAME,
                    dict(meta, sync_error=outcome.get("error"), attempted_at=now_iso()),
                )
    elif refresh or container.get("running") or not has_archive:
        outcome = sync_container_run(root, container, force=refresh)
        if not outcome.get("success") and container.get("volume") and not has_archive:
            _pull_volume_run(root, container)
    return run_root, container


def write_managed_json(path: Path, payload: Any) -> None:
    """Atomically publish JSON state, creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}-",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        # A concurrent Windows reader can briefly prevent replacing its open file.
        for attempt in range(6):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if os.name != "nt" or attempt == 5:
                    raise
                time.sleep(0.025 * 2**attempt)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_managed_json(path: Path) -> Any:
    """Read JSON state or return None if unreadable."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


_write_json = write_managed_json
_read_json = read_managed_json


def _scan_runtime_log(run_dir: Path) -> dict[str, Any]:
    log_path = run_dir / "logs" / "runtime.log"
    if not log_path.is_file():
        return {"status": "no_log", "updated_at": None, "entries": [], "error": None}
    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as handle:
            handle.seek(max(0, size - 131072))
            raw = handle.read()
    except OSError as exc:
        return {"status": "unreadable", "updated_at": None, "entries": [], "error": str(exc)}
    entries: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            entries.append(parsed)
    return {
        "status": _status_from_events(entries),
        "updated_at": entries[-1].get("time") if entries else None,
        "entries": entries[-40:],
        "error": None,
    }


def _status_from_events(entries: list[dict[str, Any]]) -> str:
    names = [str(entry.get("event") or "") for entry in entries]
    if "run_left" in names[-4:]:
        recent = names[-8:]
        return "failed" if "run_error" in recent else "completed"
    if "run_error" in names[-2:]:
        return "failed"
    if "run_entered" in names:
        return "running"
    if "initialization_entered" in names:
        return "initializing"
    if entries:
        return "preparing"
    return "unknown"


def discover_run_dirs(run_root: Path) -> list[tuple[str, Path]]:
    managed = run_root / "experiment" / "run"
    if managed.is_dir():
        return [(run_root.name, managed)]
    primary = run_root / "run"
    if primary.is_dir():
        return [(run_root.name, primary)]
    if (run_root / "archive.jsonl").is_file():
        return [(run_root.name, run_root)]
    found: list[tuple[str, Path]] = []
    for child in sorted(run_root.iterdir()):
        if child.is_dir() and (child / "archive.jsonl").is_file():
            found.append((f"{run_root.name}/{child.name}", child))
    return found


def _latest_mtime(directory: Path) -> float:
    newest = 0.0
    try:
        for item in directory.iterdir():
            try:
                newest = max(newest, item.stat().st_mtime)
            except OSError:
                continue
    except OSError:
        return 0.0
    return newest


def _merge_container_rows(root: Path, rows: list[dict[str, Any]], include_stopped: bool = True) -> list[dict[str, Any]]:
    """Add runs whose directory lives in a docker volume instead of ``local_runs``."""
    adopted = _adopted_containers(root)
    adopted_names = {item["run_name"] for item in adopted}
    adopted_containers = {item.get("container_name") for item in adopted}
    standalone = _is_standalone_workspace(root)
    observed = list_containers(include_stopped=include_stopped) if adopted or not standalone else []
    for item in adopted:
        live = next(
            (entry for entry in observed if entry["container"] in (item.get("container_name"), item["container"])), None
        )
        if live is not None:
            item.update(running=live.get("running"), state=live.get("state"))
    containers = [
        item
        for item in observed
        if not standalone and item["run_name"] not in adopted_names and item["container"] not in adopted_containers
    ]
    containers.extend(adopted)
    known = {str(item.get("container") or "") for item in containers}
    for descriptor in _mirror_descriptors(root):
        if descriptor["run_name"] in adopted_names:
            continue
        if descriptor["container"] not in known:
            containers.append(descriptor)
    known = {str(item.get("container") or "") for item in containers}
    known_runs = {str(item.get("run_name") or "") for item in containers}
    for descriptor in _volume_descriptors(root, known_runs, known):
        containers.append(descriptor)
    if not containers:
        return rows
    merged: list[dict[str, Any]] = []
    for container in containers:
        name = str(container.get("run_name") or "")
        if not name:
            continue
        run_dir = container_mirror_root(root) / name / "run"
        # Listing is a metadata read. Full Docker copies belong to detail refresh:
        # adopted stopped runs can take minutes to copy and serialize all readers.
        meta = _read_mirror_meta(container_mirror_root(root) / name)
        sync: dict[str, Any] = {"success": not meta.get("sync_error"), "error": meta.get("sync_error")}
        has_archive = (run_dir / "archive.jsonl").is_file()
        tail = _scan_runtime_log(run_dir) if has_archive else {"status": "no_log", "updated_at": None}
        status = str(tail.get("status") or "no_log")
        if not container.get("running") and status in ("running", "no_log", "unknown", "preparing"):
            status = "stopped"
        if container.get("running") and status in ("no_log", "unknown", "preparing"):
            status = "running"
        updated = iso_to_ts(tail.get("updated_at"))
        if updated is None:
            updated = _latest_mtime(run_dir) if run_dir.is_dir() else 0.0
        if not updated:
            updated = container.get("started_ts") or 0.0
        merged.append(
            {
                "name": name,
                "run_root": str(container_mirror_root(root) / name),
                "run_dir": str(run_dir) if has_archive else None,
                "status": status,
                "updated_at": tail.get("updated_at"),
                "updated_ts": updated,
                "has_archive": has_archive,
                "has_result": False,
                "kind": "container",
                "_container_descriptor": container,
                "container": container.get("container"),
                "container_state": container.get("state"),
                "live": bool(container.get("running")),
                "volume": container.get("volume"),
                "operator": container.get("operator") or None,
                "method": container.get("method") or None,
                "max_attempts": container.get("max_attempts"),
                "host_root": str(run_directory(root, name)),
                "data_loaded": has_archive,
                "sync_error": None if sync.get("success") else sync.get("error"),
            }
        )
    if not merged:
        return rows
    names = {str(item["name"]) for item in merged}
    return [row for row in rows if row.get("name") not in names] + merged


def _archive_copy_execution(run_dir):
    """Read display evidence bound to an imported, unchanged archive snapshot."""
    if not run_dir:
        return None
    directory = Path(run_dir)
    metadata_path = directory / ".rsi-lab-archive-copy.json"
    if metadata_path.is_symlink():
        return None
    metadata = _read_json(metadata_path) or {}
    if not isinstance(metadata, dict) or metadata.get("kind") != "archive-copy":
        return None
    if metadata.get("status") not in ("archived", "completed", "stopped", "failed", "interrupted"):
        return None
    try:
        stat = (directory / "archive.jsonl").stat()
    except OSError:
        return None
    if metadata.get("archive_signature") != [stat.st_size, stat.st_mtime_ns]:
        return None
    return dict(status=metadata["status"], source="archive_copy")


def _run_execution(root, name, job, container, run_dir, *, inspection=None):
    execution = execution_state(root, name, job, container, inspection=inspection)
    if not job and not container and execution.get("source") == "unobserved":
        return _archive_copy_execution(run_dir) or execution
    return execution


def discover_runs(
    root: Path,
    limit: int = 200,
    include_stopped_containers: bool = True,
    *,
    overview_only: bool = False,
    include_summary: bool = False,
    registered: bool = False,
    local_only: bool = False,
) -> list[dict[str, Any]]:
    """List run roots under ``local_runs`` cheaply, without parsing whole archives."""
    rows: list[dict[str, Any]] = []
    jobs = read_jobs(root)["jobs"]
    for child in _run_folders(root):
        pairs = discover_run_dirs(child)
        if not pairs:
            if registered and child.name not in jobs and not (child / "input/recipe.yaml").is_file():
                continue
            prepared = (child / "input" / "recipe.yaml").is_file()
            if not (prepared or (child / "result.json").is_file() or (child / "logs").is_dir()):
                continue
            rows.append(
                {
                    "name": child.name,
                    "run_root": str(child),
                    "run_dir": None,
                    "status": "preparing" if prepared else "no_log",
                    "updated_at": None,
                    "updated_ts": _latest_mtime(child),
                    "has_archive": False,
                    "has_result": (child / "result.json").is_file(),
                }
            )
            continue
        for name, run_dir in pairs:
            if not _is_local_run_dir(run_dir, require_marker=registered):
                continue
            tail = _scan_runtime_log(run_dir)
            updated = iso_to_ts(tail.get("updated_at"))
            if updated is None:
                try:
                    updated = (run_dir / "archive.jsonl").stat().st_mtime
                except OSError:
                    updated = _latest_mtime(child)
            rows.append(
                {
                    "name": name,
                    "run_root": str(
                        child
                        if run_dir == child / "experiment" / "run"
                        else run_dir.parent
                        if run_dir.name == "run"
                        else run_dir
                    ),
                    "run_dir": str(run_dir),
                    "status": tail["status"],
                    "updated_at": tail.get("updated_at"),
                    "updated_ts": updated,
                    "has_archive": (run_dir / "archive.jsonl").is_file(),
                    "has_result": (child / "result.json").is_file(),
                }
            )
    if not local_only:
        rows = _apply_job_states(root, rows)
        rows = _merge_container_rows(root, rows, include_stopped_containers)
    if overview_only:
        rows.sort(key=lambda item: item.get("updated_ts") or 0, reverse=True)
        rows = rows[:limit]
        # Only pre-audit receipts need migration. Never inspect stopped containers here.
        for row in rows:
            row.pop("_container_descriptor", None)
            job = jobs.get(row["name"]) or {}
            generation = job.get("started_at")
            saved = _terminal_receipt(root, row["name"], generation)
            process = _PROCESSES.get((root, row["name"]))
            pipeline = _PIPELINES.get((root, row["name"]))
            copy = _archive_copy_execution(row.get("run_dir")) if not job and not row.get("container") else None
            process_live = process is not None and process.poll() is None
            pipeline_live = pipeline and pipeline.is_alive() and job.get("status") in ("running", "stopping")
            if row.get("live") or process_live or pipeline_live:
                status = "running"
                copy = None
            elif copy:
                status = copy["status"]
                if status == "completed":
                    status, copy = _audited_display(
                        status, copy, _list_run_state(root, Path(row["run_dir"]), read_only=local_only)
                    )
            elif _has_host_lease_overview(row, job):
                liveness = _resolve_run_liveness(Path(row["run_dir"]))
                status = _resolve_host_liveness_status(liveness, job)
                if status == "unobserved":
                    status = "unknown"
                row["execution_mode"] = (
                    liveness.owner.execution_mode if liveness.owner is not None else job.get("execution_mode")
                )
            elif saved.get("finalized") is True:
                status = saved.get("status") or row.get("status")
                needs_audit = status == "completed" and not saved.get("audited") and row.get("run_dir")
                if needs_audit and not local_only:
                    status = _audit_legacy_receipt(root, row, saved)
            elif job.get("status") in ("stopped", "failed", "interrupted"):
                status = job["status"]
            elif row.get("container"):
                status = row.get("status") or "unknown"
            else:
                status = "unknown"
                if not row.get("has_archive") and row.get("status") in ("no_log", "unreadable"):
                    status = row["status"]
            row.update(
                status=status,
                live=status == "running",
                execution=copy or dict(status=status, source="overview"),
                tokens=(saved.get("usage") or {}).get("display_tokens"),
            )
        return rows
    rows.sort(key=lambda item: item.get("updated_ts") or 0, reverse=True)
    rows = rows[:limit]
    listed = [
        (
            row,
            jobs.get(row["name"]),
            dict(
                container=row["container"],
                running=row.get("live"),
                state=row.get("container_state"),
            )
            if row.get("container")
            else None,
        )
        for row in rows
    ]
    # Container-only rows already carry the status from the Docker listing.
    execution_names = set()
    for row, job, container in listed:
        if (job or container) and not (container or {}).get("running"):
            execution_names.update(_execution_names(row["name"], job or {}, container))
    names = sorted(execution_names)
    inspection = _inspect_listing(names)
    executions = [
        _run_execution(root, row["name"], job, container, row.get("run_dir"), inspection=inspection)
        for row, job, container in listed
    ]

    def read_summary(item):
        (row, job, _), execution = item
        descriptor = row.pop("_container_descriptor", None)
        if descriptor and execution["status"] == "exited" and job:
            outcome = _sync_exited_archive(root, row["name"], job, descriptor)
            if outcome is not None:
                row["sync_error"] = outcome.get("error") or outcome.get("sync_error")
                row["_exit_synced"] = outcome.get("success") is True
                run_dir = Path(row["run_root"]) / "run"
                if (run_dir / "archive.jsonl").is_file():
                    row.update(run_dir=str(run_dir), has_archive=True, data_loaded=True)
        if not row.get("run_dir"):
            return {}
        cache_errors = execution["status"] in ("exited", "stopped", "failed", "interrupted") or (
            not row.get("live") and row.get("container_state") in ("mirror", "volume")
        )
        return _list_run_state(root, Path(row["run_dir"]), cache_errors=cache_errors, read_only=local_only)

    recipes = (_read_json(lab_state_dir(root) / "recipe-summaries.json") or {}) if include_summary else {}

    def row_config(row):
        try:
            return _overview_config(root, row, jobs.get(row["name"]) or {}, recipes)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, LabError):
            # A missing or damaged optional recipe must not hide the execution list.
            return {"primary_metric": None}

    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="rsi-list") as pool:
        summaries = list(pool.map(read_summary, zip(listed, executions, strict=True)))
        if include_summary:
            configs = list(pool.map(row_config, rows))
    for index, ((row, job, _), execution, saved) in enumerate(zip(listed, executions, summaries, strict=True)):
        if (job or {}).get("runner") == "cannbench-product":
            saved = _cannbench_runner().read_projection(sys.modules[__name__], Path(job["run_root"]))
            row["has_archive"] = bool(saved.get("run_id"))
            row["has_result"] = bool(saved.get("result"))
        elif (job or {}).get("kind") == "model":
            saved = _local_model_module().apply_list_projection(_self_module(), job, saved, row)
        status, execution, usage = _run_display_state(
            root, row["name"], job, saved, execution,
            sync_error=row.get("sync_error"), exit_synced=row.pop("_exit_synced", False), read_only=local_only,
        )
        row.update(
            status=status,
            execution=execution,
            live=status == "running",
            tokens=usage.get("display_tokens"),
            status_detail=execution.get("error"),
            sync_error=row.get("sync_error") or saved.get("error"),
            experiment_status="finished" if saved.get("result") is not None else "unfinished",
        )
        if include_summary:
            if (job or {}).get("runner") == "cannbench-product":
                metrics = {}
                _cannbench_summary(metrics, saved)
            else:
                metrics = saved
            row["summary"] = _record_summary(metrics, configs[index])
            if registered and job:
                row["job"] = {key: job[key] for key in ("image", "error") if key in job}
    return rows


def _read_archive(run_dir: Path) -> dict[str, Any]:
    return records.cached_summary(run_dir)


AGENT_BACKENDS = ("liteagent", "codex", "workswarm")
AGENT_BACKEND_LABELS = {
    "liteagent": "沿用算子配置",
    "codex": "codex（CLI，agentic_mutator）",
    "workswarm": "workswarm（CLI，agentic_mutator）",
}
ENV_NAMES = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME")
DEFAULT_SETTINGS: dict[str, Any] = {
    "image": DEFAULT_IMAGE,
    "base_url": "",
    "model": "",
    "agent_backend": "liteagent",
    "agent_model": "",
    "env_names": {
        "api_key": "OPENAI_API_KEY",
        "base_url": "OPENAI_BASE_URL",
        "model": "MODEL_NAME",
    },
}
_SETTINGS_LOCK = threading.Lock()
_IMAGE_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_OVERVIEW_CACHE: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
_COMPARE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
OVERVIEW_TTL = 8.0
IMAGE_TTL = 30.0


def settings_path(root: Path) -> Path:
    return models.directory(root) / "settings.json"


def read_settings(root: Path) -> dict[str, Any]:
    """Return lab settings merged over defaults (never raises)."""
    payload = _read_json(settings_path(root))
    settings = json.loads(json.dumps(DEFAULT_SETTINGS))
    if isinstance(payload, dict):
        for key, value in payload.items():
            if key in ("image", "base_url", "model", "agent_backend", "agent_model") and isinstance(value, str):
                settings[key] = value
            elif key == "env_names" and isinstance(value, dict):
                names = dict(settings["env_names"])
                for slot in ("api_key", "base_url", "model"):
                    candidate = value.get(slot)
                    if isinstance(candidate, str) and candidate.strip():
                        names[slot] = candidate.strip()
                settings["env_names"] = names
    connections = models.read(root)
    if connections["revision"]:
        default = models.selected(connections, "")
        settings.update(base_url=default["base_url"], model=default["model"])
    return settings


def write_settings(root: Path, patch: dict[str, Any]) -> dict[str, Any]:
    with _SETTINGS_LOCK:
        settings = read_settings(root)
        for key in ("image", "base_url", "model", "agent_backend", "agent_model"):
            if isinstance(patch.get(key), str):
                settings[key] = patch[key].strip()
        if settings["agent_backend"] not in AGENT_BACKENDS:
            raise LabError("AGENT_BACKEND_INVALID", f"不支持的 agent 后端：{settings['agent_backend']}")
        _write_json(settings_path(root), settings)
        return settings


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        cleaned_key = key.strip()
        cleaned_val = value.strip().strip("'\"")
        if cleaned_key and cleaned_val:
            values[cleaned_key] = cleaned_val
    return values


def model_env_path(root: Path) -> Path:
    path = models.default_path(root, models.read(root))
    if path.is_symlink():
        raise ValueError("模型凭证文件不能为符号链接")
    return path


def model_env_state(root: Path) -> dict[str, Any]:
    """Describe the lab-managed model env file without revealing any value."""
    path = model_env_path(root)
    names: list[str] = []
    has_key = False
    if models.read(root)["revision"] and path.is_file():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                names.append(key)
                if key in ("OPENAI_API_KEY", "API_KEY") and value.strip():
                    has_key = True
        except OSError:
            pass
    return {
        "path": str(path),
        "exists": path.is_file(),
        "names": names,
        "has_key": has_key,
    }


def save_model_env(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """The single-connection endpoint also creates an explicit, versioned Lab connection."""
    if models.read(root)["revision"]:
        raise ValueError("当前工作区已启用多连接，请在模型设置中修改")
    profile = {key: payload.get(key, "") for key in ("api_key", "base_url", "model")}
    profile.update(id="default", name="Lab 默认连接")
    config = dict(revision="", profiles=[profile], default_id="default", roles={})
    models.save(root, read_settings(root), config, write_managed_json)
    return {"success": True, **model_env_state(root)}


def resolve_env_file(root: Path, payload: dict[str, Any] | None = None) -> Path | None:
    """Use only a user-selected file or the connection saved in Lab."""
    payload = payload or {}
    explicit = str(payload.get("env_file") or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser().resolve()
        if not candidate.is_file():
            raise LabError("ENV_FILE_MISSING", f"模型凭证文件不存在：{candidate}")
        return candidate
    if not models.read(root)["revision"]:
        return None
    managed = model_env_path(root)
    if managed.is_file() and managed.stat().st_size > 0:
        return managed
    return None


def _artifact_case_check(root, key, templates, *, execution_mode: str | None = None, probe_env=None):
    runtime, path = templates[key]
    _, manifest = _load_artifact_template(path, execution_mode=execution_mode)
    env_file, overrides = models.preview_artifact_environment(root, manifest)
    if not env_file and not overrides:
        env_file = resolve_env_file(root)
    env, _ = _artifact_environment(env_file, manifest, overrides=overrides)
    if probe_env is not None:
        probe_env.update(_probe_environment(env_file, overrides))
    missing = [name for name in manifest.get("required_environment", []) if not env.get(name)]
    if _is_os_light_artifact(manifest):
        return [], missing, None, "os_light"
    image = manifest.get("runtime_image") or ARTIFACT_IMAGE
    candidates = []
    if manifest.get("dockerfile"):
        candidates.append(path.parent / str(manifest["dockerfile"]))
    candidates.extend([path.parent / "plugin-runtime.Dockerfile", path.parent / "docker/Dockerfile"])
    hint = None
    base = root.resolve()
    for build in candidates:
        build = build.resolve()
        if runtime.resolve() == base and build.is_file() and build.is_relative_to(base):
            relative = build.relative_to(base).as_posix()
            valid_path = re.fullmatch(
                r"examples/[a-z0-9._-]+/(?:plugin-runtime\.Dockerfile|docker/Dockerfile)", relative
            )
            if valid_path and re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*", image):
                hint = f"docker build -f {relative} -t {image} ."
                break
    return [image, *(manifest.get("docker_images") or [])], missing, hint, "container"


def _probe_environment(env_file, overrides=None):
    env = models.pipeline_environment(env_file)
    if env_file:
        env.update(read_model_probe_env(env_file))
    if overrides:
        key = overrides.get("OPENAI_API_KEY") or overrides.get("CORSI_MODEL_API_KEY")
        if key:
            env.update(OPENAI_API_KEY=key, CORSI_MODEL_API_KEY=key)
    return env


def example_preflight(root, example_id, mode=None, *, entry=None, env_file=None, env=None, binary_cache=None):
    if env is None:
        env = _probe_environment(env_file or resolve_env_file(root))
    source = _example_source(root)
    try:
        from corsi.application.doctor import preflight_entry, preflight_example

        if entry is None:
            return preflight_example(example_id, execution_mode=mode, root=source, env=env)
        return preflight_entry(
            example_id, entry, execution_mode=mode, root=source, env=env, binary_cache=binary_cache
        )
    except ImportError:
        resolved = entry if entry is not None else (_official_cases(source).get("examples") or {}).get(example_id) or {}
        return _fallback_preflight_entry(
            example_id, resolved, execution_mode=mode, root=source, env=env, binary_cache=binary_cache
        )


def _example_issues(result):
    issues = []
    for item in result["checks"]:
        if item["status"] != "fail" or not item["required"]:
            continue
        item_id = str(item.get("id") or "")
        evidence = item.get("evidence") or {}
        if item_id == "probe.binary.node":
            current = evidence.get("current")
            min_version = evidence.get("min_version") or "22.13"
            if evidence.get("path"):
                detail = (
                    f"Node.js 版本过低（当前 {current}，需要 >= {min_version}）。"
                    if current
                    else f"无法确认 Node.js 版本（需要 >= {min_version}）。"
                )
                issues.append(detail + "请安装 pip install 'corsi[games]'、升级系统 node，或设置 CORSI_NODE。")
            else:
                issues.append(
                    f"未找到 Node.js。请安装 pip install 'corsi[games]'、"
                    f"系统 node (>={min_version})，或设置 CORSI_NODE。"
                )
        elif item_id == "probe.binary.docker":
            issues.append("请安装并启动 Docker。")
        elif item_id.startswith("probe.binary."):
            binary = evidence.get("binary") or item_id.removeprefix("probe.binary.")
            issues.append(f"缺少必需命令：{binary}")
        elif item_id.startswith("probe.docker_image."):
            image = evidence.get("image") or item_id.removeprefix("probe.docker_image.")
            arch = evidence.get("arch")
            issues.append(f"未配置当前架构 {arch} 对应的 Docker 镜像" if arch else f"缺少本地 Docker 镜像：{image}")
        elif item_id.startswith("probe.harness_ready."):
            harness = evidence.get("harness") or item_id.removeprefix("probe.harness_ready.")
            issues.append(f"外部 Harness 运行时未就绪：{harness}")
        elif item_id.startswith("probe.env_path_exists."):
            var = evidence.get("var") or item_id.removeprefix("probe.env_path_exists.")
            path_value = evidence.get("path")
            if path_value:
                issues.append(f"环境变量 {var} 指向的路径不存在或类型不符：{path_value}")
            else:
                issues.append(f"缺少环境变量 {var}")
        elif item_id.startswith("probe.file_exists."):
            rel_path = evidence.get("path") or item_id.removeprefix("probe.file_exists.")
            issues.append(f"缺少必需文件或目录：{rel_path}")
        elif item_id.startswith("probe.python_module."):
            module = evidence.get("module") or item_id.removeprefix("probe.python_module.")
            issues.append(f"缺少 Python 模块 {module}")
        elif item_id == "platform":
            supported = ", ".join(evidence.get("supported_platforms") or [])
            platform_name = evidence.get("platform") or ""
            issues.append(f"当前平台 {platform_name} 不受支持（支持：{supported}）" if supported else item["reason"])
        elif item_id == "example.runnable_mode":
            issues.append("这是代码/脚本参考示例，无一键运行配方，请按 README.md 手动使用。")
        elif evidence.get("var"):
            issues.append("缺少环境变量 " + evidence["var"])
        else:
            issues.append(item["reason"])
    return issues


def _match_official_example(catalog_examples: dict[str, Any], key: str, benchmark: str | None, *, artifact: bool):
    if artifact:
        example_id = key.removeprefix(ARTIFACT_PREFIX)
        entry = catalog_examples.get(example_id)
        return (example_id, entry) if isinstance(entry, dict) else (None, None)
    if key:
        for candidate_id, candidate in catalog_examples.items():
            if not isinstance(candidate, dict):
                continue
            entry_path = str(candidate.get("path") or "").rstrip("/")
            recipes = {str(candidate.get("recipe"))} if candidate.get("recipe") else set()
            modes = candidate.get("execution_modes")
            if isinstance(modes, dict):
                for mode_cfg in modes.values():
                    if isinstance(mode_cfg, dict) and mode_cfg.get("recipe"):
                        recipes.add(str(mode_cfg["recipe"]))
            dir_match = bool(entry_path) and (key == entry_path or key.startswith(entry_path + "/"))
            if key in recipes or dir_match:
                return candidate_id, candidate
    if benchmark:
        entry = catalog_examples.get(benchmark)
        if isinstance(entry, dict):
            entry_path = str(entry.get("path") or "").rstrip("/")
            dir_match = bool(entry_path) and (key == entry_path or key.startswith(entry_path + "/"))
            if key == entry.get("recipe") or dir_match:
                return benchmark, entry
    return None, None


def case_preflight(root, rows, settings):
    """Attach live checks to response copies only, never to the cached catalog."""

    @cache
    def connection_ready():
        return model_env_state(root)["has_key"]

    @cache
    def local_images():
        output = docker_text(["image", "ls", "--format", "{{.Repository}}:{{.Tag}}"], timeout=5)
        return set(output.splitlines()) if output is not None else None

    @cache
    def official():
        return _official_cases(_example_source(root)).get("examples", {})

    templates = None
    binary_cache = {}

    def checked(row):
        nonlocal templates
        key = row.get("path", "")
        artifact = key.startswith(ARTIFACT_PREFIX) or "artifact" in (row.get("optimization_objects") or [])
        if row.get("error") or not (row.get("backend") or artifact or key):
            return row
        check = {"docker": None, "missing_images": [], "missing_environment": []}
        if not artifact and models.needs_connection(row.get("backend"), row.get("worker_backend")):
            check["needs_connection"] = not connection_ready()
        try:
            hint = None
            primary_image = row.get("runtime_image")
            execution_mode = "container"
            probe_env = None
            if artifact and row.get("runner") != "cannbench-product":
                if templates is None:
                    templates, _ = _artifact_templates(root)
                probe_env = {}
                images, missing, hint, execution_mode = _artifact_case_check(
                    root, key, templates, execution_mode=row.get("execution_mode"), probe_env=probe_env
                )
                check["missing_environment"] = missing
                check["execution_mode"] = execution_mode
            else:
                if not artifact and row.get("backend") and not _is_standalone_workspace(root):
                    primary_image = primary_image or str(settings.get("image") or "").strip() or DEFAULT_IMAGE
                images = [img for img in (primary_image, *(row.get("case_images") or [])) if img]
            example_id, entry = _match_official_example(
                official(), key, row.get("benchmark"), artifact=artifact
            )
            has_preflight_meta = bool(
                entry
                and (
                    entry.get("preflight_probes")
                    or entry.get("execution_modes")
                    or entry.get("runtime_image")
                    or entry.get("notices")
                    or entry.get("runnable_mode") == "reference_only"
                )
            )
            if has_preflight_meta and example_id and entry is not None:
                mode = execution_mode if artifact and entry.get("execution_modes") else None
                probes = example_preflight(
                    root, example_id, mode, entry=entry, env=probe_env, binary_cache=binary_cache
                )
                check["readiness_tier"] = probes["readiness_tier"]
                check["issues"] = _example_issues(probes)
                if probes.get("missing_setup_hint"):
                    check["setup_command"] = probes["missing_setup_hint"]
                if probes.get("notices"):
                    check["notices"] = list(probes["notices"])
                if probes.get("runnable_mode") == "reference_only":
                    check["runnable_mode"] = "reference_only"
            # The official SWE-bench grader runs tests in Docker even with a host agent.
            if row.get("benchmark") == "swebench":
                check["grading_requires_docker"] = True
                check["grading_image_policy"] = "local" if row.get("local_grading_images") else "on_demand"
                if models.registry.get() and not (artifact or primary_image):
                    check["usage_source"] = "local_acp"
            check["docker_required"] = (
                bool(images)
                or (artifact and execution_mode != "os_light")
                or bool(check.get("grading_requires_docker"))
            )
            available = local_images() if check["docker_required"] else None
            if check["docker_required"]:
                check["docker"] = available is not None
            if available is not None:
                for image in dict.fromkeys(images):
                    tag = image if ":" in image.rsplit("/", 1)[-1] else image + ":latest"
                    if tag not in available:
                        check["missing_images"].append(image)
                if hint and images and images[0] in check["missing_images"]:
                    check["build"] = hint
        except (LabError, OSError, ValueError, KeyError, TypeError, AttributeError, ImportError):
            check["unknown"] = True
        return dict(row, preflight=check)

    result = [checked(row) for row in rows]
    for row in result:
        modes = row.get("execution_modes") or []
        if len(modes) < 2 or "preflight" not in row:
            continue
        for option in modes:
            if option["mode"] == row.get("execution_mode"):
                continue
            alternate = dict(row, execution_mode=option["mode"], runtime_image=option.get("runtime_image"))
            alternate_check = checked(alternate)["preflight"]
            row.setdefault("mode_preflight", {})[option["mode"]] = alternate_check
    return result


def list_images(force: bool = False) -> list[dict[str, Any]]:
    """List local docker images, newest first, with corsi images first."""
    key = "images"
    now = time.monotonic()
    cached = _IMAGE_CACHE.get(key)
    if cached and not force and now - cached[0] < IMAGE_TTL:
        return list(cached[1])
    output = docker_text(["images", "--format", "{{.Repository}}:{{.Tag}}\t{{.Size}}\t{{.CreatedSince}}"], timeout=30)
    rows: list[dict[str, Any]] = []
    for line in (output or "").splitlines():
        parts = [item.strip() for item in line.split("\t")]
        if not parts or not parts[0] or parts[0].endswith(":<none>"):
            continue
        name = parts[0]
        rows.append(
            {
                "name": name,
                "size": parts[1] if len(parts) > 1 else "",
                "created": parts[2] if len(parts) > 2 else "",
                "corsi": name.startswith("corsi-"),
            }
        )
    rows.sort(key=lambda item: (not item["corsi"], item["name"]))
    _IMAGE_CACHE[key] = (time.monotonic(), rows)
    return rows


def _read_archive_quick(run_dir: Path) -> dict[str, Any]:
    return _read_archive(run_dir)


def _list_run_state(root: Path, run_dir: Path | None, *, cache_errors=False, read_only=False) -> dict[str, Any]:
    """Reuse a persisted management projection without replaying its usage files.

    Archive commits and native usage supplements invalidate the projection. A
    refreshed Docker mirror also invalidates it, including an explicit repair
    whose archive bytes did not change. Confirmed stopped runs may cache their
    error display too; they are not reinterpreted as successful results.
    This cache is derived UI data, never a scoring or recovery authority.
    """
    if run_dir is None:
        return _quick_run_state(None)
    paths = [
        run_dir / "archive.jsonl",
        run_dir / "run-format.json",
        run_dir / "logs/native-usage.json",
        run_dir.parent / MIRROR_META_NAME,
    ]
    signature = []
    for path in paths:
        try:
            value = path.stat()
            signature.append([str(path), value.st_size, value.st_mtime_ns])
        except FileNotFoundError:
            signature.append([str(path), None, None])
    key = hashlib.sha256(str(run_dir.resolve()).encode()).hexdigest()
    path = lab_state_dir(root) / "run-summaries" / (key + ".json")
    cached = _read_json(path) or {}
    if (
        cached.get("version") == _OVERVIEW_VERSION
        and cached.get("signature") == signature
        and isinstance(cached.get("summary"), dict)
    ):
        return cached["summary"]
    summary = _quick_run_state(run_dir)
    has_read_errors = summary.get("error") or (summary.get("usage") or {}).get("errors")
    if read_only:
        return summary
    if summary.get("run_id") and (cache_errors or not has_read_errors):
        try:
            _write_json(path, dict(version=_OVERVIEW_VERSION, signature=signature, summary=summary))
        except OSError:
            pass  # An unwritable derived cache must not hide the actual result.
    return summary


def _quick_run_state(run_dir: Path | None) -> dict[str, Any]:
    if run_dir is None:
        return dict(status="no_log", attempts=0, evaluations=[], run_id=None)
    return dict(records.overview(run_dir))


def _score_of(metrics: Any, primary_metric: str | None = None) -> float | None:
    if not isinstance(metrics, dict):
        return None
    for key in (primary_metric,) if primary_metric else metrics:
        value = metrics.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


_OVERVIEW_CONFIG_CACHE = {}


def _benchmark_declaration(report):
    benchmark = report.get("benchmark") if isinstance(report, dict) else None
    if not isinstance(benchmark, dict) or not isinstance(benchmark.get("metrics"), dict):
        return {}
    return {key: benchmark[key] for key in ("primary_metric", "metrics") if key in benchmark}


def _published_report(host):
    return _read_json(host / "experiment/reports/report.json") or _read_json(host / "report.json")


def _overview_config(root, row, job, summaries):
    host = Path(str(row.get("host_root") or row["run_root"]))
    local_model = _local_model_module()
    config_paths = (
        "prepared.json",
        "input/artifact.json",
        f"input/{local_model.MODEL_INPUT_FILENAME}",
        "input/recipe.yaml",
        "input/resolved-experiment.yaml",
        "experiment/input/recipe.yaml",
        "experiment/input/resolved-experiment.yaml",
        "experiment/reports/experiment.yaml",
        "experiment/reports/report.json",
        "report.json",
    )
    paths = [host / p for p in config_paths]
    if row.get("run_dir"):
        paths.append(Path(str(row["run_dir"])) / RECIPE_IDENTITY)
    experiment = job.get("experiment")
    if experiment and not str(experiment).startswith(ARTIFACT_PREFIX) and not local_model.is_model_ref(experiment):
        paths.append(root / str(experiment))
    signature = [(str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in paths if p.is_file()]
    key = (str(root.resolve()), row["name"])
    row_keys = ("name", "run_root", "run_dir", "host_root", "method", "max_attempts")
    identity = json.dumps(
        [
            {k: row.get(k) for k in row_keys},
            {k: job.get(k) for k in ("experiment", "image")},
            summaries.get(row["name"]),
            signature,
        ],
        sort_keys=True,
        default=str,
    )
    cached = _OVERVIEW_CONFIG_CACHE.get(key)
    if cached and cached[0] == identity and time.monotonic() - cached[1] < 60:
        return deepcopy(cached[2])
    value = _build_overview_config(root, row, job, summaries)
    _OVERVIEW_CONFIG_CACHE[key] = (identity, time.monotonic(), deepcopy(value))
    if len(_OVERVIEW_CONFIG_CACHE) > 256:
        _OVERVIEW_CONFIG_CACHE.pop(next(iter(_OVERVIEW_CONFIG_CACHE)))
    return value


def _build_overview_config(
    root: Path, row: dict[str, Any], job: dict[str, Any], summaries: dict[str, Any]
) -> dict[str, Any]:
    host = Path(str(row.get("host_root") or row["run_root"]))
    resolved = _prepared_config(host)
    prepared = _read_json(host / "prepared.json")
    if not isinstance(prepared, dict):
        prepared = {}
    local_model = _local_model_module()
    experiment = job.get("experiment")
    artifact = _read_json(host / "input" / "artifact.json") or {}
    model_meta = _read_json(host / "input" / local_model.MODEL_INPUT_FILENAME) or {}
    template = artifact.get("template") or model_meta.get("template")
    config = {}
    try:
        if resolved.is_file():
            config = load_mapping(resolved)[0]
        elif (host / "experiment" / "input" / "resolved-experiment.yaml").is_file():
            config = load_mapping(host / "experiment" / "input" / "resolved-experiment.yaml")[0]
        elif isinstance(template, str) and (host / "input" / "recipe.yaml").is_file():
            config = load_mapping(host / "input" / "recipe.yaml")[0]
        elif (
            experiment
            and not str(experiment).startswith(ARTIFACT_PREFIX)
            and not local_model.is_model_ref(experiment)
        ):
            config = resolve_experiment(root, str(experiment))["config"]
    except Exception:
        # Fall back to the recorded launch metadata if the optional config cannot be read.
        config = {}
    identity = {}
    if row.get("run_dir"):
        identity = _read_json(Path(str(row["run_dir"])) / RECIPE_IDENTITY) or {}
    recorded = identity.get("config") or summaries.get(row["name"]) or {}
    benchmark = (config.get("evaluation") or {}).get("benchmark") or config.get("benchmark") or {}
    adapter = (recorded.get("evaluation") or {}).get("benchmark") or {}
    scenario = adapter.get("use") or adapter.get("name")
    scenario_label = None
    primary_metric = (recorded.get("evaluation") or config.get("evaluation") or {}).get("primary_metric")
    if isinstance(template, str) and template.startswith(ARTIFACT_PREFIX):
        scenario = template.removeprefix(ARTIFACT_PREFIX)
        evaluation = recorded.get("evaluation") or config.get("evaluation") or {}
        primary_metric = evaluation.get("primary_metric")
        scenario_label = artifact.get("scenario_label")
        if not scenario_label:
            try:
                _, _, manifest = _artifact_template(root, template)
                scenario_label = manifest.get("title")
            except (LabError, OSError, ValueError, TypeError):
                pass
    elif local_model.is_model_ref(template):
        scenario, scenario_label, config, recorded, primary_metric = local_model.enrich_overview(
            _self_module(),
            root,
            host,
            job,
            model_meta,
            config,
            recorded,
            primary_metric,
        )
    if artifact.get("runner") == "cannbench-product":
        config = {"loop": artifact.get("overrides") or {}}
        primary_metric = "score"
        effective = {
            **_cannbench_runner().OPERATORS,
            **(artifact.get("overrides", {}).get("operators") or {}),
        }
        recorded = {"operators": {stage: {"use": name} for stage, name in effective.items()}}
    report = _published_report(host)
    declaration = _benchmark_declaration(report)
    primary_metric = declaration.get("primary_metric", primary_metric)
    method = _experiment_method(recorded) or _experiment_method(config) or row.get("method")
    if not method:
        method = _orchestrator_display_name(recorded.get("orchestrator") or {}, default=None)
    # The experiment YAML describes inputs to the compiler. The prepared recipe
    # contains the method-specific bindings resolved for this particular run.
    recipe_operators = {}
    # Before preparation writes the compiled recipe, use the approved experiment's epoch budget.
    recipe_options = (config.get("orchestrator") or {}).get("config", {})
    yaml = _yaml_module()
    recipe_errors = (OSError, ValueError, TypeError, RecursionError, LabError)
    if yaml is not None:
        recipe_errors += (yaml.YAMLError,)
    for folder in ("experiment/input", "input"):
        recipe = host / folder / "recipe.yaml"
        if recipe.is_file():
            try:
                compiled = load_mapping(recipe)[0]
                orchestrator = compiled.get("orchestrator") or {}
                if not isinstance(orchestrator, dict):
                    raise ValueError("Archived recipe orchestrator must be a mapping")
                recipe_operators = _operator_bindings(compiled)
                recipe_options = orchestrator.get("config", {})
                if not adapter:
                    adapter = (compiled.get("evaluation") or {}).get("benchmark") or {}
            except recipe_errors:
                pass  # Try the other archive layout when this recipe cannot be read.
            else:
                if recipe_operators:
                    break
    operators = _operator_bindings(recorded) or recipe_operators
    fixed_stages = identity.get("fixed_operator_stages", [])
    if not operators and not method:
        operators = _operator_bindings(config)
    stage_operators = {}
    for stage in STAGES:
        description = _describe_operator(operators.get(stage))
        if description:
            stage_operators[stage] = description
    loop = config.get("loop") or recorded.get("loop") or {}
    return {
        "scenario": benchmark.get("use") or benchmark.get("name") or prepared.get("scenario") or scenario,
        "scenario_label": scenario_label,
        "primary_metric": primary_metric,
        "metric_definitions": declaration.get("metrics", {}),
        "scoring": benchmark.get("variant") or primary_metric,
        "counts": (report.get("task_counts") if isinstance(report, dict) else None)
        or (adapter.get("config") or {}).get("counts")
        or (benchmark.get("config") or {}).get("counts"),
        "mutator": stage_operators.get("optimize"),
        "operators": stage_operators,
        "fixed_operator_stages": fixed_stages,
        "orchestrator_config": (recorded.get("orchestrator") or {}).get("config", recipe_options),
        "method": method,
        "image": job.get("image") or prepared.get("image"),
        "max_attempts": loop.get("max_attempts", prepared.get("rounds", row.get("max_attempts"))),
        "token_limit": (loop.get("budget") or {}).get("token_limit"),
    }


def _overview_trend(
    evaluations: list[dict[str, Any]], primary_metric: str | None = None, definitions=None
) -> dict[str, Any]:
    single: dict[str, Any] = {}
    for split in ("val", "train", "test"):
        scores = [item["metrics"] for item in evaluations if item.get("split") == split]
        keys = (primary_metric,) if primary_metric else dict.fromkeys(key for item in scores for key in item)
        for metric in keys:
            values = [item[metric] for item in scores if isinstance(item.get(metric), (int, float))]
            if not values:
                continue
            candidate = dict(split=split, metric=metric, values=values[-40:])
            if metric in (definitions or {}):
                candidate["definition"] = definitions[metric]
            if len(values) > 1:
                return candidate
            if not single:
                single = candidate
    return single


_OVERVIEW_LOCK = threading.RLock()
_OVERVIEW_LOADING = {}
_OVERVIEW_GENERATION = {}
_OVERVIEW_VERSION = hashlib.sha256(Path(__file__).read_bytes() + Path(records.__file__).read_bytes()).hexdigest()


def _invalidate_overview(root):
    root = root.resolve()
    with _OVERVIEW_LOCK:
        _OVERVIEW_GENERATION[str(root)] = _OVERVIEW_GENERATION.get(str(root), 0) + 1
        for key in list(_OVERVIEW_CACHE):
            if key[0] == str(root):
                _OVERVIEW_CACHE.pop(key, None)
        for path in lab_state_dir(root).glob("overview-cache-*.json"):
            path.unlink(missing_ok=True)


def overview(root: Path, limit: int = 8) -> dict[str, Any]:
    """Return the last successful public overview while refreshing it once in background."""
    root = root.resolve()
    if type(limit) is not int or not 1 <= limit <= 200:
        raise LabError("OVERVIEW_LIMIT", "概览数量必须为1到200")
    key = (str(root), limit)
    cache_file = lab_state_dir(root) / f"overview-cache-{limit}.json"
    with _OVERVIEW_LOCK:
        cached = _OVERVIEW_CACHE.get(key)
        if cached is None:
            disk = _read_json(cache_file) or {}
            if isinstance(disk, dict):
                matches_checkout = disk.get("version") == _OVERVIEW_VERSION and disk.get("root") == str(root)
                payload = disk.get("payload")
                saved_at = disk.get("saved_at")
                if matches_checkout and isinstance(payload, dict) and type(saved_at) in (int, float):
                    cached = (time.monotonic() - max(0, time.time() - saved_at), payload)
                    _OVERVIEW_CACHE[key] = cached
        refresh_result = _OVERVIEW_LOADING.get(key)
        if cached:
            result = deepcopy(cached[1])
            stale = time.monotonic() - cached[0] >= OVERVIEW_TTL
            result.update(overview_cached=True, overview_refreshing=stale or refresh_result is not None)
            if not stale or refresh_result is not None:
                return result
        else:
            result = None
        owner = refresh_result is None
        if owner:
            refresh_result = Future()
            _OVERVIEW_LOADING[key] = refresh_result
        generation = _OVERVIEW_GENERATION.get(str(root), 0)

    def refresh():
        try:
            value = _build_overview(root, limit)
            sync_failed = value.pop("_sync_failed", False)
            with _OVERVIEW_LOCK:
                if generation != _OVERVIEW_GENERATION.get(str(root), 0):
                    value = None
                elif not sync_failed:
                    _write_json(
                        cache_file, dict(root=str(root), version=_OVERVIEW_VERSION, saved_at=time.time(), payload=value)
                    )
                    _OVERVIEW_CACHE[key] = (time.monotonic(), value)
                refresh_result.set_result(value)
        except Exception as exc:
            refresh_result.set_exception(exc)
        finally:
            with _OVERVIEW_LOCK:
                _OVERVIEW_LOADING.pop(key, None)

    if result is not None:
        threading.Thread(target=refresh, name="rsi-overview-refresh", daemon=True).start()
        return result
    if owner:
        refresh()
    try:
        value = refresh_result.result(timeout=90)
    except TimeoutError:
        raise LabError("OVERVIEW_TIMEOUT", "概览刷新超时，请重试") from None
    if value is None:
        raise LabError("OVERVIEW_UNAVAILABLE", "概览已变化，请重新读取")
    return deepcopy(value)


def _cannbench_summary(state, projection):
    """Use final selections and omit probes in both lightweight views."""
    state.update(
        evaluations=[item for item in projection.get("evaluations", []) if not item.get("is_probe")],
        attempts=len(projection.get("attempt_order") or []),
        rounds_started=(projection.get("round_progress") or {}).get("current_round"),
        run_id=projection.get("run_id"),
    )
    selected = (
        projection.get("selected_version")
        or (projection.get("result") or {}).get("selected_version")
        or projection.get("group_selected_version")
    )
    if selected:
        eligible = records.retained_evaluations(state["evaluations"], selected)
        if state.get("selected_version") != selected:
            state["retained_history"] = eligible
        state.update(selected_version=selected, retained_evaluations=eligible)


def _round_limit(config):
    """Project planned rounds without changing the attempt cap used for resuming."""
    cap = config.get("max_attempts")
    if cap == 0:
        return 0
    method = config.get("method")
    options = config.get("orchestrator_config") or {}
    counts = config.get("counts") or {}
    if not isinstance(options, dict) or not isinstance(counts, dict):
        return None
    train = counts.get("train")
    epochs = options.get("num_epochs")
    size = options.get("batch_size")

    def positive(*values):
        return all(type(value) is int and value > 0 for value in values)

    def bounded(steps):
        return min(steps, cap) if positive(cap) else steps

    if method in ("gepa", "population"):
        if not positive(train, counts.get("val"), epochs, options.get("reflection_minibatch_size")):
            return None
        _, _, iterations = _gepa_budget({"max_metric_calls": None, **options}, train, counts["val"])
        return bounded(iterations)
    if method in ("ace", "skillopt", "evo_harness"):
        return bounded(epochs * ((train + size - 1) // size)) if positive(train, size, epochs) else None
    if method == "dynamic_cheatsheet":
        return bounded(train) if positive(train) else None
    if method == "skilladam":
        iterations = options.get("max_iterations")
        return bounded(min(train // size, iterations)) if positive(train, size, iterations) else None
    if method == "memevolve":
        candidates, rounds = options.get("candidates"), options.get("rounds")
        if positive(train, size, candidates, rounds, cap):
            return min(rounds, train // (2 * size), cap // candidates)
        return None
    if method in ("component", "default", "rrsi", "tree_exploration", "artifact_group", "ahe"):
        return cap if positive(cap) else None
    return None


def round_plan(summary, recipe):
    """Keep a GEPA epoch's batch count separate from the experiment's attempt cap."""
    flow = recipe.get("orchestrator") or {}
    options = flow.get("config") or {}
    method = summary.get("method") or _orchestrator_display_name(flow, default=None)
    display = dict(summary, method=method, orchestrator_config=options)
    limit = _round_limit(display)
    if limit is None and method in ("gepa", "population") and isinstance(options, dict):
        if options.get("num_epochs") is None:
            epoch = dict(display, max_attempts=None, orchestrator_config=dict(options, num_epochs=1))
            return dict(round_limit=None, rounds_per_epoch=_round_limit(epoch))
    return dict(round_limit=limit)


def _record_summary(state, config):
    """Use the same retained, complete measurements in list and overview responses."""
    score_evaluations = state.get("retained_evaluations", state.get("evaluations", []))
    latest = score_evaluations[-1] if score_evaluations else None
    val = next(
        (
            item
            for item in reversed(score_evaluations)
            if item.get("split") == "val" and item.get("complete") is True
        ),
        None,
    )
    test = next(
        (
            item
            for item in reversed(score_evaluations)
            if item.get("split") == "test" and item.get("complete") is True
        ),
        None,
    )
    primary_metric = config["primary_metric"]
    scored = val if state.get("selected_version") else (val or latest) if primary_metric else latest
    return dict(
        config=dict(config, round_limit=_round_limit(config)),
        attempts=state.get("attempts"),
        rounds_started=state.get("rounds_started"),
        evaluations=len(state.get("evaluations", [])),
        trend=_overview_trend(
            state.get("retained_history", score_evaluations), primary_metric, config.get("metric_definitions")
        ),
        selected_version=state.get("selected_version"),
        score_pending=bool(state.get("selected_version")) and val is None,
        latest=latest.get("metrics") if latest else None,
        val=val.get("metrics") if val else None,
        test=test.get("metrics") if test else None,
        score=_score_of(scored.get("metrics"), primary_metric) if scored else None,
    )


def _build_overview(root: Path, limit: int = 8) -> dict[str, Any]:
    """Rebuild from cached light archive readers; never copy container artifacts."""
    runs = discover_runs(root, limit=400, include_stopped_containers=False, overview_only=True)
    counts: dict[str, int] = {}
    for row in runs:
        key = str(row.get("status") or "no_log")
        counts[key] = counts.get(key, 0) + 1
    board: list[dict[str, Any]] = []
    jobs = read_jobs(root)["jobs"]
    summaries = _read_json(lab_state_dir(root) / "recipe-summaries.json") or {}
    visible = runs[:limit]
    with ThreadPoolExecutor(max_workers=6, thread_name_prefix="rsi-overview") as pool:
        configs = list(
            pool.map(
                lambda row: _overview_config(root, row, jobs.get(row["name"]) or {}, summaries),
                visible,
            )
        )
    for row, config in zip(visible, configs, strict=True):
        run_dir = Path(str(row["run_dir"])) if row.get("run_dir") else None
        state = _list_run_state(
            root, run_dir, cache_errors=not row.get("live") and row.get("container_state") in ("mirror", "volume")
        )
        if row.get("tokens") is None:
            usage = state.get("usage") or {}
            row["tokens"] = (usage.get("summary") or {}).get("tokens")
        job = jobs.get(row["name"]) or {}
        if job.get("runner") == "cannbench-product":
            projection = _cannbench_runner().read_projection(sys.modules[__name__], Path(job["run_root"]))
            _cannbench_summary(state, projection)
        status = row.get("status") or state["status"]
        primary_metric = config["primary_metric"]
        series = [
            {
                "attempt": item.get("attempt"),
                "score": _score_of(item.get("metrics"), primary_metric),
            }
            for item in state.get("retained_history", state.get("retained_evaluations", state["evaluations"]))
        ]
        board.append(
            {
                "name": row["name"],
                "status": status,
                "kind": row.get("kind") or "host",
                "live": bool(row.get("live")),
                "has_archive": bool(row.get("has_archive")),
                "tokens": row.get("tokens"),
                "current_step": job.get("current_step"),
                "image": job.get("image"),
                "operator": row.get("operator"),
                "error": row.get("sync_error") or row.get("status_detail") or job.get("error"),
                **_record_summary(state, config),
                "series": series[-40:],
                "updated_at": state.get("updated_at")
                or row.get("updated_at")
                or job.get("finished_at")
                or job.get("started_at"),
                "run_id": state.get("run_id"),
            }
        )
    ranked = [item for item in board if item.get("score") is not None]
    ranked.sort(key=lambda item: item["score"], reverse=True)
    payload = {
        "success": True,
        "counts": counts,
        "total": len(runs),
        "board": board,
        "ranking": ranked[:5],
        "limit": limit,
        "generated_at": now_iso(),
    }
    if any(row.get("sync_error") for row in runs):
        payload["_sync_failed"] = True
    return payload


def compare_runs(root: Path, names: list[str]) -> dict[str, Any]:
    """Return comparable scores and known resource usage for selected runs."""
    picked = list(dict.fromkeys(str(name).strip() for name in names if str(name).strip()))
    if len(picked) < 2:
        raise LabError("COMPARE_NEEDS_TWO", "对比至少需要两个运行")
    if len(picked) > 10:
        raise LabError("COMPARE_TOO_MANY", "最多可对比 10 个实验")
    if any(not all(SAFE_NAME_RE.fullmatch(part) for part in name.split("/")) or name.count("/") > 1 for name in picked):
        raise LabError("COMPARE_NAME_INVALID", "实验名称无效")
    key = str(root) + "|" + "|".join(picked)
    now = time.monotonic()
    cached = _COMPARE_CACHE.get(key)
    if cached and now - cached[0] < 12.0:
        return cached[1]
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    cacheable = True
    for name in picked:
        try:
            detail = describe_run(root, name)
        except LabError as error:
            errors.append({"name": name, "error": str(error)})
            continue
        metrics = detail.get("metrics") or {}
        evaluations = detail.get("evaluations") or []
        config = (
            detail["config"]
            if "config" in detail
            else _overview_config(
                root,
                detail,
                detail.get("job") or {},
                {},
            )
        )
        usage = detail.get("usage") or {}
        if detail.get("status_detail") or usage.get("errors") or (detail.get("sync") or {}).get("sync_error"):
            cacheable = False
        test = None
        test_definitions = config.get("metric_definitions", {})
        for item in reversed(evaluations):
            if item.get("split") == "test" and item.get("complete") is True and item.get("coverage") in (1, None):
                test = item["metrics"]
                test_definitions = (item.get("conditions") or {}).get("metrics", test_definitions)
                break
        val_series = []
        for item in evaluations:
            if item.get("split") != "val" or item.get("complete") is False or not item.get("metrics"):
                continue
            evaluation_id = item.get("evaluation_id")
            if not str(evaluation_id).endswith((":parent-val", ":parent-gate")):
                val_series.append({"id": evaluation_id, "metrics": item["metrics"]})
        rows.append(
            {
                "name": detail["name"],
                "kind": detail.get("kind"),
                "status": detail.get("status"),
                "phase": detail.get("phase"),
                "latest": metrics.get("latest"),
                "val": metrics.get("val"),
                "test": test,
                "val_series": val_series,
                "scenario": config["scenario"],
                "scenario_label": config["scenario_label"],
                "scoring": config["scoring"],
                "metric_definitions": test_definitions,
                "primary_metric": config["primary_metric"],
                "method": config["method"],
                "token_limit": config["token_limit"],
                "usage_incomplete": not usage.get("complete", False),
                "attempts": len(detail.get("attempts") or []),
                "evaluations": len(detail.get("evaluations") or []),
                "tokens": usage.get("display_tokens"),
                "series": [
                    {
                        "attempt": item.get("attempt"),
                        "score": _score_of(item.get("metrics"), config["primary_metric"]),
                    }
                    for item in (detail.get("evaluations") or [])
                ][-40:],
                "updated_at": detail.get("updated_at"),
            }
        )
    payload = {"success": True, "runs": rows, "errors": errors}
    if cacheable and not errors:
        _COMPARE_CACHE[key] = (time.monotonic(), payload)
    return payload


def _short_reason(reason: Any, limit: int = 400) -> str:
    if reason is None:
        return ""
    text = reason if isinstance(reason, str) else json.dumps(reason, ensure_ascii=False)
    text = " ".join(text.split())
    return text[:limit]


def _usage_summary(run_dir: Path) -> dict[str, Any]:
    return _read_archive(run_dir)["usage"]


def _jobs_path(root: Path) -> Path:
    return lab_state_dir(root) / "jobs.json"


def read_jobs(root: Path) -> dict[str, Any]:
    """Read the lab's job registry (one entry per run launched from the lab)."""
    payload = _read_json(_jobs_path(root))
    if isinstance(payload, dict) and isinstance(payload.get("jobs"), dict):
        return payload
    return {"jobs": {}}


def save_jobs(root: Path, payload: dict[str, Any]) -> None:
    # Keep one identity across retries and resumes, even when the job record is rebuilt.
    # Leave pre-upgrade jobs without a UID so existing threads remain readable.
    missing = [(name, job) for name, job in payload["jobs"].items() if "experiment_uid" not in job]
    if missing:
        previous = read_jobs(root)["jobs"]
        for name, job in missing:
            job["experiment_uid"] = previous[name].get("experiment_uid") if name in previous else uuid.uuid4().hex
    _write_json(_jobs_path(root), payload)


def _adopted_descriptor(name: str, job: dict[str, Any]) -> dict[str, Any]:
    return dict(
        container=job["container_id"],
        container_name=job.get("container_name"),
        run_name=name,
        run_dir=job["container_run_dir"],
        image=job.get("image"),
        running=False,
        state="adopted",
        source="adopted",
        volume=None,
        resume_entry=job.get("resume_entry", False),
        started_ts=iso_to_ts(job.get("started_at")),
    )


def _adopted_containers(root: Path) -> list[dict[str, Any]]:
    return [
        _adopted_descriptor(name, job)
        for name, job in read_jobs(root)["jobs"].items()
        if isinstance(job, dict) and job.get("source") == "adopted"
    ]


def adopt_run(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Bind an existing CO-RSI directory to its immutable Docker container ID."""
    name = _safe_name(payload.get("name"), "运行名")
    reference = str(payload.get("container") or "").strip()
    if not reference or reference.startswith("-"):
        raise LabError("CONTAINER_REQUIRED", "需要提供容器名或 ID")
    directory = str(payload.get("run_dir") or "")
    path = PurePosixPath(directory)
    absolute_nonroot = directory.startswith("/") and not directory.startswith("//") and str(path) != "/"
    forbidden_character = "\x00" in directory or "\\" in directory
    if not absolute_nonroot or ".." in path.parts or forbidden_character:
        raise LabError("RUN_DIR_INVALID", "run_dir 必须是容器内非根目录的 POSIX 绝对路径")
    directory = str(path)
    if not _docker_bin():
        raise LabError("DOCKER_MISSING", "Docker 不可用，无法接管容器")
    inspected = _inspect_controlled([reference])
    if len(inspected) != 1:
        raise LabError("CONTAINER_NOT_FOUND", "未找到指定容器")
    item = inspected[0]
    container_id = str(item.get("Id") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", container_id):
        raise LabError("EXECUTION_UNCERTAIN", "Docker 未返回完整容器 ID")
    with _CONTROL_LOCK:
        jobs = read_jobs(root)["jobs"]
        previous = jobs.get(name)
        if previous and (
            previous.get("source"),
            previous.get("container_id"),
            previous.get("container_run_dir"),
        ) == ("adopted", container_id, directory):
            return dict(
                success=True,
                name=name,
                container_id=container_id,
                execution=execution_state(root, name, previous),
                adopted=False,
            )
        if previous or run_directory(root, name).exists() or (container_mirror_root(root) / name).exists():
            raise LabError("RUN_CONFLICT", "运行名已有记录或目录，请换名")
        for existing_name, existing in jobs.items():
            identities = _execution_names(existing_name, existing or {}, None)
            if (
                container_id in identities
                or reference in identities
                or str(item.get("Name") or "").lstrip("/") in identities
            ):
                # Managed pipelines own the whole container, even when paths differ.
                raise LabError("RUN_CONFLICT", "该容器已绑定其他运行")
        job = dict(
            source="adopted",
            run_name=name,
            run_root=str(container_mirror_root(root) / name),
            container_id=container_id,
            container=container_id,
            container_run_dir=directory,
            container_name=str(item.get("Name") or "").lstrip("/"),
            image=(item.get("Config") or {}).get("Image"),
            resume_entry=_framework_run_entry(item),
            status="running" if (item.get("State") or {}).get("Running") else "interrupted",
            started_at=now_iso(),
        )
        descriptor = _adopted_descriptor(name, job)
        descriptor["running"] = bool((item.get("State") or {}).get("Running"))
        with tempfile.TemporaryDirectory(prefix="rsi-adopt-") as temporary:
            staging = Path(temporary) / "run"
            copied = _copy_container_run(descriptor, staging)
            identity = _read_json(staging / RECIPE_IDENTITY) or {}
            if (staging / "archive.jsonl").is_file():
                archive = _read_archive(staging)
                valid = archive.get("run_id") and archive.get("config_recorded") and not archive.get("error")
            else:
                valid = (
                    isinstance(identity, dict) and identity.get("run_id") and isinstance(identity.get("config"), dict)
                )
            if not copied.get("success") or not valid:
                raise LabError("RUN_IDENTITY_INVALID", "目录缺少可读取的 CO-RSI 归档或准备身份")
            mirror = container_mirror_root(root) / name
            with _JOBS_LOCK:
                # Other job writers may have committed while Docker was being read.
                current = read_jobs(root)
                if name in current["jobs"]:
                    raise LabError("RUN_CONFLICT", "运行名已被其他请求登记")
                current["jobs"][name] = job
                save_jobs(root, current)
            # Publish the binding first. A crash before publishing its read-only
            # mirror can then be recovered by the normal synchronizer.
            try:
                shutil.copytree(staging, mirror / "run")
            except OSError as exc:
                try:
                    _write_json(
                        mirror / MIRROR_META_NAME,
                        dict(sync_error=str(exc), attempted_at=now_iso()),
                    )
                except OSError:
                    pass  # The committed binding is sufficient to retry synchronization.
        _invalidate_overview(root)
        return dict(
            success=True,
            name=name,
            container_id=container_id,
            execution=execution_state(root, name, job),
            adopted=True,
        )


def _log_files(run_root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    candidates: list[tuple[str, Path]] = []
    for label, relative in (
        ("lab-prepare.log", "logs/lab-prepare.log"),
        ("lab-init.log", "logs/lab-init.log"),
        ("lab-run.log", "logs/lab-run.log"),
    ):
        candidates.append((label, run_root / relative))
    for label, relative in (
        ("runtime.log", "experiment/run/logs/runtime.log"),
        ("runtime.log", "run/logs/runtime.log"),
        ("runtime.log", "logs/runtime.log"),
        ("run.log", "run.log"),
    ):
        candidates.append((label, run_root / relative))
    seen: set[Path] = set()
    for label, path in candidates:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        rows.append({"name": label, "path": str(path), "size": size})
    return rows


def _resolve_log_path(run_root: Path, requested: str) -> Path:
    for row in _log_files(run_root):
        if row["name"] == requested:
            return Path(row["path"])
    raise LabError("LOG_NOT_FOUND", f"没有这个日志文件：{requested}")


def tail_log(run_root: Path, name: str, offset: int = 0, max_bytes: int = 65536) -> dict[str, Any]:
    """Read a bounded slice of one run log, following the given byte offset."""
    path = _resolve_log_path(run_root, name)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise LabError("LOG_UNREADABLE", str(exc)) from exc
    start = max(0, min(offset, size))
    if size - start > max_bytes:
        start = size - max_bytes
    with path.open("rb") as handle:
        handle.seek(start)
        chunk = handle.read()
    return {
        "success": True,
        "name": name,
        "path": str(path),
        "size": size,
        "offset": start,
        "next_offset": size,
        "content": chunk.decode("utf-8", "replace"),
        "truncated": start > offset,
    }


def _prepared_config(run_root: Path) -> Path:
    managed = run_root / "experiment" / "reports" / "experiment.yaml"
    return managed if managed.is_file() else run_root / "input" / "resolved-experiment.yaml"


def _phase(
    run_root: Path,
    run_dir: Path | None,
    status: str,
    archive: dict[str, Any],
    job: dict[str, Any] | None,
) -> dict[str, Any]:
    experiment = _prepared_config(run_root)
    if not experiment.is_file() and (run_root / "input" / "artifact.json").is_file():
        experiment = run_root / "input" / "recipe.yaml"
    limits = {"max_attempts": archive.get("max_attempts")}
    if experiment.is_file():
        try:
            resolved = load_mapping(experiment)[0]
        except OSError:
            resolved = {}
        loop = resolved.get("loop") if isinstance(resolved.get("loop"), dict) else {}
        limits["max_attempts"] = _int_or_none(loop.get("max_attempts"))
    attempts = len(archive.get("attempt_order") or [])
    progress = archive.get("round_progress") or {}
    parallel = progress.get("mode") == "parallel" or archive.get("optimization_flow") in (
        "tree_exploration",
        "artifact_group",
    )
    if progress:
        attempts = progress.get("current_round", 0)
    elif parallel:
        rounds = set()
        for ident in archive.get("attempt_order") or []:
            match = re.match(r"attempt-(\d+)(?:-|$)", ident)
            if match:
                rounds.add(match.group(1))
        attempts = len(rounds)
    labels = {
        "preparing": "准备输入",
        "stopped": "已停止",
        "stopping": "停止中",
        "interrupted": "执行已中断",
        "initializing": "初始化",
        "running": "运行中",
        "completed": "已结束",
        "archived": "归档副本",
        "failed": "运行失败",
        "no_log": "尚未开始",
        "unknown": "待确认",
    }
    label = labels.get(status, status)
    if status == "running":
        step = (job or {}).get("current_step")
        if step == "prepare":
            label = "运行中 · 准备输入"
        elif step == "init":
            label = "运行中 · 初始化"
        elif attempts:
            label = f"运行中 · 第 {attempts} 轮" + ("并行优化" if parallel else "优化")
            unfinished = (row for row in reversed(archive.get("calls") or []) if not row.get("finished_at"))
            active = next((row.get("stage") for row in unfinished), None)
            if parallel and active:
                label += " · " + STAGE_LABELS.get(active, active)
    return {
        "label": label,
        "attempts_started": attempts,
        "round_progress": progress,
        "max_attempts": limits["max_attempts"],
        "current_calls": [row["call_id"] for row in archive.get("calls") or [] if not row.get("finished_at")],
        "concurrency": _effective_concurrency(archive),
        "has_preparation": any(
            (run_root / folder / "recipe.yaml").is_file() for folder in ("input", "experiment/input")
        ),
        "has_run_dir": bool(run_dir and (run_dir / "archive.jsonl").is_file()),
    }


def call_record(root, name, call_id, part="input", offset=0, max_bytes=65536):
    """Read a bounded raw JSON page for one archive-bound call; no model execution."""
    if part not in ("input", "result", "logs") or offset < 0 or not 1 <= max_bytes <= 65536:
        raise LabError("CALL_RECORD_INVALID", "调用记录类型或分页参数不正确")
    run_root, container = resolve_run_root(root, name)
    pairs = discover_run_dirs(run_root)
    if not pairs:
        raise LabError("RUN_NOT_FOUND", "未找到正式归档")
    run_dir = pairs[0][1]
    reference = None
    wanted = f"call:{call_id}:" + ("identity" if part == "input" else "terminal")
    for event in records.events(run_dir):
        if part == "logs":
            if event.get("call_id") != call_id:
                continue
            for artifact in event.get("artifacts", []):
                if artifact.get("path", "").endswith("/agentic-session.json"):
                    reference = artifact
                    break
        elif (event.get("metadata") or {}).get("key") == wanted:
            reference = next(iter(event.get("artifacts") or []), None)
    if reference is None:
        return dict(success=True, text="该调用的记录尚未产生", next_offset=0, has_more=False)
    if not re.fullmatch(r"[0-9a-f]{64}", str(reference.get("sha256", ""))):
        raise LabError("CALL_RECORD_INVALID", "记录哈希格式不正确")
    relative = Path(reference["path"])
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or not (run_dir / relative).resolve().is_relative_to(run_dir.resolve())
    ):
        raise LabError("CALL_RECORD_INVALID", "记录引用越界")
    path = run_dir / relative
    if not path.is_file() and container:
        # Lazy immutable artifacts live outside the periodically replaced mirror.
        path = run_root / "call-records" / reference["sha256"]
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".partial-" + str(threading.get_ident()))
            try:
                remote = f"{container['container']}:{container['run_dir'].rstrip('/')}/{relative.as_posix()}"
                done = subprocess.run(
                    [_docker_bin(), "cp", remote, str(temporary)],
                    capture_output=True,
                    timeout=45,
                    check=False,
                )
                if done.returncode:
                    raise LabError("CALL_RECORD_UNAVAILABLE", "暂时无法读取调用产物")
                records.verify_file(temporary, reference["sha256"])
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    records.verify_file(path, reference["sha256"])
    with path.open("rb") as stream:
        stream.seek(offset)
        raw = stream.read(max_bytes)
        end = stream.tell()
    return dict(
        success=True,
        text=raw.decode("utf-8", "replace"),
        offset=offset,
        next_offset=end,
        has_more=end < path.stat().st_size,
        size=path.stat().st_size,
        part=part,
    )


_GAME_SPEC = importlib.util.spec_from_file_location("rsi_lab_game", Path(__file__).with_name("rsi_lab_game.py"))
game_replays = importlib.util.module_from_spec(_GAME_SPEC)
_GAME_SPEC.loader.exec_module(game_replays)


_SCOPE_ITEM = re.compile(r"[\w./*-]+")


def display_bindings(bindings):
    """Keep the Lab's short labels separate from the archive projection."""
    values = dict(bindings)
    editable = values.pop("editable", None)
    if values.pop("frozen", False):
        values["scope"] = "冻结评估（不可编辑）"
    elif editable is not None:
        values["scope"] = _scope_label(editable)
    return values


def _scope_label(items):
    if not items:
        return "无可编辑项"
    if len(items) <= 6 and all(_SCOPE_ITEM.fullmatch(item) for item in items):
        labels = "、".join(items)
        if len(labels) <= 48:
            return f"可编辑：{labels}"
    return f"{len(items)} 条可编辑规则"


def _failed_evaluation(run_dir, evaluation_id):
    """Read only the committed report referenced by this failure, including its digest."""
    for event in records.events(run_dir):
        if event.get("kind") != "evaluation_recorded" or event.get("evaluation_id") != evaluation_id:
            continue
        for ref in reversed(event.get("artifacts") or []):
            if not ref["path"].startswith("evaluations/"):
                continue
            fact = records.artifact(run_dir, ref)
            if fact.get("kind") != "report":
                continue
            report = fact["report"]
            if report["evaluation_id"] == evaluation_id and report["run_id"] == event["run_id"]:
                return report
            break
        break
    return None


def _facility_guidance(run_dir, evaluation_id):
    try:
        report = _failed_evaluation(run_dir, evaluation_id) if run_dir else None
        for item in (report or {}).get("items", []):
            fatal = next((call for call in item["calls"] if call.get("fatal")), None)
            if not fatal and item.get("failure_kind") not in ("facility", "configuration"):
                continue
            stage = item.get("failed_stage") or (fatal or {}).get("stage")
            label = {"grade": "判分", "execute": "执行"}.get(stage, "评估")
            limit = report["conditions"].get({"grade": "grading_timeout", "execute": "execution_timeout"}.get(stage))
            if fatal and fatal.get("error") == "timeout":
                label += "超时" + (f"（{limit} 秒）" if limit else "")
            else:
                label += "失败"
            role = {"parent-val": "父本验证", "candidate-val": "候选验证", "baseline": "基线验证"}.get(
                evaluation_id.split(":")[-1], "评估"
            )
            return dict(
                code="archived_failure",
                evaluation_id=evaluation_id,
                stage=stage,
                message=f"{role}（{evaluation_id}）{label}，已判分 {report['valid']}/{report['planned']} 题。"
                "直接恢复会复用失败报告。可检查轮末记录，或用新名称重新启动实验。",
            )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return dict(code="unverified", message="无法核实失败评估的归档。请重新载入产物，检查运行日志及归档完整性。")


def _current_run_error(run_dir, job, run_id):
    """CLI output can replace the evaluation ID with a user-facing failure reason."""
    since = iso_to_ts(job.get("started_at"))
    if not run_dir or not run_id or since is None:
        return ""
    if (run_dir / "logs/runtime.log").is_symlink():
        return ""
    for entry in reversed(_scan_runtime_log(run_dir)["entries"]):
        if entry.get("source") != "corsi" or entry.get("run_id") != run_id:
            continue
        if entry.get("event") == "run_error":
            at = iso_to_ts(entry.get("time"))
            return str(entry.get("message") or "") if at is not None and at >= since else ""
    return ""


def _recovery_guidance(run_dir, job, execution, archive):
    """Describe known blockers without dispatching work or changing any run data."""
    if not job or job.get("kind") in ("artifact", "model") or job.get("runner") == "cannbench-product":
        return None
    status = execution["status"]
    if status in ("running", "stopping"):
        return None
    if status == "unknown":
        return dict(code="unknown", message="无法确认执行状态。请检查原进程或容器，重新载入产物后再试。")
    result = archive.get("result")
    reason = (result or {}).get("reason")
    if reason == "evaluation_incomplete":
        return dict(
            code="evaluation_incomplete",
            message="冻结评测已归档，部分样本未完成。原目录恢复会复用该结果，请检查停止原因和预算后新建实验。",
        )
    audit_error = _final_evaluation_failure(archive)
    if audit_error:
        return dict(code="no_coverage", message=audit_error)
    error = ""
    if status in ("failed", "interrupted"):
        error = _current_run_error(run_dir, job, archive.get("run_id")) or str(
            job.get("error") or execution.get("error") or ""
        )
    uncertain = r"termination unconfirmed|termination (?:is not confirmed|proof is incomplete)|ExecutionUncertain"
    if re.search(uncertain, error, re.I):
        return dict(code="uncertain", message="上次执行未确认退出。请先核对原任务是否已停止，再考虑从检查点接续。")
    if re.search(
        r"Run identity changed|Selected implementation changed|Frozen (?:LiteAgent implementation|experiment operation)"
        r" changed|Prepared (?:Recipe|Benchmark dataset file|dataset manifest) changed|Benchmark data plan changed",
        error,
    ):
        return dict(code="identity", message="配置、实现或输入与原运行不一致。请核对变动，按当前配置新建实验。")
    match = re.search(r"Shared evaluation facility failed: ([\w.:-]+)", error)
    if match:
        return _facility_guidance(run_dir, match[1])
    expired = result is None and archive.get("run_deadline") is not None and time.time() >= archive["run_deadline"]
    if reason in ("budget_exhausted", "deadline") or expired:
        label = "运行总时限已到" if expired or reason == "deadline" else "运行预算已耗尽"
        return dict(code="limit", message=f"{label}。请在新实验中调整限制，原目录恢复不会重置额度。")
    if not run_dir and status == "failed" and job.get("current_step") == "prepare":
        return dict(code="prepare", message="准备阶段失败，尚无运行归档。请检查准备日志，修正配置后新建实验。")
    return None


def require_experiment(root: Path, name: str, expected: str | None) -> None:
    """A legacy archive can have no UID. A missing query parameter means initial discovery."""
    if expected is None:
        return
    job = read_jobs(root)["jobs"].get(name) or {}
    if (job.get("experiment_uid") or "") != ("" if expected == "legacy" else expected):
        raise LabError("EXPERIMENT_CHANGED", "原实验已移除，请重新选择实验。")


def describe_run(root: Path, name: str, refresh: bool = False, *, read_only: bool = False) -> dict[str, Any]:
    """Return the full read model the lab UI shows for one run."""
    run_root, container = resolve_run_root(root, name, refresh=refresh)
    if container is not None:
        name = str(container["run_name"])
    if not run_root.is_dir():
        raise LabError("RUN_NOT_FOUND", f"运行目录不存在：{run_root}")
    run_dir = run_root / "run"
    if not (run_dir / "archive.jsonl").is_file():
        nested = discover_run_dirs(run_root)
        if nested:
            label, run_dir = nested[0]
            if not name.endswith(label.split("/")[-1]):
                name = label
        else:
            run_dir = None
    jobs = read_jobs(root).get("jobs", {})
    job = jobs.get(name) or jobs.get(run_root.name)
    is_cannbench = (job or {}).get("runner") == "cannbench-product"
    local_model = _local_model_module()
    if not read_only and (job or {}).get("status") == "stopping" and (root, name) not in _STOPPING:
        try:
            stop_run(root, name)
        except LabError as exc:
            if exc.code != "STOP_UNCONFIRMED":
                raise
    execution = _run_execution(root, name, job, container, run_dir)
    terminal_sync = None
    if not read_only and container and execution["status"] == "exited":
        terminal_sync = _sync_exited_archive(root, name, job, container)
        mirrored = run_root / "run"
        if (mirrored / "archive.jsonl").is_file():
            run_dir = mirrored
    if run_dir is None:
        status = (
            "preparing"
            if any((run_root / folder / "recipe.yaml").is_file() for folder in ("input", "experiment/input"))
            else "no_log"
        )
        archive = dict(
            attempt_order=[],
            attempts={},
            evaluations=[],
            versions=[],
            promoted=[],
            calls=[],
            events=[],
            result=None,
            concurrency=None,
        )
    else:
        archive = _read_archive(run_dir)
        status = "unknown"
    if is_cannbench:
        archive.update(_cannbench_runner().read_projection(sys.modules[__name__], run_root))
    else:
        local_model.apply_describe_projection(_self_module(), run_root, job, archive)
    needs_projection = is_cannbench and refresh and not archive.get("run_id")
    if needs_projection and execution["status"] not in ("running", "stopping"):
        try:
            archive.update(_cannbench_runner().restore_projection(sys.modules[__name__], root, run_root))
        except (LabError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            archive["error"] = "暂时无法读取 CANNBench 归档卷"
    result = archive.get("result")
    status, execution, usage = _run_display_state(
        root,
        name,
        job,
        archive,
        execution,
        sync_error=(terminal_sync or {}).get("error")
        or (_read_mirror_meta(run_root).get("sync_error") if container is not None else None),
        exit_synced=(terminal_sync or {}).get("success") is True,
        read_only=read_only,
    )
    for call in archive.get("calls") or []:
        if not call.get("finished_at") and execution["status"] not in ("running", "stopping"):
            call["status"] = "interrupted" if execution["status"] in ("stopped", "interrupted", "failed") else "unknown"
        for worker in call.get("workers") or []:
            if worker["status"] in ("running", "waiting", "unknown") and execution["status"] not in (
                "running",
                "stopping",
            ):
                worker["last_observed_status"] = worker["status"]
                worker["status"] = (
                    "interrupted" if execution["status"] in ("stopped", "interrupted", "failed") else "unknown"
                )
    for attempt in archive.get("attempts", {}).values():
        if not attempt.get("finished_at") and execution["status"] not in ("running", "stopping"):
            attempt["status"] = (
                "interrupted" if execution["status"] in ("stopped", "interrupted", "failed") else "unknown"
            )
    sync = (
        _read_mirror_meta(run_root)
        if container is not None
        else dict(refreshed_at=now_iso(), sync_error=archive.get("error"))
    )
    report_payload = _published_report(run_root)
    if isinstance(report_payload, dict):
        evaluation_conditions = {
            item["evaluation_id"]: {
                key: item["conditions"][key] for key in ("primary_metric", "metrics") if key in item["conditions"]
            }
            for item in report_payload.get("evaluations", [])
            if isinstance(item.get("conditions"), dict)
        }
        for item in archive.get("evaluations", []):
            if item["evaluation_id"] in evaluation_conditions:
                item["conditions"] = evaluation_conditions[item["evaluation_id"]]
    selected_version = archive.get("selected_version") or (result or {}).get("selected_version")
    score_evaluations = archive.get("evaluations") or []
    if selected_version:
        score_evaluations = records.retained_evaluations(score_evaluations, selected_version)
    metrics = {
        "latest": score_evaluations[-1]["metrics"] if score_evaluations else None,
        "test": next(
            (
                item["metrics"]
                for item in reversed(score_evaluations)
                if item.get("split") == "test" and item.get("complete") is True
            ),
            None,
        ),
        "val": next(
            (
                item["metrics"]
                for item in reversed(score_evaluations)
                if item.get("split") == "val" and item.get("complete") is True
            ),
            None,
        ),
    }
    phase = _phase(run_root, run_dir, status, archive, job)
    local_model.apply_describe_phase(_self_module(), run_root, run_dir, status, archive, job, phase)
    if is_cannbench:
        phase["max_attempts"] = ((_read_json(run_root / "input" / "artifact.json") or {}).get("overrides") or {}).get(
            "max_attempts"
        )
        phase["has_run_dir"] = bool(archive.get("run_id"))
        if status == "running":
            active = next(
                (
                    row.get("stage")
                    for row in reversed(archive.get("calls", []))
                    if row.get("status") in ("running", "processing")
                ),
                None,
            )
            if active:
                phase["label"] = "运行中 · " + STAGE_LABELS.get(active, active)
            elif not archive.get("evaluations"):
                phase["label"] = "运行中 · 准备输入与基线评测"
    if container is not None and phase.get("max_attempts") is None and container.get("max_attempts"):
        phase["max_attempts"] = container["max_attempts"]
    config = _overview_config(root, {"name": name, "run_root": str(run_root), "run_dir": run_dir}, job or {}, {})
    for key, value in display_bindings(archive.get("bindings") or {}).items():
        if not config.get(key):
            config[key] = value
    prepared = archive.get("benchmark_summary") or {}
    if prepared.get("counts"):
        config["counts"] = prepared["counts"]
    elif not config.get("counts") and isinstance(report_payload, dict):
        config["counts"] = report_payload.get("task_counts")
    for key in ("primary_metric", "metric_definitions"):
        if not config.get(key) and prepared.get(key):
            config[key] = prepared[key]
    if not config.get("method"):
        config["method"] = archive.get("optimization_flow")
    config["round_limit"] = _round_limit(config)
    if status == "completed" and result and result.get("reason") in ("attempt_limit", "epoch_limit"):
        count = phase.get("attempts_started")
        if count and count == config["round_limit"]:
            phase["round_summary"] = "已完成计划轮次"
            attempts = archive.get("attempts") or {}
            if len(attempts) == count and all(a.get("reason") == "perfect_minibatch" for a in attempts.values()):
                phase["round_summary"] += f" · {count} 轮采样均满分，未生成新候选"
            phase["label"] = phase["round_summary"]
    guidance = _recovery_guidance(run_dir, job, execution, archive)
    return {
        "success": True,
        "name": name,
        "experiment_uid": (job or {}).get("experiment_uid"),
        "run_root": str(run_root),
        "kind": "container" if container is not None else "host",
        "container": container,
        "host_root": str(run_directory(root, name)),
        "run_dir": str(run_dir) if run_dir else None,
        "status": status,
        "status_detail": execution.get("error") or "",
        "stop_requested": (job or {}).get("status") == "stopping",
        "execution": execution,
        "experiment_status": "finished" if result is not None else "unfinished",
        "sync": sync,
        "calls": archive.get("calls") or [],
        "recovery": guidance,
        "resume_available": bool(
            not guidance
            and run_dir
            and (job or {}).get("kind") not in ("artifact", "model")
            and (
                execution["status"] in ("stopped", "interrupted", "failed")
                or container is None
                and _is_checkpoint_branch(run_dir)
                and status != "running"
            )
            and result is None
            and (
                (job and job.get("experiment"))
                or (container and container.get("resume_entry"))
                or container is None
                and _is_checkpoint_branch(run_dir)
            )
        ),
        "checkpoint_available": bool(run_dir and (run_dir / RECIPE_IDENTITY).is_file()),
        "latest_checkpoint": archive.get("latest_checkpoint"),
        "source_checkpoint": archive.get("source_checkpoint"),
        "observation_status": archive.get("observation_status"),
        "phase": phase,
        "cannbench_resume": is_cannbench
        and _cannbench_runner().can_resume(sys.modules[__name__], archive, job, execution["status"]),
        "model_resume": local_model.can_resume_run(_self_module(), archive, job, execution["status"]),
        "config": config,
        "run_id": archive.get("run_id"),
        "attempts": [archive["attempts"][key] for key in archive.get("attempt_order") or []],
        "evaluations": archive.get("evaluations") or [],
        "evaluation_progress": archive.get("evaluation_progress") or [],
        "group_series": archive.get("group_series") or [],
        "round_progress": archive.get("round_progress"),
        "selected_version": selected_version,
        "optimization_flow": archive.get("optimization_flow"),
        "evolution_tree": archive.get("evolution_tree"),
        "game_replay": game_replays.status(run_dir, archive),
        "versions": archive.get("versions") or [],
        "promoted": archive.get("promoted") or [],
        "runtime_keys": archive.get("runtime_keys") or [],
        "events": archive.get("events") or [],
        "usage": usage,
        "metrics": metrics,
        "logs": _log_files(run_root),
        "job": job,
        "error": job.get("error") if isinstance(job, dict) else None,
        "gepa": job.get("gepa") if isinstance(job, dict) else None,
        "result": (
            (_read_json(run_root / "result.json") or result)
            if (job or {}).get("kind") in ("artifact", "model")
            else result
        ),
        "report": report_payload if isinstance(report_payload, dict) else None,
        "archive_error": archive.get("error"),
        "updated_at": (archive.get("events") or [{}])[-1].get("at"),
    }


def _safe_name(raw: Any, label: str) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        raise LabError("NAME_REQUIRED", f"需要提供{label}")
    if not SAFE_NAME_RE.match(text):
        raise LabError(
            "NAME_INVALID",
            f"{label}只能包含小写字母、数字、点、下划线和连字符，且以字母或数字开头：{text}",
        )
    return text


safe_name = _safe_name


def _validate_operator_stage(name: str) -> str:
    if name not in STAGES:
        raise LabError("STAGE_INVALID", f"不支持的算子阶段：{name}")
    return name


def _has_gepa(operators: dict[str, Any]) -> bool:
    return any(_describe_operator(binding) in GEPA_OPERATORS for binding in operators.values())


def _validate_gepa(operators: dict[str, Any]) -> None:
    if _has_gepa(operators) and _describe_operator(operators.get("optimize")) != "gepa_instruction":
        raise LabError(
            "GEPA_MUTATOR_REQUIRED",
            "GEPA 需要 gepa_instruction 变异算子。请选择该算子，或继承已配置 GEPA 的模板。",
        )


def _yaml_config_lines(mapping: dict[str, Any], indent: int) -> list[str]:
    lines = []
    prefix = " " * indent
    for key, value in mapping.items():
        if isinstance(value, dict) and value:
            lines.append(f"{prefix}{key}:")
            lines.extend(_yaml_config_lines(value, indent + 2))
        else:
            lines.append(f"{prefix}{key}: {json.dumps(value, ensure_ascii=False)}")
    return lines


def _parse_experiment_yaml(content: Any, *, root=None) -> dict[str, Any]:
    if not isinstance(content, str) or not content.strip() or len(content.encode("utf-8")) > 256 * 1024:
        raise LabError("TEMPLATE_SIZE", "模板须为非空文件，大小不超过 256 KB")
    if root is not None and _has_scope_query(root):
        response = framework_json(root, _PARSE_EXPERIMENT, payload=content)
        if "error" in response:
            raise LabError("TEMPLATE_YAML", response["error"])
        return response["document"]
    yaml = _yaml_module()
    if yaml is None:
        raise LabError("TEMPLATE_YAML", "当前 Gateway 缺少 YAML 解析组件")

    class TemplateLoader(yaml.SafeLoader):
        pass

    def unique_mapping(loader, node):
        pairs = loader.construct_pairs(node)
        result = {}
        for key, value in pairs:
            if not isinstance(key, str) or key in result:
                raise LabError("TEMPLATE_YAML", "模板映射键须为唯一字符串")
            result[key] = value
        return result

    TemplateLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, unique_mapping)
    try:
        loader = TemplateLoader(content)
        try:
            config = loader.get_single_data()
        finally:
            loader.dispose()
        json.dumps(config, allow_nan=False)
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        line = f"第 {mark.line + 1} 行，第 {mark.column + 1} 列：" if mark else ""
        raise LabError("TEMPLATE_YAML", line + "无法解析实验 YAML，请检查格式和字段值") from None
    if not isinstance(config, dict):
        raise LabError("TEMPLATE_YAML", "实验模板须为 YAML 映射")
    return config


parse_experiment_yaml = _parse_experiment_yaml


def import_experiment_template(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    filename = str(payload.get("filename") or "")
    content = payload.get("content")
    if Path(filename).suffix.lower() not in (".yaml", ".yml") or not isinstance(content, str):
        raise LabError("TEMPLATE_FILE", "请选择 YAML 格式的实验模板")
    config = _parse_experiment_yaml(content, root=root)
    _reject_yaml_credentials(config)
    imports = _workspace_config_dir(root, "imports")
    rendered = content
    stem = re.sub(r"[^a-z0-9_-]+", "-", Path(filename).stem.lower()).strip("-_")[:45] or "template"
    target = imports / f"{stem}-{hashlib.sha256(rendered.encode()).hexdigest()[:12]}.yaml"
    imports.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="_import-", suffix=".yaml", dir=imports, delete=False
    ) as stream:
        draft = Path(stream.name)
        stream.write(rendered)
    try:
        resolved = resolve_experiment(root, draft.relative_to(root).as_posix())["config"]
        benchmark = (resolved.get("evaluation") or {}).get("benchmark") or resolved.get("benchmark")
        name = (benchmark.get("use") or benchmark.get("name")) if isinstance(benchmark, dict) else None
        if not isinstance(name, str) or not name.strip():
            raise LabError("TEMPLATE_SCHEMA", "模板须具有有效的 Benchmark 引用")
        _check_yaml_schema(root, draft)
        os.replace(draft, target)
    finally:
        draft.unlink(missing_ok=True)
    return {"success": True, "template": target.relative_to(root).as_posix(), "benchmark": name}


_PARSE_EXPERIMENT = """
import json
import sys
from corsi.application.recipe.composition import read_document

try:
    value = read_document("preview.yaml", content=json.load(sys.stdin).encode("utf-8"))[1]
except ValueError as error:
    print(json.dumps({"error": str(error)}, ensure_ascii=True))
else:
    print(json.dumps({"document": value}, ensure_ascii=True))
"""


_COMPOSE_TEMPLATES = """
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from corsi.application.experiment import load_experiment

def compose(path):
    try:
        return path, {"config": load_experiment(path)["config"]}
    except (ValueError, OSError) as error:
        return path, {"error": str(error)}
with ThreadPoolExecutor(max_workers=4) as pool:
    responses = dict(pool.map(compose, json.load(sys.stdin)))
print(json.dumps(responses, ensure_ascii=True))
"""


def _composed_templates(root, paths):
    if not paths:
        return {}
    try:
        return framework_json(root, _COMPOSE_TEMPLATES, payload=[str(path) for path in paths])
    except LabError as error:
        return {str(path): {"error": error.message} for path in paths}


_SCOPE_QUERY = """
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from corsi.application.recipe.scope import query_experiment_scope
from corsi.substrate.process.pythonpath import WorkspaceImportScope

_IMPORT_SCOPE_LOCK = threading.Lock()

def query(request):
    try:
        if not isinstance(request, dict):
            raise TypeError("scope query request must be a mapping")
        template = request.get("template")
        raw_pythonpath = (template or {}).get("pythonpath") if isinstance(template, dict) else None
        if raw_pythonpath is None:
            pythonpath = ()
        elif isinstance(raw_pythonpath, (list, tuple)):
            pythonpath = tuple(raw_pythonpath)
        else:
            raise TypeError("template.pythonpath must be a list or tuple")
        if pythonpath:
            with _IMPORT_SCOPE_LOCK:
                with WorkspaceImportScope(pythonpath):
                    return query_experiment_scope(**request)
        return query_experiment_scope(**request)
    except Exception as error:
        return {"error": str(error)}
with ThreadPoolExecutor(max_workers=4) as pool:
    responses = list(pool.map(query, json.load(sys.stdin)))
print(json.dumps(responses, ensure_ascii=True))
"""

_FROZEN_EVALUATION = """
import json
import sys
from corsi.application.recipe.scope import frozen_evaluation_reason

print(json.dumps(frozen_evaluation_reason(json.load(sys.stdin))))
"""

_FORM_YAML_CHECK = """
import json
import sys
from corsi.application.experiment import load_experiment
from corsi.application.recipe.scope import query_experiment_scope

try:
    loaded = load_experiment(sys.argv[1], content=json.load(sys.stdin).encode("utf-8"))
    value = loaded["config"]
    selection = query_experiment_scope(value, {})["selection"]
    scope = selection["scope"]
except Exception as error:
    print(json.dumps({"error": str(error)}, ensure_ascii=True))
else:
    effective = {key: selection[key] for key in ("operators", "fixed_operator_stages"\
, "orchestrator_use", "orchestrator_config")}
    payload = {"ok": True, "surface": scope, "effective": effective, "warnings": loaded.get("warnings", [])}
    print(json.dumps(payload, ensure_ascii=True))
"""


def _framework_python(root):
    environments = (root / ".venv", root / ".venvs" / "cannbench")
    binary = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return next((str(env / binary) for env in environments if (env / binary).is_file()), sys.executable)


def framework_json(root: Path, script, *args, payload=None):
    python = _framework_python(root)
    pythonpath = str(root)
    if python == sys.executable and not (root / "corsi").is_dir():
        existing = os.environ.get("PYTHONPATH", "")
        parts = [part for part in existing.split(os.pathsep) if part and part != pythonpath]
        if parts:
            pythonpath = os.pathsep.join([pythonpath, *parts])
    env = dict(
        os.environ,
        PYTHONPATH=pythonpath,
        PYTHONDONTWRITEBYTECODE="1",
    )
    try:
        result = subprocess.run(
            [python, "-c", script, *map(str, args)],
            cwd=root,
            env=env,
            input=json.dumps(payload, ensure_ascii=True) if payload is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        if result.returncode:
            raise ValueError("CO-RSI subprocess failed")
        return json.loads(result.stdout.splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        raise LabError("YAML_VALIDATOR", "无法运行 CO-RSI 配置校验，请检查平台 Python 环境") from None


def _check_yaml_schema(root: Path, path: Path, *, content=None, details=False) -> dict[str, Any]:
    if content is None:
        content = path.read_text(encoding="utf-8")
    response = framework_json(root, _FORM_YAML_CHECK, path, payload=content)
    if not response.get("ok"):
        raise LabError("YAML_SCHEMA", str(response.get("error") or "实验配置不符合 CO-RSI 规则")[:400])
    if details:
        return dict(
            surface=response.get("surface", {}),
            effective=_public_selection(response.get("effective", {})),
            warnings=response.get("warnings", []),
        )
    return response.get("surface") or {}


def _workspace_config_dir(root: Path, name: str) -> Path:
    workspace = root / WORKSPACE_CONFIGS
    directory = workspace / name
    if directory.resolve() != directory:
        raise LabError("YAML_PATH", "工作目录不可通过链接指向其他目录")
    return directory


workspace_config_dir = _workspace_config_dir


def _reject_yaml_credentials(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if re.search(
                r"(?:^|_)(?:api_key|access_token|password|secret|authorization)$",
                key,
                re.IGNORECASE,
            ):
                raise LabError("YAML_CREDENTIALS", "请在 API 与模型中配置凭证，实验 YAML 只引用环境变量")
            _reject_yaml_credentials(item)
    elif isinstance(value, list):
        for item in value:
            _reject_yaml_credentials(item)


def _save_config_file(target, content, *, overwrite):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="",
        dir=target.parent,
        prefix="_publish-",
        suffix=".yaml",
        delete=False,
    ) as stream:
        staged = Path(stream.name)
        stream.write(content)
    try:
        if overwrite:
            os.replace(staged, target)
        else:
            try:
                os.link(staged, target)
            except FileExistsError:
                if target.is_symlink() or not target.is_file() or target.read_text(encoding="utf-8") != content:
                    raise LabError(
                        "EXPERIMENT_EXISTS", f"已有同名配置且内容不同，请使用新名称：{target.stem}"
                    ) from None
    finally:
        staged.unlink(missing_ok=True)


def save_experiment_yaml(root: Path, payload: dict[str, Any], *, surface=None) -> dict[str, Any]:
    name = _safe_name(payload.get("name"), "实验名")
    content = payload.get("content")
    config = _parse_experiment_yaml(content, root=root)
    _reject_yaml_credentials(config)
    target_dir = _workspace_config_dir(root, "generated")
    if _has_scope_query(root) and not _is_standalone_workspace(root):
        _check_docker_splits(root, config, target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{name}.yaml"
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="_yaml-",
        suffix=".yaml",
        dir=target_dir,
        newline="",
        delete=False,
    ) as stream:
        draft = Path(stream.name)
        stream.write(content)
    try:
        resolved = resolve_experiment(root, draft.relative_to(root).as_posix())
        if models.registry.get():
            models.registry.get().validate_experiment(resolved["config"])
        if surface is None:
            surface = _check_yaml_schema(root, draft)
        if payload.get("action") == "validate-yaml":
            return {"success": True, "validated": True, "surface": surface}
        _save_config_file(target, content, overwrite=bool(payload.get("overwrite")))
        path = target.relative_to(root).as_posix()
        return {
            "success": True,
            "path": path,
            "absolute_path": str(target),
            "content": content,
            "chain": [*resolved["chain"][:-1], path],
        }
    finally:
        draft.unlink(missing_ok=True)


def _paper_config(root, destination, name, settings):
    template = _config_path(root, _paper_template(root).as_posix())
    recipe, _ = load_mapping(template)
    recipe["name"] = name
    paper = os.path.relpath(template.parent / "seed", destination).replace(os.sep, "/")
    recipe["target"]["source"] = paper
    recipe["evaluation"]["benchmark"]["config"]["paper"] = paper
    model = settings.get("paper_model")
    endpoint = settings.get("paper_endpoint")
    try:
        parsed = urlsplit(endpoint) if isinstance(endpoint, str) else None
        valid = (
            parsed
            and parsed.scheme in ("http", "https")
            and parsed.hostname
            and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
        )
    except ValueError:
        valid = False
    if not isinstance(model, str) or not model.strip() or not valid:
        raise LabError("PAPER_MODEL", "请填写论文 Worker 模型和 HTTP(S) API 地址")
    recipe["worker"]["model_name"] = model
    recipe["worker"]["client"]["config"].update(model=model, api_base=endpoint)
    loop = recipe["loop"]
    for key in ("max_attempts", "token_limit", "max_operator_calls", "max_active_workers"):
        value = settings.get(key)
        if value is None:
            continue
        minimum = 1 if key in ("max_operator_calls", "max_active_workers") else 0
        if type(value) is not int or value < minimum:
            raise LabError("PAPER_LIMIT", f"{key} 超出允许范围")
        if key == "max_attempts":
            loop[key] = value
        elif key == "token_limit":
            loop.setdefault("budget", {})[key] = value
        else:
            quotas = loop.setdefault("scheduling", {}).setdefault("quotas", {})
            if key == "max_operator_calls":
                quotas.setdefault("search", {})["frontier"] = value
            else:
                quotas.setdefault("compute", {})["slots"] = value
    return recipe


def _paper_config_path(root, identifier):
    path = _config_path(root, identifier)
    if path.parent != _workspace_config_dir(root, "paper"):
        raise LabError("PAPER_PATH", "请从官方论文模板生成配置")
    recipe = _parse_experiment_yaml(path.read_text(encoding="utf-8"))
    try:
        worker = recipe["worker"]["client"]["config"]
        loop = recipe["loop"]
        settings = {
            **loop.get("budget", {}),
            "max_attempts": loop["max_attempts"],
            "paper_model": worker["model"],
            "paper_endpoint": worker["api_base"],
        }
        quotas = (loop.get("scheduling") or {}).get("quotas") or {}
        if "frontier" in (quotas.get("search") or {}):
            settings["max_operator_calls"] = quotas["search"]["frontier"]
        if "slots" in (quotas.get("compute") or {}):
            settings["max_active_workers"] = quotas["compute"]["slots"]
    except (KeyError, TypeError) as exc:
        raise LabError("PAPER_RECIPE", "论文配置缺少模板字段") from exc
    if recipe != _paper_config(root, path.parent, path.stem, settings):
        raise LabError("PAPER_RECIPE", "论文配置只能调整模型和运行规模，请从官方模板重新生成")
    return path


def _create_paper_experiment(root, payload):
    name = _safe_name(payload.get("name"), "实验名")
    template = _paper_template(root).as_posix()
    if payload.get("base") != template:
        raise LabError("PAPER_PATH", "请选择官方论文模板")
    directory = _workspace_config_dir(root, "paper")
    content = _yaml_module().safe_dump(
        _paper_config(root, directory, name, payload), allow_unicode=True, sort_keys=False
    )
    if payload.get("action") == "preview-yaml":
        return dict(success=True, content=content, preview=True)
    target = directory / f"{name}.yaml"
    _save_config_file(target, content, overwrite=False)
    identifier = _relative_to(root, target)
    return dict(
        success=True,
        path=identifier,
        absolute_path=str(target),
        content=content,
        chain=[template, identifier],
    )


def create_experiment(root: Path, payload: dict[str, Any], *, freeze_preview=False) -> dict[str, Any]:
    """Save a new experiment YAML in the user's run workspace."""
    action = payload.get("action")
    if payload.get("optimization_object") == "artifact" or str(payload.get("base", "")).startswith(ARTIFACT_PREFIX):
        if payload.get("base") == _paper_template(root).as_posix():
            return _create_paper_experiment(root, payload)
        return create_artifact_experiment(root, payload)
    if payload.get("optimization_object") == "model" or _local_model_module().is_model_ref(payload.get("base")):
        return create_model_experiment(root, payload)
    if action in ("validate-yaml", "save-yaml"):
        return save_experiment_yaml(root, payload)
    base_rel = str(payload.get("base") or "").strip()
    if not base_rel:
        raise LabError(
            "BASE_REQUIRED",
            "需要选择模板实验配置（base），例如 examples/searchqa/recipe.yaml",
        )
    base_path = _config_path(root, base_rel)
    name = _safe_name(payload.get("name"), "实验名")
    operators = payload.get("operators") if isinstance(payload.get("operators"), dict) else {}
    counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
    available = {row["name"] for row in list_operators(root)}
    for stage, operator in operators.items():
        _validate_operator_stage(str(stage))
        if not operator or operator == "inherit":
            continue
        if str(operator) not in available:
            raise LabError("OPERATOR_UNKNOWN", f"未知算子：{stage}/{operator}")
    target_dir = _workspace_config_dir(root, "generated")
    unified_scope = _has_scope_query(root)
    lines = [f"name: {name}"]
    if not unified_scope:
        extends = os.path.relpath(base_path, target_dir).replace("\\", "/")
        lines.insert(0, f"extends: {extends}")
    resolved_base = resolve_experiment(root, base_rel)
    inherited = resolved_base["config"]
    if payload.get("optimization_object", "harness") != "harness":
        raise LabError("OBJECT_UNAVAILABLE", "当前场景暂无可用的 Artifact 任务模板")
    requested_scope = payload.get("editable_paths")
    if requested_scope is not None and payload.get("method") != "ahe":
        raise LabError("SCOPE_NOT_SUPPORTED", "所选方法的编辑范围由模板固定")
    explicit_attempts = payload.get("training_mode") == "attempts"
    full = payload.get("counts_mode") == "full"
    benchmark = (inherited.get("evaluation") or {}).get("benchmark") or {}
    if full and (
        benchmark.get("use") not in FULL_POOL_BENCHMARKS or (benchmark.get("config") or {}).get("source") == "local"
    ):
        raise LabError("FULL_POOL_UNSUPPORTED", "该数据集适配器尚未支持自动使用完整题池")
    count_items = [
        f"{split}: {'all' if full else _int_or_none(counts.get(split))}"
        for split in ("train", "val", "test")
        if full or _int_or_none(counts.get(split)) is not None
    ]
    if count_items:
        lines.append("evaluation:")
        lines.append("  benchmark:")
        lines.append("    config:")
        lines.append(f"      counts: {{{', '.join(count_items)}}}")
    loop_lines: list[str] = []
    concurrency = {}
    for key in ("max_operator_calls", "max_active_workers"):
        raw = payload.get(key)
        if raw in (None, ""):
            continue
        if type(raw) is not int or raw < 1:
            raise LabError("CONCURRENCY_INVALID", f"{key} 必须是正整数")
        concurrency[key] = raw
    if "scheduling" in payload and payload["scheduling"] is not None:
        validated_sched = _validate_scheduling(payload["scheduling"])
        if validated_sched:
            import yaml as _yaml_mod

            sched_text = _yaml_mod.safe_dump({"scheduling": validated_sched}, sort_keys=False).strip()
            for sline in sched_text.splitlines():
                loop_lines.append(f"  {sline}")
    elif concurrency:
        loop_lines.append("  scheduling:")
        loop_lines.append("    quotas:")
        if "max_operator_calls" in concurrency:
            loop_lines.append(f"      search: {{frontier: {concurrency['max_operator_calls']}}}")
        if "max_active_workers" in concurrency:
            loop_lines.append(f"      compute: {{slots: {concurrency['max_active_workers']}}}")
    method = str(payload.get("method") or "").strip()
    max_attempts = _int_or_none(payload.get("max_attempts"))
    if max_attempts is not None:
        loop_lines.append(f"  max_attempts: {max_attempts}")
    token_limit = _int_or_none(payload.get("token_limit"))
    if token_limit is not None or "token_limit" in payload:
        loop_lines.append(f"  budget: {{token_limit: {token_limit if token_limit is not None else 'null'}}}")
    if loop_lines:
        lines.append("loop:")
        lines.extend(loop_lines)
    agent_backend = str(payload.get("agent_backend") or "").strip()
    agent_model = str(payload.get("agent_model") or "").strip()
    if agent_backend not in ("", "inherit", *AGENT_BACKENDS):
        raise LabError("AGENT_BACKEND_INVALID", f"不支持的 agent 后端：{agent_backend}")
    cli_backend = agent_backend in ("codex", "workswarm")
    inherited_operators = _operator_bindings(inherited)
    native_layout = (_corsi_root(root) / "application" / "native_methods.py").is_file()
    target = target_dir / f"{name}.yaml"
    selection = None
    if unified_scope and (method or max_attempts != 0):
        selection = _query_scope(root, base_rel, method, expand=bool(method), editable_paths=requested_scope)
        if not selection["available"]:
            raise LabError(
                "SCOPE_NOT_ALLOWED" if requested_scope is not None else "METHOD_INCOMPATIBLE",
                selection["reason"],
            )
    if method:
        if not unified_scope:
            raise LabError("SCOPE_QUERY", "当前 CO-RSI 项目未提供实验范围查询")
        if max_attempts is None:
            max_attempts = selection["loop"]["max_attempts"]
        if max_attempts < 1:
            raise LabError("METHOD_ATTEMPTS", "方法模板需要至少 1 次尝试")
        policy = selection["policy"]
        algorithm = dict(selection["orchestrator_config"])
        fixed = selection["fixed_operator_stages"]
        configured = {stage: binding for stage, binding in selection["operators"].items() if stage not in fixed}
        for stage, choice in operators.items():
            if choice not in (None, "", "inherit"):
                configured[stage] = {"use": choice}
        orchestrator_use = selection["orchestrator_use"]
        if isinstance(orchestrator_use, str) and ":" in orchestrator_use:
            module_name, symbol_name = orchestrator_use.rsplit(":", 1)
            flow = dict(
                module=module_name.strip(),
                name=symbol_name.strip(),
                config=algorithm,
                operators=configured,
            )
        else:
            flow = dict(use=orchestrator_use, config=algorithm, operators=configured)
        lines.extend(_yaml_config_lines({"orchestrator": flow, "scope": policy}, 0))
    if not method:
        bindings = {
            stage: {"use": operators[stage]} for stage in STAGES if operators.get(stage) not in (None, "", "inherit")
        }
        raw_inherited_target = inherited.get("target")
        if isinstance(raw_inherited_target, dict) and raw_inherited_target.get("kind") == "agent":
            inherited_target = raw_inherited_target
        else:
            inherited_target = inherited.get("agent") or {}
        backend = inherited_target.get("backend")
        has_native_strategy = backend == "jiuwenswarm" and bool(inherited.get("scope") or inherited.get("evolution"))
        method_file = _corsi_root(root) / "application/native_methods.py"
        if has_native_strategy and method_file.is_file() and bindings.keys() & {"diagnose", "optimize"}:
            raise LabError("OPERATOR_LOCKED", "该 JiuwenSwarm 模板的诊断和优化由演进策略绑定")
        inherited_rollout = _describe_operator(inherited_operators.get("rollout")) or ""
        if explicit_attempts and inherited_rollout.endswith(".EpochBatchSampler"):
            bindings.setdefault("rollout", {"use": "full_or_random_sampler"})
        effective_operators = {**inherited_operators, **bindings}
        if (inherited.get("orchestrator") or {}).get("use") != "population" and _has_gepa(effective_operators):
            if benchmark.get("use") == "searchqa":
                preset = _operator_bindings(load_mapping(_corsi_root(root) / "algorithm" / "gepa" / "recipe.yaml")[0])
                for stage, binding in preset.items():
                    selected = _describe_operator(bindings.get(stage))
                    previous = _describe_operator(inherited_operators.get(stage))
                    if selected == binding["use"]:
                        bindings[stage] = inherited_operators[stage] if previous == selected else binding
                    elif selected is None and previous != binding["use"]:
                        if stage == "gate" and _has_gepa(inherited_operators):
                            continue
                        bindings[stage] = binding
            _validate_gepa({**inherited_operators, **bindings})
        inherited_mutator = inherited_operators.get("optimize") or {}
        mutator = bindings.get("optimize", inherited_mutator)
        if cli_backend and _describe_operator(mutator) == "agentic_mutator":
            config = {}
            if _describe_operator(inherited_mutator) == "agentic_mutator":
                config = inherited_mutator.get("config") or {}
            backend_config = {**(config.get("agent") or {}), "backend": agent_backend}
            if agent_model:
                backend_config["model"] = agent_model
            bindings["optimize"] = {
                "use": "agentic_mutator",
                "config": {**config, "agent": backend_config},
            }
        if bindings:
            if native_layout:
                lines.extend(_yaml_config_lines({"orchestrator": {"operators": bindings}}, 0))
            else:
                lines.append("operators:")
                lines.extend(_yaml_config_lines(bindings, 2))
    content = "\n".join(lines) + "\n"
    bind_models = payload.get("worker_backend") or models.read(root)["revision"]
    needs_expansion = freeze_preview or unified_scope or action == "preview-yaml" or "num_epochs" in payload
    if needs_expansion or bind_models:
        parent = resolve_experiment(root, base_rel, rebase_to=target_dir)["config"]
        overrides = _parse_experiment_yaml(content)
        overrides.pop("extends", None)
        expanded = _resolved_config(parent, overrides)
        if method:
            expanded["loop"]["max_attempts"] = max_attempts
            expanded["orchestrator"] = overrides.get("orchestrator", {})
            expanded.pop("recipe", None)
            if "worker" in selection:
                expanded_target = expanded.get("target")
                if isinstance(expanded_target, dict) and expanded_target.get("kind") == "agent":
                    expanded["worker"] = selection["worker"]
                else:
                    expanded.setdefault("agent", {})["worker"] = selection["worker"]
        default_attempts = max_attempts is None and not method
        parent_rollout = _describe_operator(_operator_bindings(parent).get("rollout")) or ""
        uses_epoch = bool(parent.get("training") or parent_rollout.endswith(".EpochBatchSampler"))
        if uses_epoch and count_items and default_attempts:
            expanded["loop"]["max_attempts"] = None
        if "num_epochs" in payload:
            epochs = payload["num_epochs"]
            if type(epochs) is not int or epochs < 1:
                raise ValueError("训练周期必须是正整数。")
            if _experiment_method(expanded) != "gepa" or max_attempts == 0:
                raise ValueError("仅 GEPA 优化方案可指定正整数训练周期。")
            expanded["orchestrator"].setdefault("config", {})["num_epochs"] = epochs
        if unified_scope and expanded["loop"]["max_attempts"] == 0:
            expanded["orchestrator"] = dict(use="evaluation", config={}, operators={})
            expanded.pop("scope", None)
            expanded["loop"].pop("stage_overrides", None)
            expanded["loop"].pop("candidate_train", None)
        models.bind_experiment(root, expanded, payload)
        if unified_scope:
            _portable_experiment_inputs(root, expanded, target_dir)
            if not _is_standalone_workspace(root):
                _check_docker_splits(root, expanded, target_dir)
        if models.registry.get():
            models.registry.get().validate_experiment(expanded)
        _reject_yaml_credentials(expanded)
        content = _yaml_module().safe_dump(expanded, allow_unicode=True, sort_keys=False)
        checked = (
            _check_yaml_schema(root, target, content=content, details=True)
            if unified_scope
            else dict(surface={}, effective={}, warnings=[])
        )
        surface = checked["surface"]
        if selection is not None and surface != selection["scope"]:
            raise LabError("SCOPE_CHANGED", "生成的配置与当前模板和方法的编辑范围不一致")
        if action == "preview-yaml":
            return {"success": True, "content": content, "preview": True, **checked}
        return save_experiment_yaml(root, {**payload, "action": "save-yaml", "content": content}, surface=surface)
    return save_experiment_yaml(root, {**payload, "action": "save-yaml", "content": content})


def docker_mount(source: Path, target: str, readonly: bool = False) -> str:
    text = f"type=bind,source={source},target={target}"
    return text + ",readonly" if readonly else text


_IMAGE_PYTHON_CACHE: dict[str, str] = {}
_IMAGE_PYTHON_FALLBACK = "/opt/corsi-env/bin/python"


def _image_python(image: str) -> str:
    """Return an interpreter inside ``image`` that can import ``corsi`` (cached)."""
    identity = docker_text(["image", "inspect", image, "--format", "{{.Id}}"], timeout=5)
    cached = _IMAGE_PYTHON_CACHE.get(identity) if identity else None
    if cached:
        return cached
    docker = _docker_bin()
    if docker:
        probe = (
            "for p in /opt/corsi-env/bin/python /opt/rsi-agents/bin/python "
            "/opt/rsi-agents/bin/python3 python3 python; do "
            'if "$p" -c "import corsi" >/dev/null 2>&1; then printf "%s" "$p"; exit 0; fi; '
            "done; exit 3"
        )
        try:
            result = subprocess.run(
                [
                    docker,
                    "run",
                    "--rm",
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "--entrypoint",
                    "sh",
                    image,
                    "-c",
                    probe,
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            found = (result.stdout or "").strip()
            if result.returncode == 0 and found:
                if identity:
                    _IMAGE_PYTHON_CACHE[identity] = found
                return found
        except (OSError, subprocess.TimeoutExpired):
            pass
    return _IMAGE_PYTHON_FALLBACK


def _uses_managed_experiments(root: Path, run_root: Path) -> bool:
    if not (root / "corsi/application/experiment_run.py").is_file():
        return False
    if (run_root / "experiment" / "input" / "recipe.yaml").is_file():
        return True
    return not (run_root / "run").exists() and not (run_root / "input" / "recipe.yaml").is_file()


_ASSISTANT_PLAN = """
import json
import sys
from corsi.application.plan import build_plan, review_sections

summary = review_sections(build_plan(sys.argv[1], content=json.load(sys.stdin).encode("utf-8")))
print(json.dumps(summary, ensure_ascii=True))
"""


def assistant_plan(root: Path, form, preview):
    """Compile the eight plan sections in the framework process, without exposing raw runtime settings."""
    if not (_corsi_root(root) / "application/plan.py").is_file():
        return None
    if form["optimization_object"] == "artifact":
        if form["base"].startswith(ARTIFACT_PREFIX):
            _, path, manifest = _artifact_template(root, form["base"], execution_mode=form.get("execution_mode"))
            if manifest.get("runner") == "cannbench-product":
                return None
            target = path
        else:
            target = _workspace_config_dir(root, "paper") / (form["name"] + ".yaml")
    else:
        target = _workspace_config_dir(root, "generated") / (form["name"] + ".yaml")
    return framework_json(root, _ASSISTANT_PLAN, target, payload=preview)


def assistant_execution(root: Path, form, image) -> str:
    if form.get("optimization_object") == "artifact":
        if not form["base"].startswith(ARTIFACT_PREFIX):
            return "host"
        _, _, manifest = _artifact_template(root, form["base"], execution_mode=form.get("execution_mode"))
        return "host" if _is_os_light_artifact(manifest) else "container"
    return "host" if _is_standalone_workspace(root) or not (image or DEFAULT_IMAGE) else "container"


def _is_standalone_workspace(root: Path) -> bool:
    return not (root / "corsi").is_dir()


def _standalone_pipeline(
    root: Path,
    run_root: Path,
    experiment_rel: str,
    steps: tuple[str, ...],
    *,
    evaluate_only: bool = False,
    workspace_recipe: bool = False,
    recipe_base=None,
    offline: bool = False,
) -> list[dict[str, Any]]:
    """Build host CLI commands for launching managed runs in an empty/standalone workspace."""
    root = root.resolve()
    run_root = run_root.resolve()
    experiment_dir = run_root / ("run" if workspace_recipe else "experiment")
    cache_dir = (lab_state_dir(root) / "dataset-cache").resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    commands: list[dict[str, Any]] = []
    for step in steps:
        if step == "init":
            continue
        if step == "prepare":
            argv = [
                sys.executable,
                "-m",
                "corsi",
                "prepare",
                "--recipe" if workspace_recipe else "--config",
                str(_config_path(root, experiment_rel)),
                "--output",
                str(experiment_dir),
                "--dataset-cache",
                str(cache_dir),
                "--format",
                "json",
            ]
            if workspace_recipe:
                argv.extend(["--recipe-base-dir", str(recipe_base)])
        elif step == "run":
            action = "evaluate" if evaluate_only else "run"
            argv = [
                sys.executable,
                "-m",
                "corsi",
                action,
                "--resume",
                "--output",
                str(experiment_dir),
                "--dataset-cache",
                str(cache_dir),
                "--format",
                "json",
            ]
            if action == "run":
                argv.append("--audit-final")
        else:
            raise LabError("STEP_INVALID", f"不支持的流水线步骤：{step}")
        if offline:
            argv.append("--offline")
        commands.append(
            {
                "step": step,
                "argv": argv,
                "display": " ".join(_quote(item) for item in argv),
                "log": str(run_root / "logs" / f"lab-{step}.log"),
                "managed": True,
                "host": True,
            }
        )
    return commands


def _pipeline_user(run_root, image):
    """Keep private bind-mounted archives readable by Lab on rootful Linux Docker."""
    if not sys.platform.startswith("linux") or os.getuid() == 0:
        return []
    paths = (run_root, run_root / "run", run_root / "experiment")
    if any(path.exists() and path.stat().st_uid != os.getuid() for path in paths):
        return []
    security = docker_text(["info", "--format", "{{json .SecurityOptions}}"], timeout=5)
    if not security or "rootless" in security or "userns" in security:
        return []
    user = docker_text(["image", "inspect", image, "--format", "{{.Config.User}}"], timeout=5)
    if user is None or user.strip().split(":")[0] not in ("", "0", "root"):
        return []
    return ["--user", f"{os.getuid()}:{os.getgid()}", "--env", "HOME=/tmp"]


def build_pipeline(
    root: Path,
    run_name: str,
    experiment_rel: str,
    image: str,
    env_file: Path | None,
    steps: tuple[str, ...] = PIPELINE_STEPS,
    *,
    evaluate_only: bool = False,
    transfer_from: str | None = None,
    checkpoint_branch: bool = False,
) -> list[dict[str, Any]]:
    """Build the docker commands for one experiment pipeline."""
    image = str(image or "").strip()
    if not image:
        raise LabError("IMAGE_REQUIRED", "容器模式运行需要显式指定镜像（image），或使用零镜像宿主 ACP 路径")
    root = root.resolve()
    config_id = None
    if "prepare" in steps:
        path = _config_path(root, experiment_rel)
        if _has_scope_query(root):
            _check_docker_splits(root, load_mapping(path)[0], path.parent)
        config_id = (PurePosixPath("/opt/corsi") / _relative_to(root, path)).as_posix()
    run_root = run_directory(root, run_name).resolve()
    managed = not checkpoint_branch and _uses_managed_experiments(root, run_root)
    work = docker_mount(run_root, "/work")
    cache_dir = lab_state_dir(root) / "dataset-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    dataset_cache = docker_mount(cache_dir.resolve(), "/cache")
    inputs = []
    for name in (*DOCKER_INPUT_DIRS, "pyproject.toml"):
        if (root / name).exists():
            inputs.extend(("--mount", docker_mount((root / name).resolve(), f"/opt/corsi/{name}", readonly=True)))
    source_mount = []
    if config_id and transfer_from:
        source = PurePosixPath(transfer_from)
        if os.name == "nt" and not Path(transfer_from).exists():
            # Host config resolution gives legacy /work references a Windows
            # drive. Restore the reserved container prefix, never an existing
            # host source, before mapping it back to the Lab workspace.
            portable = Path(transfer_from).as_posix()
            if re.match(r"^[A-Za-z]:/work/", portable):
                source = PurePosixPath(portable[2:])
        if source.is_relative_to("/work") and source != PurePosixPath("/work"):
            relative = source.relative_to("/work")
            host_run = run_directory(root, str(relative))
        else:
            host_run = Path(transfer_from)
        if not (host_run / "archive.jsonl").is_file() and (host_run.parent / "experiment/run/archive.jsonl").is_file():
            host_run = host_run.parent / "experiment/run"
        source_has_metadata = source.name == "run" and source.parent != PurePosixPath("/work")
        if (
            host_run.is_dir()
            and source_has_metadata
            and any(host_run.resolve().is_relative_to(folder.resolve()) for folder in _run_parents(root))
        ):
            # Include the frozen experiment metadata beside run/ for source-method verification.
            source_mount = [
                "--mount",
                docker_mount(host_run.parent.resolve(), str(source.parent), readonly=True),
            ]
    python = _image_python(image)
    stage_source = (
        "runtime=$(mktemp -d /tmp/rsi-lab.XXXXXX); "
        'cp -R /opt/corsi/corsi "$runtime/"; '
        "for p in examples pyproject.toml; do "
        'if test -e "/opt/corsi/$p"; then ln -s "/opt/corsi/$p" "$runtime/"; fi; done; '
        "if test -d /opt/corsi/local_runs/.rsi_lab/configs; then "
        'mkdir -p "$runtime/local_runs/.rsi_lab"; '
        'ln -s /opt/corsi/local_runs/.rsi_lab/configs "$runtime/local_runs/.rsi_lab/configs"; fi; '
        'cd "$runtime"; '
        'export PYTHONPATH="$runtime${PYTHONPATH:+:$PYTHONPATH}"; '
        'exec "$@"'
    )
    entrypoint = ["--entrypoint", "sh", image, "-ec", stage_source, "rsi-lab"]
    docker = _docker_bin() or "docker"
    commands: list[dict[str, Any]] = []
    project = models.storage.project_id(root)
    user = _pipeline_user(run_root, image)
    for step in steps:
        container = f"rsi-step-{project}-{run_name}-{step}"
        docker_run = [
            docker,
            "run",
            "--rm",
            "--init",
            "--sig-proxy=false",
            "--name",
            container,
            "--env",
            "TMPDIR=/tmp",
            "--env",
            "CORSI_EXECUTION_MODE=container",
            "--env",
            "CORSI_ENTRY_SOURCE=lab",
            *user,
        ]
        if managed:
            if step == "init":
                continue  # Experiment Runner owns initialization.
            argv = [
                *docker_run,
                *inputs,
                *source_mount,
                "--mount",
                work,
                "--mount",
                dataset_cache,
            ]
            action = "evaluate" if step == "run" and evaluate_only else step
            command = [
                python,
                "-m",
                "corsi",
                action,
                "--output",
                "/work/experiment",
                "--dataset-cache",
                "/cache",
                "--format",
                "json",
            ]
            if step == "prepare":
                command += ["--config", config_id]
            else:
                command.append("--resume")
                if action == "run":
                    command.append("--audit-final")
            if env_file is not None:
                argv += ["--mount", docker_mount(env_file, "/run/model.env", readonly=True)]
                command = [
                    "uv",
                    "run",
                    "--no-project",
                    "--env-file",
                    "/run/model.env",
                    "--python",
                    python,
                    "sh",
                    "-ec",
                    'export WORKER_MODEL_NAME="${WORKER_MODEL_NAME:-$MODEL_NAME}"; exec "$@"',
                    "rsi-model",
                    *command,
                ]
            argv += [*entrypoint, *command]
        elif step == "prepare":
            # Standalone Recipe runs already have their inputs in the user directory.
            if not (run_root / "input" / "recipe.yaml").is_file():
                raise LabError("RECIPE_MISSING", "缺少原 Recipe，请通过当前框架的官方模板创建实验")
            continue
        elif step == "init":
            argv = [
                *docker_run,
                *inputs,
                "--mount",
                work,
                *entrypoint,
                python,
                "-m",
                "corsi",
                "prepare",
                "--recipe",
                "/work/input/recipe.yaml",
                "--output",
                "/work/run",
                "--format",
                "json",
            ]
        elif step == "run":
            argv = list(docker_run)
            if env_file is not None:
                argv += ["--mount", docker_mount(env_file, "/run/model.env", readonly=True)]
            argv += [
                *inputs,
                "--mount",
                work,
                *entrypoint,
                *(
                    [
                        "uv",
                        "run",
                        "--no-project",
                        "--env-file",
                        "/run/model.env",
                        "--python",
                        python,
                    ]
                    if env_file
                    else [python]
                ),
                "-m",
                "corsi",
                "run",
                "--resume",
                "--output",
                "/work" if checkpoint_branch else "/work/run",
                "--audit-final",
                "--format",
                "json",
            ]
        else:
            raise LabError("STEP_INVALID", f"不支持的流水线步骤：{step}")
        commands.append(
            {
                "step": step,
                "argv": argv,
                "display": " ".join(_quote(item) for item in argv),
                "log": str(run_root / "logs" / f"lab-{step}.log"),
                "managed": managed,
                "container": container,
            }
        )
    return commands


def _paper_pipeline(root, run_root, config, env_file, steps):
    python = root / ".venv/bin/python"
    if not python.is_file() or not shutil.which("uv"):
        raise LabError("PAPER_ENV", "请在 CO-RSI 平台目录执行 uv sync --locked")
    argv = [
        "env",
        f"PYTHONPATH={root}",
        "uv",
        "run",
        "--no-project",
        "--python",
        str(python),
    ]
    if env_file:
        argv += ["--env-file", str(env_file)]
    # Use the configured Paper credentials, with Lab's shared OpenAI settings as defaults.
    argv += [
        "sh",
        "-ec",
        'export CORSI_MODEL_API_KEY="${CORSI_MODEL_API_KEY:-${OPENAI_API_KEY:-}}" '
        'CORSI_JUDGE_API_KEY="${CORSI_JUDGE_API_KEY:-${OPENAI_API_KEY:-}}" '
        'CORSI_JUDGE_MODEL="${CORSI_JUDGE_MODEL:-${MODEL_NAME:-}}" '
        'CORSI_JUDGE_BASE_URL="${CORSI_JUDGE_BASE_URL:-${OPENAI_BASE_URL:-}}"; exec "$@"',
        "paper-model",
        str(python),
        "-m",
        "corsi",
    ]
    commands = []
    init = bool({"prepare", "init"} & set(steps))
    stages = [("init", "prepare", ["--recipe", str(config)])] if init else []
    if "run" in steps:
        stages.append(("run", "run", ["--resume", "--audit-final"]))
    for step, action, options in stages:
        command = [*argv, action, "--output", str(run_root / "run"), "--format", "json", *options]
        commands.append(
            dict(
                step=step,
                argv=command,
                display=" ".join(map(_quote, command)),
                managed=True,
                host=True,
                log=str(run_root / "logs" / f"lab-{step}.log"),
            )
        )
    return commands


def _quote(value: str) -> str:
    return f'"{value}"' if " " in value else value


def start_run(root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    with _CONTROL_LOCK:
        name = str(payload.get("run_name") or payload.get("name") or "")
        job = read_jobs(root)["jobs"].get(name) or {}
        if job.get("source") == "adopted":
            raise LabError("RUN_CONFLICT", "运行名已用于接管容器，请换名或使用恢复入口")
        steps = payload.get("steps") or PIPELINE_STEPS
        if "run" in steps and "prepare" not in steps and job.get("kind") not in ("artifact", "model"):
            if job or _is_checkpoint_branch(run_directory(root, _safe_name(name, "运行名"))):
                return resume_run(root, dict(payload, name=name))
        return _start_run(root, payload)


def start_reviewed_recipe(root, name, experiment, preview, form):
    """Accept only the claimed external recipe snapshot, never a caller-supplied HTTP launch flag."""
    path = root / experiment
    with _CONTROL_LOCK:
        run = run_directory(root, name)
        if name != _safe_name(name, "运行名") or run.resolve() != run:
            raise ValueError("运行位置无效")
        if run.exists() or name in read_jobs(root)["jobs"]:
            raise ValueError("运行名已被占用，请新建提案")
        if path.resolve() != path or not path.is_relative_to(root / WORKSPACE_CONFIGS / "mcp"):
            raise ValueError("审批配置文件位置无效")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        content = preview.encode("utf-8")
        if path.exists():
            # A previous approved attempt may have failed preflight before creating the job.
            if not path.is_file() or path.read_bytes() != content:
                raise ValueError("审批配置文件已变化，请重新提交提案")
        else:
            with path.open("xb") as stream:
                stream.write(content)
        payload = dict(
            run_name=name,
            experiment=experiment.as_posix(),
            connection_revision=form["connection_revision"],
            dry_run=False,
            confirm=True,
        )
        return _start_run(
            root, payload, reviewed=True, offline=form["offline"], recipe_base=(root / form["base"]).parent
        )


def _start_run(
    root: Path, payload: dict[str, Any], *, reviewed=False, offline=False, recipe_base=None
) -> dict[str, Any]:
    """Launch prepare → init → run for one experiment, streaming logs into the run root."""
    run_name = _safe_name(payload.get("run_name") or payload.get("name"), "运行名")
    experiment_rel = str(payload.get("experiment") or "").strip()
    if not experiment_rel:
        raise LabError("EXPERIMENT_REQUIRED", "需要指定官方示例或工作目录中的实验配置")
    if experiment_rel.startswith(ARTIFACT_PREFIX):
        return start_artifact_run(root, run_name, experiment_rel, payload)
    local_model = _local_model_module()
    if local_model.is_model_ref(experiment_rel):
        return start_model_run(root, run_name, experiment_rel, payload)
    raw_steps = payload.get("steps") or list(PIPELINE_STEPS)
    steps = tuple(str(step) for step in raw_steps if str(step) in PIPELINE_STEPS)
    if not steps:
        raise LabError("STEPS_INVALID", "steps 至少包含 prepare/init/run 之一")
    run_root = run_directory(root, run_name)
    if (run_root / "input" / "artifact.json").is_file() or (
        run_root / "input" / local_model.MODEL_INPUT_FILENAME
    ).is_file():
        raise LabError("RUN_EXISTS", "运行名已绑定到另一份实验配置，请选择新的运行名")
    evaluate_only = False
    swarm_bin = None
    workspace_store = None
    harness_image = None
    frozen = _prepared_config(run_root)
    old_job = read_jobs(root)["jobs"].get(run_name) or {}
    if "prepare" not in steps and old_job.get("reviewed_recipe"):
        reviewed = True
        offline = old_job.get("offline", False)
    paper = (
        Path(experiment_rel).parent == WORKSPACE_CONFIGS / "paper"
        or (old_job.get("host") is True and old_job.get("execution") != "standalone")
    )
    standalone = not paper and (
        reviewed or _is_standalone_workspace(root) or old_job.get("execution") == "standalone"
    )
    env_file = resolve_env_file(root, payload)
    if paper:
        if not env_file and "run" in steps and not payload.get("dry_run", True):
            raise LabError("MODEL_REQUIRED", "请在「环境配置 → 模型管理」保存默认模型连接后再启动实验")
        init = bool({"prepare", "init"} & set(steps))
        config = _paper_config_path(root, experiment_rel) if init else None
        if not init and (old_job.get("host") is not True or not (run_root / "run").is_dir()):
            raise LabError("PAPER_RESUME", "原论文运行目录不存在")
        if init and run_root.exists():
            raise LabError("RUN_EXISTS", "论文运行目录已存在，请换名或恢复原运行")
        resolved = {"path": experiment_rel}
        image = "宿主 CLI + paper-tex:min"
        commands = _paper_pipeline(root, run_root, config, env_file, steps)
    else:
        resuming_review = reviewed and "prepare" not in steps
        if resuming_review:
            resolved = {"path": experiment_rel, "config": {}}
        elif reviewed:
            resolved = {"path": experiment_rel, "config": load_mapping(_config_path(root, experiment_rel))[0]}
        elif "prepare" not in steps and frozen.is_file():
            resolved = {"path": experiment_rel, "config": load_mapping(frozen)[0]}
        else:
            resolved = resolve_experiment(root, experiment_rel)
        if not _experiment_method(resolved["config"]):
            _validate_gepa(_operator_bindings(resolved["config"]))
        cfg = resolved["config"]
        workspace_recipe = reviewed and (cfg.get("target") or {}).get("kind") == "workspace"
        if resuming_review:
            # The archive layout is fixed at prepare time, independent of later edits to YAML.
            workspace_recipe = old_job.get("workspace_recipe", (run_root / "run/archive.jsonl").is_file())
        if "prepare" not in steps:
            swarm_bin = old_job.get("jiuwenswarm_bin")
        elif models.registry.get():
            swarm_bin = models.registry.get().validate_experiment(cfg)
        if isinstance(cfg.get("target"), dict) and cfg["target"].get("kind") == "agent":
            target_cfg = cfg["target"]
            runtime_cfg = target_cfg.get("runtime") or {}
            worker_cfg = cfg.get("worker") or {}
            backend = target_cfg.get("backend")
        else:
            agent_config = cfg.get("agent") or {}
            runtime_cfg = agent_config.get("target") or {}
            worker_cfg = agent_config.get("worker") or {}
            backend = agent_config.get("backend")
        needs_broker = bool(runtime_cfg.get("container_image") or worker_cfg.get("container_image"))
        if "prepare" in steps and not payload.get("env_file"):
            env_file = models.run_environment(root, payload, cfg, needs_broker) or env_file
        if not env_file and "run" in steps and not payload.get("dry_run", True):
            if models.needs_connection(backend, models.worker_backend(cfg)):
                raise LabError("MODEL_REQUIRED", "请在「环境配置 → 模型管理」保存默认模型连接后再启动实验")
        harness_image = HARNESS_IMAGES.get(backend)
        previous = old_job if "prepare" not in steps else None
        if workspace_recipe:
            evaluate_only = False
        elif previous:
            evaluate_only = bool(previous.get("evaluate_only"))
        elif (resolved.get("composition") or cfg).get("mode") in (
            "baseline",
        ) or (cfg.get("loop") or {}).get("max_attempts") == 0:
            evaluate_only = True
        elif (cfg.get("orchestrator") or {}).get("use") == "evaluation":
            evaluate_only = True
        elif _has_scope_query(root) and _uses_managed_experiments(root, run_root):
            evaluate_only = bool(framework_json(root, _FROZEN_EVALUATION, payload=cfg))
        image = (
            str(payload.get("image") or "").strip()
            or harness_image
            or str(read_settings(root).get("image") or "").strip()
            or DEFAULT_IMAGE
        )
        if not standalone and not image:
            standalone = True
        if "prepare" in steps and ((run_root / "run").is_dir() or (run_root / "experiment").exists()):
            raise LabError("RUN_EXISTS", f"运行目录已存在：{run_root}，请换名或恢复原运行")
        if standalone:
            benchmark = (cfg.get("evaluation") or {}).get("benchmark") or {}
            if "prepare" not in steps:
                workspace_store = old_job.get("git_workspace_store")
            elif (benchmark.get("use") or benchmark.get("name")) == "swebench":
                configured_store = os.getenv("CORSI_GIT_WORKSPACE_ARTIFACTS") or os.getenv(
                    "CORSI_SWEBENCH_WORKSPACE_ARTIFACTS"
                )
                if not configured_store:
                    workspace_store = str(lab_state_dir(root).resolve() / "git-workspaces")
            harness_image = None
            image = "宿主 CLI"
            commands = _standalone_pipeline(
                root,
                run_root,
                experiment_rel,
                steps,
                evaluate_only=evaluate_only,
                workspace_recipe=workspace_recipe,
                recipe_base=recipe_base,
                offline=offline,
            )
        else:
            commands = build_pipeline(
                root,
                run_name,
                experiment_rel,
                image,
                env_file,
                steps,
                evaluate_only=evaluate_only,
                transfer_from=None,
            )
    if not commands:
        raise LabError("STEP_NOT_SUPPORTED", "新版 Experiment Runner 在 run 阶段完成初始化")
    steps = tuple(command["step"] for command in commands)
    blocker = ""
    if standalone and sys.platform == "win32":
        blocker = "原生 Windows 仅支持模板预览。请在 Linux、macOS 或 WSL2 中启动 Lab 使用宿主 ACP。"
    if payload.get("dry_run", True):
        return {
            "success": True,
            "dry_run": True,
            "run_name": run_name,
            "run_root": str(run_root),
            "experiment": resolved["path"],
            "image": image,
            "env_file": str(env_file) if env_file else None,
            "commands": commands,
            **({"ready": False, "missing": [blocker]} if blocker else {}),
        }
    if payload.get("confirm") is not True:
        raise LabError("CONFIRM_REQUIRED", "真正运行会调用真实模型并产生费用，需要 confirm=true")
    if blocker:
        raise LabError("STANDALONE_PLATFORM", blocker)
    if not standalone:
        if not _docker_bin():
            raise LabError("DOCKER_MISSING", "未找到 docker，无法启动实验容器")
        if harness_image and not docker_text(["image", "inspect", image, "--format", "{{.Id}}"]):
            raise LabError("HARNESS_IMAGE_MISSING", f"未找到 {backend} 运行镜像 {image}，请构建或选择兼容镜像")
    jobs = read_jobs(root)
    active = jobs["jobs"].get(run_name)
    if active and execution_state(root, run_name, active)["status"] in (
        "running",
        "stopping",
        "unknown",
    ):
        raise LabError("RUN_BUSY", f"运行 {run_name} 仍在执行中")
    run_root.mkdir(parents=True, exist_ok=True)
    job = {
        "run_name": run_name,
        "run_root": str(run_root),
        "experiment": resolved["path"],
        "image": image,
        "env_file": str(env_file) if env_file else None,
        "steps": list(steps),
        "evaluate_only": evaluate_only,
        "status": "running",
        "host": paper or standalone,
        "current_step": steps[0],
        "started_at": now_iso(),
        "finished_at": None,
        "exit_code": None,
        "error": None,
        "logs": {item["step"]: item["log"] for item in commands},
    }
    if not job["host"]:
        job["containers"] = {item["step"]: item["container"] for item in commands}
    if standalone:
        job["execution"] = "standalone"
        if reviewed:
            job.update(reviewed_recipe=True, workspace_recipe=workspace_recipe, offline=offline)
        if workspace_store:
            Path(workspace_store).mkdir(parents=True, exist_ok=True)
            job["git_workspace_store"] = workspace_store
        if swarm_bin:
            job["jiuwenswarm_bin"] = swarm_bin
    with _JOBS_LOCK:
        jobs = read_jobs(root)
        still = jobs["jobs"].get(run_name)
        if still and execution_state(root, run_name, still)["status"] in (
            "running",
            "stopping",
            "unknown",
        ):
            raise LabError("RUN_BUSY", f"运行 {run_name} 仍在执行中")
        jobs["jobs"][run_name] = job
        save_jobs(root, jobs)
    if standalone or paper:
        pipeline_env = models.pipeline_environment(env_file)
        if workspace_store:
            pipeline_env["CORSI_GIT_WORKSPACE_ARTIFACTS"] = workspace_store
        if swarm_bin:
            pipeline_env["CORSI_JIUWENSWARM_BIN_DIR"] = swarm_bin
        if env_file is not None:
            env_values = _read_env_file(env_file)
            if not pipeline_env.get("WORKER_MODEL_NAME") and not env_values.get("WORKER_MODEL_NAME"):
                model_name = pipeline_env.get("MODEL_NAME") or env_values.get("MODEL_NAME")
                if model_name:
                    pipeline_env["WORKER_MODEL_NAME"] = model_name
        launch_pipeline(root, run_name, commands, env=pipeline_env)
    else:
        launch_pipeline(root, run_name, commands)
    return {"success": True, "dry_run": False, "job": job, "commands": commands}


# ------------------------------------------------------------- paper artifacts
# Read model for the「论文产物」detail tab: recorded snapshots, tex diffs against the
# parent snapshot, and the LaTeX builds cached by the paper filter operator.
SNAPSHOT_ID_RE = re.compile(r"^[0-9a-f]{16,128}$")
PAPER_PREVIEW_DIR = "paper-preview"
PAPER_TEXT_LIMIT = 400_000
PAPER_PDF_LIMIT = 30 * 1024 * 1024
_PAPER_IMAGE_DIGESTS: dict[str, tuple[float, str]] = {}

# Runs inside the artifact runtime container, like the filter operator itself.
_PAPER_COMPILE_SCRIPT = """
import json, sys
from pathlib import Path
from corsi.adapters.benchmark.paper import latex
r = latex.build(Path(sys.argv[1]), image=sys.argv[2], timeout=float(sys.argv[3]),
                cache_dir=Path(sys.argv[4]), main=sys.argv[5])
print(json.dumps({"key": r.key, "ok": r.ok}))
"""


def _paper_run_path(run_root: Path, value: Any, default: str) -> Path:
    """Map a recipe path (container ``/work/...``, relative or absolute host path) to the host."""
    text = str(value or "").strip() or default
    if text == "/work" or text.startswith("/work/"):
        return run_root / text.removeprefix("/work").lstrip("/")
    path = Path(text)
    return path if path.is_absolute() else run_root / path


def _paper_build_config(run_root: Path) -> dict[str, Any]:
    """Compile settings of the run's paper filter; falls back to the operator defaults."""
    config: dict[str, Any] = {}
    recipe = run_root / "input" / "recipe.yaml"
    if recipe.is_file():
        try:
            bindings = _operator_bindings(_yaml_module().safe_load(recipe.read_text(encoding="utf-8")) or {})
            guard = bindings.get("filter") or {}
            config = dict(guard.get("config") or {}) if isinstance(guard, dict) else {}
            config = config.get("parameters", config)
        except Exception:  # noqa: BLE001 - a broken recipe only loses the overrides
            config = {}
    return {
        "image": str(config.get("image") or "paper-tex:min"),
        "main": str(config.get("main") or "main.tex"),
        "timeout": float(config.get("build_timeout") or 180),
        "cache_dir": _paper_run_path(run_root, config.get("cache_dir"), "paper-cache"),
    }


def _paper_events(run_dir: Path) -> list[dict[str, Any]]:
    events = []
    archive = run_dir / "archive.jsonl"
    if not archive.is_file():
        return events
    for line in archive.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = records.decode_event(line)
            if event.get("kind") in ("snapshot_recorded", "evaluation_recorded", "stage_result"):
                events.append(event)
        except ValueError:
            # A malformed row must not hide the other snapshots in the archive.
            continue
    return events


def _load_snapshot(run_dir: Path, snapshot_id: str) -> dict[str, Any]:
    if not SNAPSHOT_ID_RE.fullmatch(snapshot_id or ""):
        raise LabError("SNAPSHOT_INVALID", f"快照 ID 不合法：{snapshot_id}")
    try:
        from corsi.substrate.storage.snapshot_store import FileRules, SnapshotError, SnapshotStore
    except ImportError as exc:
        raise LabError("SNAPSHOT_UNAVAILABLE", "读取快照需要安装 corsi 运行时") from exc

    try:
        snapshot = SnapshotStore(run_dir, FileRules(lambda _: True, "rsi-lab"), create=False).load(snapshot_id)
    except (SnapshotError, OSError) as exc:
        raise LabError("SNAPSHOT_NOT_FOUND", f"快照不存在：{snapshot_id[:12]}") from exc
    return {
        "id": snapshot.snapshot_id,
        "parent_id": snapshot.parent_id,
        "files": {path: state.content for path, state in snapshot.files.items()},
    }


def _as_text(blob: bytes | None) -> str | None:
    if blob is None:
        return None
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _line_changes(old: bytes | None, new: bytes | None) -> tuple[int, int]:
    old_text, new_text = _as_text(old), _as_text(new)
    if old_text is None or new_text is None:
        return (0 if new is None else 1, 0 if old is None else 1)
    added = removed = 0
    for line in difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), n=0, lineterm=""):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _snapshot_changes(current: dict[str, bytes], parent: dict[str, bytes] | None) -> list[dict[str, Any]]:
    if parent is None:
        return []
    changes = []
    for file_path in sorted(set(current) | set(parent)):
        old, new = parent.get(file_path), current.get(file_path)
        if old == new:
            continue
        added, removed = _line_changes(old, new)
        kind = "added" if old is None else "removed" if new is None else "modified"
        changes.append({"path": file_path, "kind": kind, "added": added, "removed": removed})
    return changes


def _paper_image_digest(image: str) -> str:
    cached = _PAPER_IMAGE_DIGESTS.get(image)
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    digest = (docker_text(["image", "inspect", "--format", "{{.Id}}", image]) or "").strip()
    if not digest:
        raise LabError("IMAGE_MISSING", f"docker 镜像 {image} 不可用，无法定位论文编译缓存")
    _PAPER_IMAGE_DIGESTS[image] = (time.time(), digest)
    return digest


def _paper_build_source(files: dict[str, bytes]) -> dict[str, bytes]:
    """The exact tree the filter hands to the compiler (``private/`` never leaves the snapshot)."""
    return {path: blob for path, blob in files.items() if not path.startswith("private/")}


def _paper_build_key(files: dict[str, bytes], config: dict[str, Any]) -> str:
    """Same key as ``latex.build``: source tree hash, image digest and main file."""
    tree = hashlib.sha256()
    for file_path in sorted(_paper_build_source(files)):
        tree.update(file_path.encode() + b"\0")
        tree.update(hashlib.sha256(files[file_path]).digest())
    seed = f"{tree.hexdigest()}|{_paper_image_digest(config['image'])}|{config['main']}"
    return hashlib.sha256(seed.encode()).hexdigest()


def _paper_filter_report(reason: Any) -> dict[str, Any]:
    if not isinstance(reason, str):
        return {}
    try:
        parsed = json.loads(reason)
    except json.JSONDecodeError:
        return {"text": reason}
    return parsed if isinstance(parsed, dict) else {"text": reason}


def _paper_list(run_dir: Path, run_root: Path, config: dict[str, Any]) -> dict[str, Any]:
    snapshots: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    stages: dict[str, dict[str, Any]] = {}
    for event in _paper_events(run_dir):
        kind = event.get("kind")
        if kind == "snapshot_recorded":
            snapshot_id = str((event.get("snapshot") or {}).get("snapshot_id") or "")
            if snapshot_id and snapshot_id not in snapshots:
                record = str(event.get("record_id") or "")
                attempt = event.get("attempt_id") or (record.split(":")[0] if ":" in record else None)
                snapshots[snapshot_id] = {
                    "id": snapshot_id,
                    "record_id": record,
                    "attempt_id": attempt,
                    "root": record == "root-snapshot",
                    "evaluations": [],
                }
                order.append(snapshot_id)
        elif kind == "evaluation_recorded":
            snapshot_id = str((event.get("snapshot") or {}).get("snapshot_id") or "")
            if snapshot_id in snapshots:
                snapshots[snapshot_id]["evaluations"].append(
                    {
                        "id": event.get("evaluation_id") or event.get("record_id"),
                        "split": (event.get("conditions") or {}).get("split"),
                        "purpose": event.get("purpose"),
                        "metrics": event.get("metrics") or {},
                    }
                )
        elif kind == "stage_result" and event.get("stage") in ("filter", "gate") and event.get("attempt_id"):
            stages.setdefault(str(event["attempt_id"]), {})[event["stage"]] = {
                "status": event.get("status"),
                "reason": event.get("reason"),
            }
    build_cache = config["cache_dir"] / "build"
    rows = []
    loaded: dict[str, dict[str, Any]] = {}
    for snapshot_id in order:
        row = snapshots[snapshot_id]
        try:
            snapshot = loaded.setdefault(snapshot_id, _load_snapshot(run_dir, snapshot_id))
        except LabError as error:
            rows.append({**row, "error": str(error)})
            continue
        parent_id = snapshot.get("parent_id")
        parent = None
        if parent_id and parent_id != snapshot_id:
            try:
                parent = loaded.setdefault(parent_id, _load_snapshot(run_dir, parent_id))
            except LabError:
                parent = None
        attempt_stages = stages.get(str(row.get("attempt_id"))) or {}
        guard = attempt_stages.get("filter") or {}
        report = _paper_filter_report(guard.get("reason"))
        build_key = (report.get("build") or {}).get("key")
        if not build_key:
            try:
                build_key = _paper_build_key(snapshot["files"], config)
            except LabError:
                build_key = None
        result = _read_json(build_cache / build_key / "result.json") if build_key else None
        rows.append(
            {
                **row,
                "parent_id": parent_id if parent else None,
                "file_count": len(snapshot["files"]),
                "changes": _snapshot_changes(snapshot["files"], parent["files"] if parent else None),
                "filter": {
                    "status": guard.get("status"),
                    "failures": report.get("failures") or [],
                    "warnings": len(report.get("warnings") or []),
                    "stage": report.get("stage"),
                    "diff_ratio": report.get("diff_ratio"),
                }
                if guard
                else None,
                "gate": attempt_stages.get("gate"),
                "build": {"key": build_key, "ok": result.get("ok"), "pages": result.get("pages")}
                if isinstance(result, dict)
                else {"key": build_key, "ok": None, "pages": None},
            }
        )
    return {"success": True, "run_root": str(run_root), "main": config["main"], "snapshots": rows}


def _paper_file(run_dir: Path, snapshot_id: str, file_path: str) -> dict[str, Any]:
    snapshot = _load_snapshot(run_dir, snapshot_id)
    if file_path not in snapshot["files"]:
        raise LabError("FILE_NOT_FOUND", f"快照中没有文件：{file_path}")
    parent = None
    if snapshot.get("parent_id") and snapshot["parent_id"] != snapshot_id:
        try:
            parent = _load_snapshot(run_dir, str(snapshot["parent_id"]))
        except LabError:
            parent = None
    blob = snapshot["files"][file_path]
    text = _as_text(blob)
    payload: dict[str, Any] = {
        "success": True,
        "snapshot": snapshot_id,
        "file": file_path,
        "size": len(blob),
        "binary": text is None,
        "truncated": False,
        "content": None,
        "diff": None,
    }
    if text is None:
        return payload
    payload["truncated"] = len(text) > PAPER_TEXT_LIMIT
    payload["content"] = text[:PAPER_TEXT_LIMIT]
    if parent is not None:
        old = _as_text(parent["files"].get(file_path)) if file_path in parent["files"] else ""
        if old is not None and old != text:
            diff = "\n".join(
                difflib.unified_diff(
                    old.splitlines(),
                    text.splitlines(),
                    f"a/{file_path}",
                    f"b/{file_path}",
                    n=3,
                    lineterm="",
                )
            )
            payload["diff"] = diff[:PAPER_TEXT_LIMIT]
    return payload


def _paper_compile(root: Path, run_root: Path, files: dict[str, bytes], config: dict[str, Any]) -> str | None:
    """Compile one snapshot in the run's artifact runtime container; returns the build key."""
    descriptor = _read_json(run_root / "input" / "artifact.json")
    if not isinstance(descriptor, dict) or not descriptor.get("template"):
        raise LabError("PAPER_COMPILE", "该运行没有记录产物模板，无法在平台内编译")
    runtime, _, manifest = _artifact_template(root, descriptor["template"])
    host_root = run_root.resolve()
    cache_dir = config["cache_dir"].resolve()
    if not cache_dir.is_relative_to(host_root):
        raise LabError("PAPER_COMPILE", "编译缓存不在运行目录内，无法在容器中编译")
    preview = run_root / PAPER_PREVIEW_DIR
    preview.mkdir(parents=True, exist_ok=True)
    timeout = min(config["timeout"], 100)
    with tempfile.TemporaryDirectory(prefix=".src-", dir=preview) as tmp:
        source = Path(tmp).resolve()
        for file_path, blob in _paper_build_source(files).items():
            target = (source / file_path).resolve()
            if source not in target.parents:
                raise LabError("SNAPSHOT_INVALID", f"快照文件路径越界：{file_path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)

        def inside(path: Path) -> str:
            return (PurePosixPath("/work") / path.relative_to(host_root).as_posix()).as_posix()

        argv = _artifact_container(
            run_root,
            runtime,
            manifest.get("runtime_image") or ARTIFACT_IMAGE,
            docker_images=manifest.get("docker_images") or [config["image"]],
            python=manifest.get("runtime_python"),
        )
        argv[-1:-1] = ["--network", "none"]
        argv += [
            "-c",
            _PAPER_COMPILE_SCRIPT,
            inside(source),
            config["image"],
            str(timeout),
            inside(cache_dir),
            config["main"],
        ]
        try:
            done = subprocess.run(
                argv,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout + 30,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise LabError("PAPER_TIMEOUT", f"编译超时（{int(timeout)} 秒）") from exc
    if done.returncode != 0:
        raise LabError("PAPER_COMPILE", (done.stderr or done.stdout).strip()[-600:] or "编译失败")
    lines = done.stdout.strip().splitlines()
    return (json.loads(lines[-1]) if lines else {}).get("key")


def _paper_build(root: Path, run_root: Path, snapshot_id: str, config: dict[str, Any], compile_missing: bool):
    snapshot = _load_snapshot(run_root / "run", snapshot_id)
    key = _paper_build_key(snapshot["files"], config)
    entry = config["cache_dir"] / "build" / key
    if not (entry / "result.json").is_file() and compile_missing:
        key = _paper_compile(root, run_root, snapshot["files"], config) or key
        entry = config["cache_dir"] / "build" / key
    return key, entry


def _paper_render(pdf: Path, out: Path) -> int:
    """Rasterize the PDF once per build; 0 when pypdfium2 is unavailable (download still works)."""
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return 0
    document = pdfium.PdfDocument(str(pdf))
    try:
        out.mkdir(parents=True, exist_ok=True)
        for index, page in enumerate(document):
            page.render(scale=1.6).to_pil().save(out / f"{index + 1}.png", optimize=True)
        return len(document)
    finally:
        document.close()


def paper_artifacts(root: Path, name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Read model for the「论文产物」tab: snapshots, tex diffs, compiled PDF pages."""
    run_root, _container = resolve_run_root(root, name)
    run_dir = run_root / "run"
    if not (run_dir / "snapshots").is_dir():
        raise LabError("RUN_NOT_FOUND", "该运行还没有快照（run/snapshots 不存在）")
    config = _paper_build_config(run_root)
    view = str(params.get("view") or "list").strip()
    snapshot_id = str(params.get("snapshot") or "").strip()
    if view == "list":
        return _paper_list(run_dir, run_root, config)
    if view == "file":
        return _paper_file(run_dir, snapshot_id, str(params.get("file") or ""))
    if view not in ("pdf", "page", "download"):
        raise LabError("VIEW_UNKNOWN", f"未知视图：{view}")
    compile_missing = view == "pdf" and str(params.get("compile") or "").lower() in (
        "1",
        "true",
        "yes",
    )
    key, entry = _paper_build(root, run_root, snapshot_id, config, compile_missing)
    result = _read_json(entry / "result.json")
    pdf = entry / f"{Path(config['main']).stem}.pdf"
    if view == "pdf":
        if not isinstance(result, dict):
            return {"success": True, "snapshot": snapshot_id, "key": key, "built": False}
        preview = run_root / PAPER_PREVIEW_DIR / key
        pages = len(list(preview.glob("*.png"))) if preview.is_dir() else 0
        if pdf.is_file() and not pages:
            pages = _paper_render(pdf, preview)
        return {
            "success": True,
            "snapshot": snapshot_id,
            "key": key,
            "built": True,
            "ok": bool(result.get("ok")),
            "pages": pages,
            "pdf_size": pdf.stat().st_size if pdf.is_file() else 0,
            "errors": result.get("errors") or [],
            "undefined_refs": result.get("undefined_refs") or [],
            "undefined_citations": result.get("undefined_citations") or [],
            "timed_out": bool(result.get("timed_out")),
            "log_tail": str(result.get("log_tail") or "")[-4000:],
            "chktex_warnings": result.get("chktex_warnings") or [],
        }
    if not pdf.is_file():
        raise LabError("PDF_MISSING", "该快照还没有编译出 PDF")
    if view == "download":
        if pdf.stat().st_size > PAPER_PDF_LIMIT:
            raise LabError("PDF_TOO_LARGE", "PDF 超过 30MB，无法通过宿主接口传输")
        return {
            "success": True,
            "filename": f"{name}-{snapshot_id[:8]}.pdf",
            "data": base64.b64encode(pdf.read_bytes()).decode(),
        }
    page = _int_or_none(params.get("page")) or 1
    image = run_root / PAPER_PREVIEW_DIR / key / f"{page}.png"
    if not image.is_file():
        raise LabError("PAGE_MISSING", f"第 {page} 页预览不存在")
    return {"success": True, "page": page, "data": base64.b64encode(image.read_bytes()).decode()}


def _apply_job_states(root: Path, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Overlay lab job records so starts that never wrote run/ still show their error."""
    jobs = read_jobs(root).get("jobs") or {}
    by_name = {row["name"]: row for row in rows}
    for name, job in jobs.items():
        if not isinstance(job, dict):
            continue
        row = by_name.get(name)
        if row is None:
            run_root = Path(str(job.get("run_root") or ""))
            if not run_root.is_dir():
                continue
            row = {
                "name": name,
                "run_root": str(run_root),
                "run_dir": None,
                "status": "unknown",
                "updated_at": None,
                "updated_ts": iso_to_ts(job.get("finished_at")) or iso_to_ts(job.get("started_at")),
                "has_archive": False,
                "has_result": False,
            }
            rows.append(row)
            by_name[name] = row
        job_status = job.get("status")
        row["job_status"] = job_status
        if job.get("kind") == "artifact" and job_status:
            row["status"] = job_status
        row["job_step"] = job.get("current_step")
        if job.get("error"):
            row["error"] = job.get("error")
        if job.get("gepa"):
            row["gepa"] = job.get("gepa")
        idle = ("no_log", "preparing", "unknown")
        if job_status == "failed" and row.get("status") in idle:
            row["status"] = "failed"
        elif job_status == "running" and row.get("status") in idle:
            row["status"] = "running"
        elif job_status == "completed" and row.get("status") in idle:
            row["status"] = "completed"
    return rows


def _job_update(root: Path, run_name: str, **changes: Any) -> None:
    with _JOBS_LOCK:
        jobs = read_jobs(root)
        job = jobs["jobs"].get(run_name)
        if not isinstance(job, dict):
            return
        if job.get("status") in ("stopping", "stopped") and changes.get("status") in (
            "running",
            "failed",
            "interrupted",
            "completed",
        ):
            changes.pop("status", None)
            changes.pop("error", None)
            changes.pop("current_step", None)
            changes.pop("finished_at", None)
        job.update(changes)
        jobs["jobs"][run_name] = job
        save_jobs(root, jobs)


def _execute_pipeline(
    root: Path, run_name: str, commands: list[dict[str, Any]], env: dict[str, str] | None = None
) -> None:
    try:
        _pipeline_steps(root, run_name, commands, env)
    except Exception as exc:
        _job_update(root, run_name, status="failed", finished_at=now_iso(), error=str(exc))


def preview_recipe_plan(
    root: Path,
    recipe_path: str | Path,
    *,
    content: bytes | str | None = None,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Preview any Agent, Workspace, or external-orchestrator Recipe in an isolated subprocess."""
    try:
        from corsi.application.plan import preview_plan_isolated
    except ImportError as exc:
        raise LabError("CORSI_UNAVAILABLE", "预览配方计划需要安装 corsi 运行时") from exc

    root_resolved = root.resolve()
    raw_path = Path(recipe_path)
    resolved = raw_path.resolve() if raw_path.is_absolute() else (root_resolved / raw_path).resolve()
    if not resolved.is_relative_to(root_resolved):
        raise LabError("RECIPE_PATH_OUTSIDE_WORKSPACE", f"配方路径超出工作区：{recipe_path}")
    return preview_plan_isolated(
        resolved,
        content=content,
        timeout_seconds=timeout_seconds,
        python_executable=_framework_python(root_resolved),
    )


def discover_workspace_runs(root: Path) -> list[dict[str, Any]]:
    """Discover only the selected workspace's own archives and local runs."""
    try:
        from corsi.application.run_discovery import discover_runs as _discover_all_runs

        parents = [parent for parent in _run_parents(root) if not parent.is_symlink()]
        return _discover_all_runs(parents)
    except ImportError:
        rows = discover_runs(root, local_only=True, overview_only=True)
        return [
            dict(row, run_name=row.get("name"), lock_held=bool(row.get("live")))
            for row in rows
        ]


def _has_host_lease_overview(row: dict[str, Any], job: dict[str, Any]) -> bool:
    """Return True when an overview row represents a host run with lease markers."""
    run_dir = row.get("run_dir")
    if row.get("container") or not run_dir:
        return False
    if job and not job.get("host"):
        return False
    target = Path(run_dir)
    if _is_container_owner(target):
        return False
    return (target / "run.lock").is_file() or (target / "run-owner.json").is_file()


def _resolve_host_run_dir(root: Path, name: str, job: dict[str, Any] | None = None) -> Path | None:
    candidates: list[Path] = []
    raw_run_root = (job or {}).get("run_root")
    if isinstance(raw_run_root, str) and raw_run_root:
        candidates.append(Path(raw_run_root))
    candidates.append(run_directory(root, name))
    for base in candidates:
        for candidate in (base / "experiment" / "run", base / "run", base):
            if any(
                (candidate / marker).exists()
                for marker in ("run.lock", "run-owner.json", "run-format.json", "archive.jsonl")
            ):
                return candidate
    return None


def _pipeline_steps(
    root: Path, run_name: str, commands: list[dict[str, Any]], env: dict[str, str] | None = None
) -> None:
    final_code = 0
    for command in commands:
        step = command["step"]
        log_path = Path(command["log"])
        _job_update(root, run_name, current_step=step, status="running")
        with _CONTROL_LOCK:
            if (read_jobs(root)["jobs"].get(run_name) or {}).get("status") in (
                "stopping",
                "stopped",
            ):
                return
            log_path.parent.mkdir(parents=True, exist_ok=True)
            step_env = env
            if command.get("host") or command.get("execution_mode") == "os_light":
                step_env = models.pipeline_environment(None) if env is None else dict(env)
                step_env.setdefault("CORSI_ENTRY_SOURCE", "lab")
                step_env.setdefault("CORSI_EXECUTION_MODE", "os_light")
            process = _start_step(
                (root, run_name),
                command["argv"],
                log_path,
                env=step_env,
                cwd=command.get("cwd"),
            )
            if command.get("host") and process is not None:
                _job_update(
                    root,
                    run_name,
                    host_pid=process.pid,
                    host_proc_start_token=_get_proc_start_token(process.pid),
                )
        code = _wait_step((root, run_name), process)
        if env is not None and step == "run":
            _extract_result(log_path, log_path.parent.parent / "result.json")
        final_code = code
        if code != 0:
            _job_update(
                root,
                run_name,
                status="failed",
                exit_code=code,
                finished_at=now_iso(),
                error=f"{step} 步骤退出码 {code}：{_operation_diagnostic(log_path)}",
            )
            return
    _job_update(
        root,
        run_name,
        status="completed",
        exit_code=final_code,
        finished_at=now_iso(),
        current_step=None,
    )


def _start_step(
    key: tuple[Path, str],
    argv: list[str],
    log_path: Path,
    *,
    env=None,
    cwd: str | Path | None = None,
):
    with log_path.open("a", encoding="utf-8", errors="replace") as stream:
        stream.write("$ " + " ".join(_quote(item) for item in argv) + "\n\n")
        stream.flush()
        try:
            process = subprocess.Popen(
                argv,
                stdout=stream,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=str(cwd) if cwd is not None else None,
                start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
        except OSError as exc:
            stream.write(f"\n启动失败：{exc}\n")
            return None
        _PROCESSES[key] = process
        return process


def _wait_step(key, process):
    if process is None:
        return 127
    try:
        return process.wait()
    finally:
        if _PROCESSES.get(key) is process:
            _PROCESSES.pop(key, None)


def run_preparation_step(root: Path, run_name: str, argv: list[str], log_path: Path) -> int:
    """Run a preparation process with existing job tracking and append its log.

    Return the exit code, or 127 if the process could not be started.
    """
    key = (root, run_name)
    return _wait_step(key, _start_step(key, argv, log_path))


def _failed_check_diagnostic(line):
    try:
        report = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(report, dict) or not isinstance(report.get("checks"), list):
        return None
    for item in report["checks"]:
        if not isinstance(item, dict) or item.get("status") != "fail" or not item.get("required"):
            continue
        reason = item.get("reason")
        if isinstance(reason, str) and reason.strip():
            message = f"{item.get('id', '检查失败')}：{reason.strip()}"
            if item.get("remediation"):
                message += f"。建议：{item['remediation']}"
            return message[:600]
    return None


def _operation_diagnostic(log_path: Path) -> str:
    # An operation diagnostic is shown verbatim; it never decides business results.
    try:
        with log_path.open("rb") as stream:
            stream.seek(max(0, log_path.stat().st_size - 65536))
            lines = stream.read().decode("utf-8", "replace").splitlines()
        if lines and lines[-1].startswith("{"):
            diagnostic = _failed_check_diagnostic(lines[-1])
            if diagnostic:
                return diagnostic
        return " ".join(lines[-3:])[-600:] or log_path.name
    except OSError:
        return log_path.name


def _extract_result(log_path: Path, target: Path) -> None:
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for line in reversed(lines):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except ValueError:
            continue
        _write_json(target, payload)
        return


def _validate_scheduling(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise LabError("SCHEDULING_INVALID", "scheduling 必须是 JSON 对象")
    try:
        from corsi.substrate.configuration import ConfigurationError, scheduling_options
    except ImportError:
        allowed = {"parallelism", "profile", "devices", "quotas", "max_staleness", "clock_budget"}
        unknown = set(value) - allowed
        if unknown:
            bad_field = sorted(unknown)[0]
            raise LabError("SCHEDULING_INVALID", f"无效的 scheduling 配置：Unknown field {bad_field}") from None
        return deepcopy(value)

    try:
        return scheduling_options(value)
    except (ConfigurationError, ValueError, TypeError) as exc:
        raise LabError("SCHEDULING_INVALID", f"无效的 scheduling 配置：{exc}") from exc


def _effective_concurrency(archive):
    if not archive.get("config_recorded"):
        return None
    sched = archive.get("scheduling")
    if isinstance(sched, dict) and (sched or not archive.get("concurrency")):
        try:
            from corsi.kernel.scheduling import resolve_scheduling_config

            resolved = resolve_scheduling_config(sched)
            return dict(
                max_operator_calls=resolved.search_frontier,
                max_active_workers=resolved.compute_slots,
            )
        except ImportError:
            parallel = sched.get("parallelism") if isinstance(sched.get("parallelism"), dict) else {}
            return dict(
                max_operator_calls=parallel.get("search_frontier", 1),
                max_active_workers=parallel.get("compute_slots", 1),
            )
    raw = archive.get("concurrency") or {}
    return dict(
        max_operator_calls=raw.get("max_operator_calls", raw.get("calls", 1)),
        max_active_workers=raw.get("max_active_workers", raw.get("executions", 1)),
    )


def _inspect_controlled(names):
    done = subprocess.run([_docker_bin(), "inspect", *names], capture_output=True, text=True, timeout=15, check=False)
    if done.returncode and "no such" not in done.stderr.lower():
        raise LabError("EXECUTION_UNCERTAIN", done.stderr.strip()[:200] or "Docker inspect failed")
    items = json.loads(done.stdout or "[]")
    if not isinstance(items, list):
        raise LabError("EXECUTION_UNCERTAIN", "Invalid Docker inspect response")
    return items


def _execution_names(name, job, container):
    return (
        list(job["containers"].values())
        if job.get("containers")
        else [str(job["container_id"])]
        if job.get("container_id")
        else [str(job["container"])]
        if job.get("container")
        else [str(container["container"])]
        if container
        else [f"rsi-step-{name}-{step}" for step in PIPELINE_STEPS]
        if job
        else []
    )


def _container_states(items):
    states = {}
    for item in items:
        name = str(item.get("Name") or "").lstrip("/")
        for key in filter(None, (name, item.get("Id"))):
            states[key] = item.get("State") or {}
    return states


def _inspect_listing(names):
    if not _docker_bin():
        return None

    def inspect_batch(batch):
        try:
            return _container_states(_inspect_controlled(batch)), {}
        except (OSError, ValueError, subprocess.SubprocessError, LabError) as exc:
            return {}, dict.fromkeys(batch, str(exc))

    batches = [names[start:start + 64] for start in range(0, len(names), 64)]
    states, errors = {}, {}
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="rsi-inspect") as pool:
        for found, failed in pool.map(inspect_batch, batches):
            states.update(found)
            errors.update(failed)
    return states, errors


def _has_lease_markers(run_dir: Path | None, *, require_owner: bool = False) -> bool:
    if run_dir is None:
        return False
    has_lock = (run_dir / "run.lock").is_file()
    has_owner = (run_dir / "run-owner.json").is_file()
    return (has_lock and has_owner) if require_owner else (has_lock or has_owner)


def _host_pid_int(value):
    try:
        from corsi.application.run_discovery import host_pid_int

        return host_pid_int(value)
    except ImportError:
        return value if type(value) is int and value > 0 else None


def execution_state(root: Path, name: str, job=None, container=None, *, inspection=None):
    """Observe execution independently of immutable experiment outcomes."""
    job = job or {}
    status = job.get("status")
    process = _PROCESSES.get((root, name))
    if process is not None and process.poll() is None:
        return dict(status="running", source="process")
    thread = _PIPELINES.get((root, name))
    if thread and thread.is_alive() and status in ("running", "stopping"):
        return dict(status="running", source="pipeline", can_stop=not job.get("host"))
    # Explicit 3-way dispatch: (1) archive_copy snapshot, (2) os_light host lease, (3) container.
    is_host_job = bool(job.get("host"))
    is_container_job = container is not None or bool(
        job.get("container") or job.get("containers") or job.get("container_id")
    )
    if not is_host_job and not is_container_job and not job:
        host_run_dir = _resolve_host_run_dir(root, name, job)
        copy = _archive_copy_execution(host_run_dir) if host_run_dir is not None else None
        if copy is not None:
            return copy
    if is_host_job or (not job and container is None):
        host_run_dir = _resolve_host_run_dir(root, name, job)
        if not _is_container_owner(host_run_dir) and (is_host_job or _has_lease_markers(host_run_dir)):
            observed = _host_execution_state(host_run_dir, job)
            if observed is not None:
                return observed
    if container is not None and container.get("running"):
        return dict(status="running", source="container")
    names = _execution_names(name, job, container)
    if job.get("host") and status in ("stopped", "failed", "interrupted", "completed"):
        names = []
    if names:
        try:
            if inspection is None:
                if not _docker_bin():
                    if status in ("stopped", "failed", "interrupted", "completed"):
                        names = []
                    else:
                        return dict(status="unknown", source="container", error="Docker 不可用")
                items = _inspect_controlled(names) if names else []
                states = _container_states(items)
                running = any((item.get("State") or {}).get("Running") for item in items)
            else:
                states, errors = inspection
                running = any(states.get(item, {}).get("Running") for item in names)
                inspect_error = next((errors[item] for item in names if item in errors), None)
                if inspect_error and not running:
                    raise LabError("EXECUTION_UNCERTAIN", inspect_error)
            if running:
                return dict(status="running", source="container")
            unknown_completion = status == "completed" and type(job.get("exit_code")) is not int
            needs_status = (
                job.get("source") == "adopted"
                or unknown_completion
                or status not in ("stopped", "stopping", "completed", "failed", "interrupted")
            )
            if status != "stopped" and needs_status:
                final = (job.get("containers") or {}).get("run") or (names[-1] if names else None)
                state = states.get(final) or {}
                if state.get("Status") in ("exited", "dead") and type(state.get("ExitCode")) is int:
                    code = state["ExitCode"]
                    failed = code != 0 or state["Status"] == "dead"
                    return dict(
                        status="failed" if failed else "exited",
                        source="container",
                        error=f"容器状态 {state['Status']}，退出码 {code}" if failed else None,
                    )
                if status == "running":
                    return dict(status="interrupted", source="container")
        except (OSError, ValueError, subprocess.SubprocessError, LabError) as exc:
            return dict(status="unknown", source="container", error=str(exc))
    if status == "completed":
        code = job.get("exit_code")
        if type(code) is not int:
            return dict(status="unknown", source="job", error="缺少已确认的退出码")
        return dict(
            status="failed" if code else "exited",
            source="job",
            error=(job.get("error") or f"退出码 {code}") if code else None,
        )
    if status in ("stopped", "failed", "interrupted"):
        return dict(status=status, source="job", error=job.get("error"))
    return dict(status="unknown", source="unobserved", error=job.get("error"))


_RUN_DISPLAY = {}
_RUN_DISPLAY_LOCK = threading.RLock()


def _terminal_display_path(root, name):
    filename = hashlib.sha256(name.encode()).hexdigest() + ".json"
    return lab_state_dir(root) / "terminal-display" / filename


def _clear_run_display(root, name):
    with _RUN_DISPLAY_LOCK:
        _RUN_DISPLAY.pop((str(root), name), None)
        try:
            _terminal_display_path(root, name).unlink(missing_ok=True)
        except OSError:
            pass


def _terminal_receipt(root, name, generation):
    with _RUN_DISPLAY_LOCK:
        saved = _RUN_DISPLAY.get((str(root), name))
        if saved is None:
            saved = _read_json(_terminal_display_path(root, name))
        if not isinstance(saved, dict) or not isinstance(saved.get("usage"), dict) or not saved.get("status"):
            return {}
        if generation is not None and saved.get("generation") != generation:
            return {}
        return saved


def _store_display(root, name, receipt):
    """Replace a receipt under the display lock. Never persist live observations."""
    key = (str(root), name)
    if len(_RUN_DISPLAY) >= 512 and key not in _RUN_DISPLAY:
        _RUN_DISPLAY.pop(next(iter(_RUN_DISPLAY)))
    _RUN_DISPLAY[key] = receipt
    if receipt["finalized"] and receipt.get("generation") is not None:
        try:
            _write_json(_terminal_display_path(root, name), receipt)
        except OSError:
            pass


def _audit_legacy_receipt(root, row, saved):
    archive = _list_run_state(root, Path(row["run_dir"]))
    if archive.get("error") or not isinstance(archive.get("result"), dict):
        return saved["status"]
    name = row["name"]
    status, _ = _audited_display(saved["status"], {}, archive)
    with _RUN_DISPLAY_LOCK:
        current = _terminal_receipt(root, name, None)
        if current != saved:
            return current.get("status", "unknown")
        _store_display(root, name, dict(saved, status=status, audited=True))
    return status


def _sync_exited_archive(root, name, job, container):
    """Read a fresh mirror before accepting terminal usage."""
    generation = (job or {}).get("started_at")
    previous = _terminal_receipt(root, name, generation)
    if previous.get("finalized") and previous.get("exit_synced"):
        return None
    if container.get("mirror_only"):
        return _pull_volume_run(root, container, force=True)
    return sync_container_run(root, container, force=True)


def _final_evaluation_failure(archive):
    """A committed audit with zero coverage does not measure answer quality."""
    result = archive.get("result")
    if not isinstance(result, dict):
        return None
    selected = archive.get("selected_version") or result.get("selected_version")
    for row in reversed(archive.get("evaluations") or []):
        if row.get("split") != "test" or any(row.get(k) for k in ("is_probe", "is_showcase", "attempt_id")):
            continue
        if selected and row.get("snapshot_id") != selected:
            continue
        if row.get("complete") is not True or row.get("coverage") != 0:
            return None
        attempts = archive.get("attempts")
        if isinstance(attempts, dict) and any(
            "Broker create failed" in str(item.get("reason")) for item in attempts.values()
        ):
            return "最终评测覆盖率为 0%，Broker 创建任务失败。请核对推理策略、调用上限和镜像后从模板新建实验。"
        return "最终评测覆盖率为 0%，没有有效作答。请检查任务执行记录后从模板新建实验。"
    return None


def _audited_display(status, execution, archive):
    audit_error = _final_evaluation_failure(archive) if status == "completed" else None
    if audit_error:
        return "failed", dict(execution, error=audit_error)
    return status, execution


def _run_display_state(
    root, name, job, archive, execution, *, sync_error=None, exit_synced=False, read_only=False
):
    job = job or {}
    generation = job.get("started_at") or archive.get("run_id")
    usage = dict(archive.get("usage") or {})
    tokens = usage.get("reported_tokens")
    if tokens is None and (usage.get("known_tokens") or usage.get("known_token_records", usage.get("complete"))):
        tokens = usage.get("known_tokens")
    usage["display_tokens"] = tokens
    if execution.get("source") == "archive_copy":
        # Snapshot labels must expire with the archive signature, not become
        # a frozen execution receipt reused after this directory changes.
        status, execution = _audited_display(execution["status"], execution, archive)
        return status, execution, usage
    read_error = sync_error or archive.get("error") or "; ".join(usage.get("errors") or [])
    status = execution["status"]
    if status == "exited":
        status = "completed" if archive.get("result") is not None and not read_error else "unknown"
        if status == "unknown":
            execution = dict(execution, error=read_error or "执行已退出，正式结果尚不可用")
    if status == "interrupted":
        status = "failed"
    status, execution = _audited_display(status, execution, archive)

    with _RUN_DISPLAY_LOCK:
        path = _terminal_display_path(root, name)
        previous = _terminal_receipt(root, name, generation)
        if previous and (previous.get("status") != "completed" or previous.get("finalized")):
            if execution["status"] == "unknown" or (status == "unknown" and read_error):
                status, execution = _audited_display(previous["status"], execution, archive)
                if not read_only and status != previous["status"] and not archive.get("error"):
                    _store_display(root, name, dict(previous, status=status, audited=True))
                    _invalidate_display_views(root)
                return status, execution, dict(previous["usage"])
        finalized = False
        changed = False
        synced = exit_synced and not read_error
        if status in ("completed", "stopped", "failed"):
            if read_error:
                execution = dict(execution, error=execution.get("error") or read_error)
            if previous.get("status") == status and previous.get("finalized"):
                usage = dict(previous["usage"])
                finalized = True
                changed = synced and not previous.get("exit_synced")
                synced = synced or previous.get("exit_synced", False)
            elif not read_error:
                finalized = True
                changed = True
        elif not read_only and status == "running" and previous.get("finalized"):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if not read_only and status != "unknown":
            receipt = dict(
                generation=generation, status=status, usage=usage, finalized=finalized,
                audited=finalized, exit_synced=synced,
            )
            if receipt != previous:
                _store_display(root, name, receipt)
            if changed:
                _invalidate_display_views(root)
    return status, execution, usage


def _invalidate_display_views(root):
    _COMPARE_CACHE.clear()
    try:
        _invalidate_overview(root)
    except OSError:
        pass


def _framework_run_entry(item):
    config = item.get("Config") or {}
    tokens = [str(token) for token in [*(config.get("Entrypoint") or []), *(config.get("Cmd") or [])]]
    if not tokens:
        return False
    executable = Path(tokens[0]).name
    if executable == "corsi":
        command = tokens[1:]
    elif executable.startswith("python") and tokens[1:3] == ["-m", "corsi"]:
        command = tokens[3:]
    elif executable == "uv" and tokens[1:2] == ["run"]:
        index = next((i for i in range(2, len(tokens)) if Path(tokens[i]).name == "corsi"), None)
        command = tokens[index + 1:] if index is not None else []
    else:
        return False
    # Historical containers retain the command and framework version they were created with.
    if command[:1] == ["run"]:
        return "--resume" in command or "--run-dir" in command
    return command[:2] == ["experiment", "run"] and "--resume" in command


_CHECKPOINT_REQUEST = """
import json, sys
action, directory = sys.argv[1:]
request = json.load(sys.stdin)
try:
    if action == "list":
        from corsi.kernel.checkpoint import catalog
        result = catalog.history(directory)
    else:
        from corsi.kernel.checkpoint import branch
        result = getattr(branch, action)(directory, **request)
    print(json.dumps({"result": result}))
except (OSError, ValueError, RuntimeError) as exc:
    print(json.dumps({"error": str(exc)}))
"""


def _checkpoint_query(root, action, directory, request):
    if sys.platform != "win32":
        return framework_json(root, _CHECKPOINT_REQUEST, action, directory, payload=request)
    # The read-only catalog has no POSIX execution requirements. Read the NTFS
    # archive locally instead of crossing the Docker mount for each artifact.
    if action == "list" and (root / "corsi/kernel/checkpoint/catalog.py").is_file():
        try:
            return framework_json(root, _CHECKPOINT_REQUEST, action, directory, payload=request)
        except LabError as exc:
            if exc.code != "YAML_VALIDATOR":
                raise
            # Standalone installations may only have a usable framework inside Docker.
    # Preview and create construct components. Keep them inside the isolated runtime.
    docker = _docker_bin()
    if not docker:
        raise LabError("DOCKER_MISSING", "Windows 检查点需要 Docker Desktop，请先启动 Docker")
    argv = [
        docker,
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--pull",
        "never",
        "--mount",
        docker_mount(directory.resolve(), "/source", readonly=True),
    ]
    image = str(read_settings(root).get("image") or DEFAULT_IMAGE).strip()
    if not image:
        raise LabError("IMAGE_REQUIRED", "Windows 检查点容器模式需要显式配置镜像（settings.image）")
    with tempfile.TemporaryDirectory(dir=local_runs_dir(root), prefix=".checkpoint-") as temp:
        if action == "create":
            destination = Path(request["output"])
            if destination.exists() or destination.is_symlink():
                raise LabError("RUN_EXISTS", "运行名已存在，请换一个名称")
            argv.extend(["--mount", docker_mount(Path(temp).resolve(), "/export")])
            request = dict(request, output="/export/branch")
        argv.extend(
            [
                "--entrypoint",
                "/opt/corsi-env/bin/python",
                image,
                "-I",
                "-c",
                _CHECKPOINT_REQUEST,
                action,
                "/source",
            ]
        )
        try:
            result = subprocess.run(
                argv,
                input=json.dumps(request),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            response = json.loads(result.stdout.splitlines()[-1])
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            raise LabError("CHECKPOINT", f"无法读取检查点，请检查 Docker 和本地镜像 {image}") from None
        if action == "create" and "result" in response:
            # Windows rename is atomic and refuses an existing destination.
            try:
                (Path(temp) / "branch").rename(destination)
            except OSError:
                raise LabError("CHECKPOINT", "无法保存分支，请检查名称冲突和目录权限") from None
        return response


def checkpoint_request(root, payload):
    name = _safe_name(payload.get("name"), "运行名")
    action = payload.get("action")
    if action not in ("list", "preview", "create"):
        raise LabError("CHECKPOINT_ACTION", "请选择列出、预览或创建")
    run_root, container = resolve_run_root(root, name)
    pairs = discover_run_dirs(run_root) if run_root.is_dir() else []
    if len(pairs) != 1:
        raise LabError("RUN_NOT_FOUND", "需要唯一的正式运行归档")
    directory = pairs[0][1]
    request = {}
    if action != "list":
        selection = payload.get("selection")
        if (
            not isinstance(selection, dict)
            or set(selection) - {"source_run_id", "node_id", "snapshot_id", "checkpoint_id"}
            or not selection.get("source_run_id")
        ):
            raise LabError("CHECKPOINT_SELECTION", "需要归档中的来源运行 ID 和历史点")
        overrides = payload.get("overrides")
        _reject_yaml_credentials(overrides)
        request = dict(selection=selection, overrides=overrides)
    if action == "create":
        destination = _safe_name(payload.get("branch_name"), "分支名")
        workspace = local_runs_dir(root)
        workspace.mkdir(exist_ok=True)
        request["output"] = str(run_directory(root, destination))
    if container is not None and not (directory / "snapshots").is_dir():
        if container.get("mirror_only"):
            raise LabError("CHECKPOINT_ARCHIVE", "镜像缺少完整快照，需要可访问的正式运行目录")
        with tempfile.TemporaryDirectory(prefix="checkpoint-source-") as temporary:
            directory = Path(temporary)
            copied = _copy_container_run(
                container,
                directory,
                entries=(
                    *CONTAINER_COPY_ENTRIES,
                    "snapshots",
                    ".corsi-store/objects",
                    "checkpoints",
                    "preparation",
                    "executions",
                    "experience",
                ),
            )
            if not copied["success"]:
                raise LabError("CHECKPOINT_ARCHIVE", copied["error"])
            response = _checkpoint_query(root, action, directory, request)
    else:
        response = _checkpoint_query(root, action, directory, request)
    if "error" in response:
        raise LabError("CHECKPOINT", response["error"])
    return dict(success=True, **response["result"])


def _is_checkpoint_branch(directory):
    token = hashlib.sha256(b"branch:import").hexdigest()
    return (directory / "runtime" / f"{token}.json").is_file()


def _resume_windows_branch(root, name, run_root, payload, job):
    previous_env = (job or {}).get("env_file")
    env_file = resolve_env_file(root, {"env_file": previous_env} if previous_env else payload)
    image = str(
        (job or {}).get("image")
        or payload.get("image")
        or read_settings(root).get("image")
        or DEFAULT_IMAGE
    ).strip()
    if not image:
        raise LabError("IMAGE_REQUIRED", "恢复 Windows 分支容器模式需要显式配置镜像（image 或 settings.image）")
    commands = build_pipeline(root, name, "", image, env_file, ("run",), checkpoint_branch=True)
    if payload.get("dry_run", True):
        return dict(success=True, dry_run=True, run_name=name, commands=commands)
    if payload.get("confirm") is not True:
        raise LabError("CONFIRM_REQUIRED", "运行分支可能调用模型，需要 confirm=true")
    with _JOBS_LOCK:
        jobs = read_jobs(root)
        jobs["jobs"][name] = dict(
            run_name=name,
            run_root=str(run_root),
            host=False,
            image=image,
            env_file=str(env_file) if env_file else None,
            status="running",
            current_step="run",
            started_at=now_iso(),
            steps=["run"],
            logs={"run": commands[0]["log"]},
            containers={"run": commands[0]["container"]},
        )
        save_jobs(root, jobs)
    launch_pipeline(root, name, commands)
    return dict(success=True, dry_run=False, run_name=name)


def _resume_branch(root, name, run_root, payload, job):
    if sys.platform == "win32":
        return _resume_windows_branch(root, name, run_root, payload, job)
    python = _framework_python(root)
    argv = []
    env_file = resolve_env_file(root, payload)
    if env_file:
        uv = shutil.which("uv")
        if uv is None:
            raise LabError("CHECKPOINT_ENV", "加载凭证文件需要 uv")
        argv += [uv, "run", "--no-project", "--python", python, "--env-file", str(env_file)]
    argv += [python, "-m", "corsi", "run", "--resume", "--output", str(run_root), "--format", "json"]
    command = dict(step="run", argv=argv, host=True, managed=True, log=str(run_root / "logs" / "lab-run.log"))
    if payload.get("dry_run", True):
        return dict(success=True, dry_run=True, run_name=name, commands=[command])
    if payload.get("confirm") is not True:
        raise LabError("CONFIRM_REQUIRED", "运行分支可能调用模型，需要 confirm=true")
    with _JOBS_LOCK:
        jobs = read_jobs(root)
        jobs["jobs"][name] = dict(
            job or {},
            run_name=name,
            run_root=str(run_root),
            host=True,
            status="running",
            current_step="run",
            started_at=now_iso(),
        )
        save_jobs(root, jobs)
    env = dict(models.pipeline_environment(env_file), PYTHONPATH=str(root))
    launch_pipeline(root, name, [command], env=env)
    return dict(success=True, dry_run=False, run_name=name)


def resume_run(root: Path, payload: dict[str, Any]):
    """Submit the original run to the framework; never repair its business state."""
    name = _safe_name(payload.get("name"), "运行名")
    with _CONTROL_LOCK:
        job = read_jobs(root)["jobs"].get(name)
        run_root, container = resolve_run_root(root, name)
        state = execution_state(root, name, job, container)
        thread = _PIPELINES.get((root, name))
        branch = container is None and _is_checkpoint_branch(run_root)
        fresh_branch = branch and job is None and state["source"] == "unobserved"
        busy = state["status"] in ("running", "stopping", "unknown") and not fresh_branch
        if busy or (thread and thread.is_alive()):
            raise LabError("RUN_BUSY", "执行尚未确认退出，不能恢复")
        if job and not fresh_branch:
            directories = discover_run_dirs(run_root)
            directory = directories[0][1] if directories else None
            archive = _read_archive(directory) if directory else {}
            guidance = _recovery_guidance(directory, job, state, archive)
            if guidance:
                raise LabError("RESUME_BLOCKED", guidance["message"])
        if branch:
            return _resume_branch(root, name, run_root, payload, job)
        if job and job.get("experiment") and container is None:
            if job.get("source") == "adopted":
                raise LabError("RESUME_ENTRY_UNKNOWN", "无法确认接管容器的原运行入口")
            if job.get("kind") == "artifact":
                return start_artifact_run(
                    root,
                    name,
                    job["experiment"],
                    dict(payload, env_file=job.get("env_file"), resume=True),
                )
            return _start_run(
                root,
                dict(
                    payload,
                    run_name=name,
                    experiment=job["experiment"],
                    image=job.get("image"),
                    steps=["run"],
                    env_file=job.get("env_file"),
                    resume=True,
                ),
            )
        if container and not container.get("mirror_only"):
            inspected = _inspect_containers([container["container"]])
            if not inspected or not _framework_run_entry(inspected[0]):
                raise LabError("RESUME_ENTRY_UNKNOWN", "容器没有可确认的框架 run 入口")
            command = dict(
                step="run",
                argv=[_docker_bin(), "start", "--attach", container["container"]],
                log=str(lab_state_dir(root) / "control-logs" / f"{name}-resume.log"),
                managed=True,
            )
            if payload.get("dry_run", True):
                return dict(success=True, dry_run=True, run_name=name, commands=[command])
            if payload.get("confirm") is not True:
                raise LabError("CONFIRM_REQUIRED", "恢复可能调用模型，需要 confirm=true")
            with _JOBS_LOCK:
                jobs = read_jobs(root)
                jobs["jobs"][name] = dict(
                    job or {},
                    run_name=name,
                    run_root=str(run_root),
                    status="running",
                    current_step="run",
                    container=container["container"],
                    started_at=now_iso(),
                )
                save_jobs(root, jobs)
            launch_pipeline(root, name, [command])
            return dict(success=True, dry_run=False, run_name=name)
        raise LabError("RESUME_ENTRY_UNKNOWN", "缺少原启动配置或可重启容器，无法确定恢复入口")


_PIPELINES: dict[tuple[Path, str], threading.Thread] = {}
_STOPPING: set[tuple[Path, str]] = set()


def launch_pipeline(root, name, commands, env=None):
    args = (root, name, commands, env) if env is not None else (root, name, commands)
    # MCP runs in a different process and cannot inspect _PIPELINES during step transitions.
    lease = ExitStack()
    job = read_jobs(root)["jobs"].get(name) or {}
    if job.get("reviewed_recipe"):
        lease.enter_context(models.storage.pipeline_lock(run_directory(root, name)))

    def execute():
        with lease:
            _execute_pipeline(*args)

    thread = threading.Thread(target=execute, name=f"rsi-lab-{name}", daemon=True)
    _PIPELINES[root, name] = thread
    try:
        thread.start()
    except RuntimeError:
        lease.close()
        raise


def _stop_execution(root, name, names):
    try:
        # Kill the execution container, not just the docker client in this Gateway.
        for container_name in names:
            inspected = _inspect_controlled([container_name])
            if inspected and (inspected[0].get("State") or {}).get("Running"):
                done = docker_text(["stop", "--time", "20", container_name], timeout=45)
                if done is None:
                    raise LabError("STOP_FAILED", f"停止容器失败：{container_name}")
        inspected = _inspect_controlled(names)
        if any((item.get("State") or {}).get("Running") for item in inspected):
            raise LabError("STOP_UNCONFIRMED", "执行容器仍在运行")
        # A daemon failure must not look like confirmed container absence.
        if docker_text(["info", "--format", "{{.ServerVersion}}"], timeout=15) is None:
            raise LabError("STOP_UNCONFIRMED", "无法向 Docker 确认执行已退出")
        process = _PROCESSES.get((root, name))
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        # Recheck after the client exits as well: a stop may race Docker create/start.
        for item in _inspect_controlled(names):
            if (item.get("State") or {}).get("Running"):
                if docker_text(["stop", "--time", "20", str(item["Id"])], timeout=45) is None:
                    raise LabError("STOP_UNCONFIRMED", "并发启动的容器未确认停止")
        if any((item.get("State") or {}).get("Running") for item in _inspect_controlled(names)):
            raise LabError("STOP_UNCONFIRMED", "相关执行仍在运行")
        with _CONTROL_LOCK:
            _job_update(root, name, status="stopped", finished_at=now_iso(), current_step=None, error=None)
    except Exception as exc:
        # Keep stopping on uncertainty. The user can retry; never claim exit.
        _job_update(root, name, status="stopping", error=str(exc))
    finally:
        with _CONTROL_LOCK:
            _STOPPING.discard((root, name))


def _stop_host_run(root, name):
    try:
        job = read_jobs(root)["jobs"].get(name) or {}
        run_dir = _resolve_host_run_dir(root, name, job)
        lease_checked = False
        if _has_lease_markers(run_dir, require_owner=True):
            lease_checked = True
            liveness = _stop_run_verified(run_dir)
            if liveness.lock_held:
                raise LabError("STOP_UNCONFIRMED", liveness.reason or "宿主进程身份无法确认或未退出")

        # Always verify and stop any live child process or tracked host_pid even if
        # stale lease markers from an earlier step already showed lock_held=False.
        process = _PROCESSES.get((root, name))
        if process is not None and process.poll() is None:
            if lease_checked:
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            if process.poll() is None:
                if os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    os.killpg(process.pid, signal.SIGINT)
                if process.wait(timeout=45) not in (0, 130, -signal.SIGINT):
                    raise LabError("STOP_UNCONFIRMED", "宿主进程未确认完成停止交接")
        elif process is None:
            host_pid = _host_pid_int(job.get("host_pid"))
            host_token = job.get("host_proc_start_token")
            has_token = isinstance(host_token, str) and bool(host_token)
            if host_pid is None or not has_token:
                if not lease_checked:
                    raise LabError("STOP_UNCONFIRMED", "缺少宿主进程身份令牌，无法确认停止")
                if host_pid is not None and _probe_host_pid_alive(host_pid) is not False:
                    raise LabError("STOP_UNCONFIRMED", "缺少宿主进程身份令牌，无法确认宿主进程已退出")
            else:
                id_state = _process_identity_state(host_pid, host_token)
                if id_state == "unknown":
                    raise LabError("STOP_UNCONFIRMED", "无法确认宿主进程身份，拒绝发送信号")
                if id_state == "mismatch" and not lease_checked:
                    raise LabError("STOP_UNCONFIRMED", "宿主进程身份不匹配，拒绝发送信号")
                if id_state == "match":
                    pgid = _get_process_group_id(host_pid) or host_pid
                    _signal_process_group_verified(host_pid, pgid, host_token, signal.SIGTERM)
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and _process_identity_state(host_pid, host_token) == "match":
                        time.sleep(0.05)
                    if _process_identity_state(host_pid, host_token) == "match":
                        _signal_process_group_verified(host_pid, pgid, host_token, signal.SIGKILL)
                        kill_deadline = time.monotonic() + 2.0
                        while (
                            time.monotonic() < kill_deadline
                            and _process_identity_state(host_pid, host_token) == "match"
                        ):
                            time.sleep(0.05)
                    if _process_identity_state(host_pid, host_token) in ("match", "unknown"):
                        raise LabError("STOP_UNCONFIRMED", "宿主进程未在超时内退出")
        _job_update(root, name, status="stopped", finished_at=now_iso(), current_step=None, error=None)
    except (LabError, OSError, subprocess.SubprocessError) as exc:
        _job_update(root, name, status="stopping", error=str(exc))
    finally:
        with _CONTROL_LOCK:
            _STOPPING.discard((root, name))


def stop_run(root: Path, run_name: str) -> dict[str, Any]:
    name = _safe_name(run_name, "运行名")
    with _CONTROL_LOCK:
        if (root, name) in _STOPPING:
            return dict(success=True, stopped=False, status="stopping")
        job = read_jobs(root)["jobs"].get(name)
        container = _container_index(root).get(name) if not job else None
        is_host_job = bool(job and job.get("host"))
        is_container_job = container is not None or bool(
            job and (job.get("container") or job.get("containers") or job.get("container_id"))
        )
        host_run_dir = _resolve_host_run_dir(root, name, job) if (is_host_job or not is_container_job) else None
        has_host_lease = _has_lease_markers(host_run_dir, require_owner=True)
        host = is_host_job or (not job and not is_container_job and has_host_lease)
        names = _execution_names(name, job or {}, container)
        if not names and not host:
            raise LabError("JOB_NOT_FOUND", "没有可控制的运行")
        if host:
            observed = execution_state(root, name, job)
            if observed["status"] != "running" or not observed.get("can_stop", observed["source"] == "process"):
                raise LabError("STOP_UNCONFIRMED", "无法核对正在运行的宿主进程身份，未提交停止请求")
        if not host and not _docker_bin():
            raise LabError("STOP_UNCONFIRMED", "Docker 不可用，无法确认停止")
        with _JOBS_LOCK:
            jobs = read_jobs(root)
            fallback_entry = dict(run_name=name, host=True) if host else dict(run_name=name, container=names[0])
            current = jobs["jobs"].setdefault(name, fallback_entry)
            current.update(status="stopping", stop_requested_at=now_iso(), error=None)
            save_jobs(root, jobs)
        _STOPPING.add((root, name))
        target, args = (_stop_host_run, (root, name)) if host else (_stop_execution, (root, name, names))
        threading.Thread(target=target, args=args, daemon=True, name=f"rsi-stop-{name}").start()
        return dict(success=True, stopped=False, status="stopping")


def delete_run(
    root: Path,
    run_name: str,
    *,
    delete_volume: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete one experiment: job entry, mirror, host record, container and volume.

    Deleting is irreversible, so running experiments are refused (stop them first) and
    ``dry_run`` reports exactly what would be removed without touching anything.
    """
    with control_dispatch():
        return _delete_run(root, run_name, delete_volume=delete_volume, dry_run=dry_run)


def _delete_run(root: Path, run_name: str, *, delete_volume: bool, dry_run: bool) -> dict[str, Any]:
    name = _safe_name(run_name, "运行名")
    active = read_jobs(root)["jobs"].get(name) or {}
    if active.get("source") == "adopted":
        return _delete_adopted_run(root, name, dry_run=dry_run)
    # Check live host lock/process before deleting any host run directory;
    # allow deleting dead artifact runs whose stale jobs.json still says running.
    host_run_dir = _resolve_host_run_dir(root, name, active)
    host_lock_active = False
    if _has_lease_markers(host_run_dir) and not _is_container_owner(host_run_dir):
        host_liveness = _resolve_run_liveness(host_run_dir)
        host_lock_active = (
            host_liveness.lock_held
            or host_liveness.status == "running"
            or host_liveness.reason == "lock_probe_failed"
        )
    process = _PROCESSES.get((root, name))
    pipeline = _PIPELINES.get((root, name))
    in_proc_active = (
        (root, name) in _STOPPING
        or (process is not None and process.poll() is None)
        or (pipeline is not None and pipeline.is_alive() and active.get("status") in ("running", "stopping"))
    )
    if host_lock_active or in_proc_active:
        raise LabError("RUN_ACTIVE", f"实验仍在运行，请先停止再删除：{name}")
    if active.get("host") and active.get("status") in ("running", "stopping"):
        observed = execution_state(root, name, active)
        if observed.get("status") in ("running", "stopping", "unknown"):
            raise LabError("RUN_ACTIVE", f"实验仍在运行，请先停止再删除：{name}")
    if (
        active.get("kind") in ("artifact", "model")
        and not active.get("host")
        and active.get("status") in ("running", "stopping")
    ):
        raise LabError("RUN_ACTIVE", f"实验仍在运行，请先停止再删除：{name}")
    container = _container_index(root).get(name)
    if container is not None:
        name = str(container.get("run_name") or name)
    host_root = run_directory(root, name)
    mirror_root = container_mirror_root(root) / name
    container_name = str((container or {}).get("container") or f"{CONTAINER_PREFIX}{name}")
    volume_name = str((container or {}).get("volume") or "")
    if active.get("runner") == "cannbench-product":
        container_name = active["containers"]["run"]
        owned_volume = active["volume"]
        if docker_text(["volume", "inspect", "--format", "{{.Name}}", owned_volume], timeout=10):
            volume_name = owned_volume

    inspected: list[dict[str, Any]] = []
    if _docker_bin() is not None:
        inspected = _inspect_containers([container_name])
    exists = bool(inspected)
    state = (inspected[0].get("State") or {}) if inspected else {}
    if exists and str(state.get("Status") or "") == "running":
        raise LabError("RUN_ACTIVE", f"实验仍在运行，请先停止再删除：{name}")
    if exists and not volume_name:
        described = _describe_container(inspected[0])
        volume_name = str((described or {}).get("volume") or "")
    if not volume_name:
        candidate = f"{CONTAINER_PREFIX}{name}-runs"
        if docker_text(["volume", "inspect", "--format", "{{.Name}}", candidate], timeout=20):
            volume_name = candidate

    jobs = read_jobs(root)
    has_job = name in (jobs.get("jobs") or {})
    plan: dict[str, Any] = {
        "name": name,
        "container": container_name if exists else None,
        "volume": (volume_name or None) if delete_volume else None,
        "volume_kept": volume_name if (volume_name and not delete_volume) else None,
        "mirror": str(mirror_root) if mirror_root.is_dir() else None,
        "host": str(host_root) if host_root.is_dir() else None,
        "job": has_job or None,
    }
    if not any(plan.get(key) for key in ("container", "volume", "mirror", "host", "job")):
        raise LabError("RUN_NOT_FOUND", f"没有可删除的实验记录：{name}")
    if dry_run:
        return {"success": True, "dry_run": True, "plan": plan}

    removed: list[str] = []
    warnings: list[str] = []
    if has_job:
        with _JOBS_LOCK:
            jobs = read_jobs(root)
            jobs["jobs"].pop(name, None)
            save_jobs(root, jobs)
        removed.append("job")
    if exists:
        if docker_text(["rm", "-f", container_name], timeout=120) is not None:
            removed.append("container")
        else:
            warnings.append(f"删除容器失败：{container_name}")
    if delete_volume and volume_name:
        if docker_text(["volume", "rm", volume_name], timeout=120) is not None:
            removed.append("volume")
        else:
            warnings.append(f"删除卷失败（可能仍被其他容器占用）：{volume_name}")
    for label, target in (("mirror", mirror_root), ("host", host_root)):
        if not target.is_dir():
            continue
        shutil.rmtree(target, ignore_errors=True)
        if target.exists():
            warnings.append(f"删除目录失败：{target}")
        else:
            removed.append(label)

    with _CONTAINER_LOCK:
        _CONTAINER_CACHE.pop(str(mirror_root), None)
        _VOLUME_CACHE.pop("volumes", None)
        _STOPPED_CACHE.clear()
    _clear_run_display(root, name)
    _invalidate_overview(root)
    _COMPARE_CACHE.clear()
    return {
        "success": True,
        "deleted": plan,
        "removed": removed,
        "warnings": warnings,
        "name": name,
    }


def _delete_adopted_run(root: Path, name: str, *, dry_run: bool) -> dict[str, Any]:
    """Remove only the bound container and Lab mirror, never external source data."""
    with _CONTROL_LOCK:
        job = read_jobs(root)["jobs"].get(name) or {}
        if job.get("source") != "adopted":
            raise LabError("RUN_CONFLICT", "接管记录已变化，请重新查询")
        if not _docker_bin():
            raise LabError("EXECUTION_UNCERTAIN", "Docker 不可用，无法确认删除条件")
        items = _inspect_controlled([job["container_id"]])
        if any((item.get("State") or {}).get("Running") for item in items):
            raise LabError("RUN_ACTIVE", "实验仍在运行，请先停止")
        mirror = container_mirror_root(root) / name
        plan = dict(
            name=name,
            container=job["container_id"] if items else None,
            mirror=str(mirror) if mirror.is_dir() else None,
            host=None,
            volume=None,
            job=True,
        )
        if dry_run:
            return dict(success=True, dry_run=True, plan=plan)
        # Without -f, a concurrent external restart fails instead of killing it.
        if items and docker_text(["rm", job["container_id"]], timeout=120) is None:
            raise LabError("DELETE_FAILED", "容器删除失败，保留接管记录")
        with _SYNC_LOCK:
            if mirror.is_dir():
                shutil.rmtree(mirror)
        with _JOBS_LOCK:
            jobs = read_jobs(root)
            jobs["jobs"].pop(name, None)
            save_jobs(root, jobs)
        _CONTAINER_CACHE.pop(str(mirror), None)
        _clear_run_display(root, name)
        _invalidate_overview(root)
        _COMPARE_CACHE.clear()
        return dict(
            success=True,
            deleted=plan,
            removed=[key for key in ("container", "mirror", "job") if plan.get(key)],
            warnings=[],
            name=name,
        )
