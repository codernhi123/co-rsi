# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure-stdlib WorkSwarm-native /api/interactive/* controller for JiuwenSwarm Gateway.

Runs inside the Gateway Python environment without importing ``corsi``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SECRET_KEYS = frozenset({"api_key", "base_url", "password", "authorization", "access_token", "secret"})
_MAX_EVENTS = 200
_TURN_TIMEOUT_SEC = 300.0
_HOST_HARNESSES: dict[str, Any] = {
    "default": "jiuwenswarm",
    "runtimes": [
        {
            "id": "jiuwenswarm",
            "label": "JiuwenSwarm (Native)",
            "available": True,
            "version": "host-native",
            "reason": "",
        }
    ],
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_within_root(root: Path, raw_path: str | Path) -> Path:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError("Path escapes lab workspace root")
    return resolved


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    mode: int | None = None
    if target.exists():
        mode = target.stat().st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _check_no_secrets(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEYS:
                raise ValueError("Use credential environment references, not literal credentials")
            _check_no_secrets(item)
    elif isinstance(value, list):
        for item in value:
            _check_no_secrets(item)


def _validate_recipe_bytes(path: Path, data: bytes) -> None:
    text = data.decode("utf-8")
    parsed: Any = None
    if path.suffix.lower() == ".json":
        parsed = json.loads(text)
    else:
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError:
            # Gateway may omit PyYAML; enforce non-empty UTF-8 and literal-secret key check.
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if ":" in stripped:
                    key = stripped.split(":", 1)[0].strip().strip("\"'").lower()
                    if key in _SECRET_KEYS:
                        raise ValueError("Use credential environment references, not literal credentials") from None
            return
        parsed = yaml.safe_load(text)
    if not isinstance(parsed, Mapping):
        raise ValueError("Recipe document must be a YAML/JSON mapping")
    _check_no_secrets(parsed)


def _deep_merge(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _load_records_module() -> Any:
    tools_dir = Path(__file__).resolve().parent
    for candidate in (
        tools_dir / "_corsi_view_records.py",
        tools_dir.parents[2] / "corsi" / "report" / "records.py",
    ):
        if candidate.is_file():
            name = "rsi_lab_records_view_" + _sha256_bytes(str(candidate).encode())[:8]
            spec = importlib.util.spec_from_file_location(name, candidate)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                return mod
    raise RuntimeError("运行记录读取模块不可用，请重新部署插件")


def _parse_cursor(raw_cursor: Any) -> dict[str, Any] | None:
    if raw_cursor is None or raw_cursor == "":
        return None
    if isinstance(raw_cursor, dict):
        return raw_cursor
    parsed = json.loads(str(raw_cursor))
    if not isinstance(parsed, dict):
        raise ValueError("cursor must be a JSON object")
    return parsed


class _StdlibCoreShim:
    """Minimal JSON read/write adapter compatible with NativeSessions."""

    @staticmethod
    def read_managed_json(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def write_managed_json(path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(path, json.dumps(dict(payload), ensure_ascii=False, indent=2).encode("utf-8"))


class NativeInteractiveController:
    """Host-native /api/interactive/* controller using JiuwenSwarm NativeSessions + WS chat."""

    def __init__(
        self,
        workspace_dir: str | Path,
        *,
        native_module: Any,
        node_script: Path | None = None,
        node_binary: str | None = None,
        sessions_factory: Any | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self._native_module = native_module
        self._node_script = node_script or Path(__file__).with_name("rsi_lab_native.cjs")
        self._node_binary = node_binary
        self._sessions_factory = sessions_factory
        self._lock = threading.RLock()
        self._busy = False
        self._session_id: str | None = None
        self._project_id: str | None = None
        self._job_dir: Path | None = None
        self._active_run_id: str | None = None
        self._active_proc: subprocess.Popen[Any] | None = None
        self._gateway_port: int = 19000
        self._recipe_path: Path | None = None
        self._recipe_sha256: str | None = None
        self._events: list[dict[str, Any]] = []

    def _begin_busy(self) -> None:
        with self._lock:
            if self._busy:
                raise RuntimeError("Interactive session is busy with an in-flight request")
            self._busy = True

    def _end_busy(self) -> None:
        with self._lock:
            self._busy = False

    def _resolve_node(self) -> str:
        node = self._node_binary or shutil.which("node")
        if not node:
            raise RuntimeError("未找到 node 可执行文件，无法调用 WorkSwarm 原生对话通道")
        return node

    def _recipe_info(self) -> dict[str, Any]:
        with self._lock:
            if self._recipe_path is None or not self._recipe_path.is_file():
                self._recipe_sha256 = None
                return {"attached": False, "path": None, "sha256": None}
            return {
                "attached": True,
                "path": str(self._recipe_path),
                "sha256": self._recipe_sha256,
            }

    def _attach_recipe_locked(self, raw_path: str | Path) -> dict[str, Any]:
        resolved = _resolve_within_root(self.workspace_dir, raw_path)
        if not resolved.is_file():
            raise FileNotFoundError(f"Recipe file not found: {raw_path}")
        raw = resolved.read_bytes()
        sha = _sha256_bytes(raw)
        self._recipe_path = resolved
        self._recipe_sha256 = sha
        return {"path": str(resolved), "sha256": sha, "content": raw.decode("utf-8")}

    def _sync_recipe_locked(self) -> tuple[bool, dict[str, Any] | None]:
        if self._recipe_path is None or not self._recipe_path.is_file():
            had = self._recipe_sha256 is not None
            self._recipe_sha256 = None
            return had, None
        raw = self._recipe_path.read_bytes()
        sha = _sha256_bytes(raw)
        changed = sha != self._recipe_sha256
        self._recipe_sha256 = sha
        return changed, {"path": str(self._recipe_path), "sha256": sha, "content": raw.decode("utf-8")}

    def _save_recipe(
        self,
        *,
        expected_sha256: str,
        content: str | None = None,
        patch: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> dict[str, Any]:
        if (content is None) == (patch is None):
            return {"success": False, "http_status": 400, "error": "Provide exactly one of 'content' or 'patch'"}
        with self._lock:
            if self._recipe_path is None or not self._recipe_path.is_file():
                return {"success": False, "http_status": 400, "error": "No recipe.yaml attached"}
            current_bytes = self._recipe_path.read_bytes()
            current_sha = _sha256_bytes(current_bytes)
            if current_sha != expected_sha256:
                return {
                    "success": False,
                    "http_status": 409,
                    "status": "hash_conflict",
                    "path": str(self._recipe_path),
                    "expected_sha256": expected_sha256,
                    "current_sha256": current_sha,
                }
            if content is not None:
                new_bytes = content.encode("utf-8")
            else:
                text = current_bytes.decode("utf-8")
                if self._recipe_path.suffix.lower() == ".json":
                    parsed = json.loads(text)
                    merged = _deep_merge(parsed, patch or {})
                    new_bytes = json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8")
                else:
                    try:
                        import yaml  # type: ignore[import-untyped]
                    except ImportError:
                        return {
                            "success": False,
                            "http_status": 400,
                            "error": "YAML patch requires PyYAML in Gateway environment; submit full content instead",
                        }
                    parsed = yaml.safe_load(text)
                    if not isinstance(parsed, Mapping):
                        return {"success": False, "http_status": 400, "error": "Current recipe must be a mapping"}
                    merged = _deep_merge(parsed, patch or {})
                    new_bytes = yaml.safe_dump(merged, sort_keys=False, allow_unicode=True).encode("utf-8")
            if validate:
                _validate_recipe_bytes(self._recipe_path, new_bytes)
            else:
                _validate_recipe_bytes(self._recipe_path, new_bytes)
            _atomic_write_bytes(self._recipe_path, new_bytes)
            new_sha = _sha256_bytes(new_bytes)
            self._recipe_sha256 = new_sha
            return {
                "success": True,
                "status": "updated",
                "path": str(self._recipe_path),
                "sha256": new_sha,
                "content": new_bytes.decode("utf-8"),
            }

    def _status(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            busy = self._busy
            total = len(self._events)
            safe_since = max(0, min(since, total))
            events = list(self._events[safe_since:])
            session_id = self._session_id
            active_run_id = self._active_run_id
        return {
            "success": True,
            "active": session_id is not None,
            "session_id": session_id,
            "active_run_id": active_run_id,
            "busy": busy,
            "harness": "jiuwenswarm",
            "host_managed": True,
            "harnesses": _HOST_HARNESSES,
            "recipe": self._recipe_info(),
            "events": events,
            "event_cursor": total,
        }

    def _start(
        self,
        body: Mapping[str, Any],
        *,
        client: Any,
        loop: asyncio.AbstractEventLoop,
        user_id: str | None,
        gateway_port: int,
    ) -> dict[str, Any]:
        try:
            self._begin_busy()
        except RuntimeError as exc:
            return {"success": False, "http_status": 409, "error": str(exc)}
        try:
            recipe_info = None
            if body.get("recipe_path"):
                with self._lock:
                    attached = self._attach_recipe_locked(body["recipe_path"])
                    recipe_info = {"path": attached["path"], "sha256": attached["sha256"]}
            with self._lock:
                self._gateway_port = gateway_port
                job_dir = self._job_dir
            if job_dir is None:
                job_id = uuid.uuid4().hex
                job_dir = self.workspace_dir / "local_runs" / ".rsi_lab" / "interactive" / job_id
                job_dir.mkdir(parents=True, exist_ok=True)
                status_payload = {
                    "id": job_id,
                    "kind": "interactive",
                    "workspace_dir": str(self.workspace_dir),
                }
                _StdlibCoreShim.write_managed_json(job_dir / "status.json", status_payload)
            factory = self._sessions_factory or self._native_module.NativeSessions
            sessions = factory(_StdlibCoreShim(), client, loop, user_id)
            state = asyncio.run_coroutine_threadsafe(sessions.ensure_session(job_dir), loop).result(timeout=45.0)
            with self._lock:
                self._job_dir = job_dir
                self._session_id = str(state["session_id"])
                self._project_id = str(state["project_id"])
                self._events.clear()
                active_run_id = self._active_run_id
            payload: dict[str, Any] = {
                "success": True,
                "session_id": self._session_id,
                "active_run_id": active_run_id,
                "harness": "jiuwenswarm",
                "host_managed": True,
            }
            if recipe_info is not None:
                payload["recipe"] = recipe_info
            return payload
        finally:
            self._end_busy()

    def _turn(self, body: Mapping[str, Any], *, gateway_port: int) -> dict[str, Any]:
        try:
            self._begin_busy()
        except RuntimeError as exc:
            return {"success": False, "http_status": 409, "error": str(exc)}
        try:
            with self._lock:
                job_dir = self._job_dir
                session_id = self._session_id
                active_run_id = self._active_run_id
                port = gateway_port or self._gateway_port
            if job_dir is None or session_id is None:
                return {"success": False, "http_status": 400, "error": "Native interactive session is not started"}
            cancel_marker = job_dir / "cancel.request"
            if cancel_marker.exists():
                cancel_marker.unlink(missing_ok=True)
            req_file = job_dir / "turn-request.json"
            result_file = job_dir / "turn-result.json"
            result_file.unlink(missing_ok=True)
            _StdlibCoreShim.write_managed_json(
                req_file,
                {"text": str(body.get("text") or ""), "cwd": str(self.workspace_dir)},
            )
            node = self._resolve_node()
            proc = subprocess.Popen(
                [node, str(self._node_script), "interactive", str(port), str(job_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            with self._lock:
                self._active_proc = proc
            try:
                _stdout, stderr = proc.communicate(timeout=_TURN_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                self._cancel_job_best_effort(job_dir, port)
                proc.kill()
                proc.wait(timeout=5.0)
                return {"success": False, "http_status": 504, "error": "WorkSwarm 原生对话超时"}
            finally:
                with self._lock:
                    if self._active_proc is proc:
                        self._active_proc = None
            raw_result = _StdlibCoreShim.read_managed_json(result_file) or {}
            turn_events = raw_result.get("events") if isinstance(raw_result.get("events"), list) else []
            with self._lock:
                self._events.extend(turn_events)
                if len(self._events) > _MAX_EVENTS:
                    self._events = self._events[-_MAX_EVENTS:]
                changed, snap = self._sync_recipe_locked()
            if proc.returncode not in (0, 130) and not raw_result:
                detail = (stderr or "").strip() or f"exit code {proc.returncode}"
                return {"success": False, "http_status": 400, "error": f"WorkSwarm 原生对话失败：{detail}"}
            default_stop = "cancelled" if proc.returncode == 130 else "end_turn"
            return {
                "success": True,
                "session_id": session_id,
                "active_run_id": active_run_id,
                "output_text": str(raw_result.get("output_text") or ""),
                "stop_reason": str(raw_result.get("stop_reason") or default_stop),
                "reported_usage": None,
                "events": turn_events,
                "recipe_changed": changed,
                "recipe_sha256": snap["sha256"] if snap is not None else None,
            }
        finally:
            self._end_busy()

    def _cancel_job_best_effort(self, job_dir: Path, gateway_port: int) -> None:
        cancel_marker = job_dir / "cancel.request"
        with contextlib.suppress(OSError):
            cancel_marker.write_text("cancel\n", encoding="utf-8")
        with contextlib.suppress(Exception):
            node = self._resolve_node()
            subprocess.run(
                [node, str(self._node_script), "cancel", str(gateway_port), str(job_dir)],
                capture_output=True,
                timeout=5.0,
                check=False,
            )

    def close(self) -> None:
        """Cancel any active native turn and clear the current session handle."""
        with self._lock:
            proc = self._active_proc
            job_dir = self._job_dir
            port = self._gateway_port
            self._session_id = None
            self._project_id = None
            self._job_dir = None
        if job_dir is not None and proc is not None and proc.poll() is None:
            self._cancel_job_best_effort(job_dir, port)
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=2.0)
        with self._lock:
            if self._active_proc is proc:
                self._active_proc = None
            self._busy = False

    def handle(
        self,
        method: str,
        path: str,
        query: Mapping[str, Any],
        body: Mapping[str, Any],
        *,
        client: Any,
        loop: asyncio.AbstractEventLoop,
        user_id: str | None,
        gateway_port: int,
    ) -> dict[str, Any]:
        """Dispatch one /api/interactive/* request mirroring standalone Lab response contracts."""
        try:
            if path == "/api/interactive/status" and method == "GET":
                return self._status(int(query.get("since") or 0))
            if path == "/api/interactive/start" and method == "POST":
                return self._start(body, client=client, loop=loop, user_id=user_id, gateway_port=gateway_port)
            if path == "/api/interactive/turn" and method == "POST":
                return self._turn(body, gateway_port=gateway_port)
            if path == "/api/interactive/switch" and method == "POST":
                return {
                    "success": False,
                    "http_status": 400,
                    "error": "WorkSwarm 宿主插件统一使用原生 JiuwenSwarm Agent，不支持切换外部 ACP 命令",
                }
            if path == "/api/interactive/recipe" and method == "GET":
                with self._lock:
                    changed, snap = self._sync_recipe_locked()
                if snap is None:
                    return {
                        "success": True,
                        "attached": False,
                        "path": None,
                        "sha256": None,
                        "content": None,
                        "changed": False,
                    }
                return {"success": True, "attached": True, **snap, "changed": changed}
            if path == "/api/interactive/recipe" and method == "POST":
                if body.get("recipe_path") and not body.get("expected_sha256"):
                    with self._lock:
                        attached = self._attach_recipe_locked(body["recipe_path"])
                    return {"success": True, "status": "attached", "attached": True, **attached}
                return self._save_recipe(
                    expected_sha256=str(body.get("expected_sha256") or ""),
                    content=body.get("content"),
                    patch=body.get("patch"),
                    validate=bool(body.get("validate", True)),
                )
            if path == "/api/interactive/records" and method == "GET":
                limit = int(query.get("limit") or 200)
                cursor = _parse_cursor(query.get("cursor"))
                run_dir = _resolve_within_root(self.workspace_dir, query["run_dir"])
                records_mod = _load_records_module()
                paged = records_mod.page(
                    run_dir,
                    stream=str(query.get("stream") or "archive"),
                    cursor=cursor,
                    limit=limit,
                )
                return {"success": True, **paged}
            if path == "/api/interactive/close" and method == "POST":
                self.close()
                return {"success": True}
            return {"success": False, "http_status": 404, "error": f"Unknown interactive endpoint: {method} {path}"}
        except (KeyError, ValueError, FileNotFoundError) as exc:
            return {"success": False, "http_status": 400, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - host RPC must return structured error
            return {"success": False, "http_status": 400, "error": str(exc) or exc.__class__.__name__}
