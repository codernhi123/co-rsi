# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone entry: python -m corsi.lab.server --root <existing checkout>."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import importlib.util
import json
import logging
import mimetypes
import signal
import threading
from pathlib import Path
from urllib.parse import parse_qsl, unquote

from .harnesses import Registry
from .http import JsonHandler, LocalServer
from .interactive import LabInteractiveController, SessionBusyError, default_liteagent_spawn_spec

APP = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)
CONTROL_TIMEOUT_SEC = 30.0
TURN_TIMEOUT_SEC = 300.0


def load_api():
    path = APP / "tools/rsi_lab_api.py"
    spec = importlib.util.spec_from_file_location("standalone_lab_api", path)
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    return api


def _default_planners():
    return {
        "default": "liteagent",
        "runtimes": [
            {
                "id": "liteagent",
                "label": "LiteAgent (ACP)",
                "available": True,
                "version": "builtin-acp",
                "reason": "",
            }
        ],
    }


def capabilities(server, snapshot=None):
    snapshot = snapshot or server.registry.view()
    items = snapshot["items"]
    ready = {item["id"] for item in items if item["connected"] and "planner" in item["ready"]}
    runtimes = [
        {
            "id": item["id"],
            "label": item["label"],
            "available": True,
            "version": item.get("version", ""),
            "reason": "",
        }
        for item in items
        if item["id"] in ready
    ]
    default = "liteagent" if "liteagent" in ready else next(iter(ready), "liteagent")
    return {
        "assistant": True,
        "dataset_agent": False,
        "planners": {"default": default, "runtimes": runtimes},
    }


def prepare_request(server, path, params):
    if path in ("/api/settings", "/api/experiment") and params.get("agent_backend") in ("workswarm", "codex"):
        server.registry.require("worker", params["agent_backend"])
    checked = path in ("/api/start", "/api/experiment") and "harness_revision" in params
    if checked and params["harness_revision"] != server.registry.revision():
        raise ValueError("Harness 接入已更新，请刷新后重新核对方案")
    if path == "/api/dataset-import" and params.get("action") not in ("inspect", "apply", "cancel"):
        raise ValueError("AI 数据集适配生成需要外部宿主 Agent launcher")


def dispatch(server, method, path, query, body):
    registry = server.registry
    if path == "/api/harnesses":
        if method == "POST" and body.get("action") == "install":
            raise ValueError("请通过用户环境手动安装可选外部 Harness 运行时")
        snapshot = registry.change(body) if method == "POST" else registry.view()
        return dict(success=True, harnesses=snapshot, capabilities=capabilities(server, snapshot))
    if method == "POST":
        prepare_request(server, path, body)
    context = server.api.load_core().models.registry
    token = context.set(None if path == "/api/resume" else registry)
    try:
        result = server.api.dispatch(
            method, path, query, body, default_root=str(server.root), native_agent=None
        )
    finally:
        context.reset(token)
    if result.get("success") and path in ("/api/bootstrap", "/api/meta"):
        snapshot = registry.view()
        result = {**result, "harnesses": snapshot, "capabilities": capabilities(server, snapshot)}
        if path == "/api/meta":
            result["runtime"] = "standalone"
    return result


class _AsyncLoopRunner:
    """Dedicated background asyncio event loop thread for LabInteractiveController."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._stop_lock = threading.Lock()
        self._stopped = False
        self._thread = threading.Thread(target=self._run, name="corsi-lab-interactive", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def call(self, coro, *, timeout: float = CONTROL_TIMEOUT_SEC):
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError:
            future.cancel()
            raise

    def stop(self) -> None:
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5.0)
        if not self._loop.is_closed():
            self._loop.close()


def _resolve_within_root(root: Path, raw_path: str | Path) -> Path:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError("Path escapes lab workspace root")
    return resolved


def _resolve_planner_model_env(server) -> dict[str, str]:
    """Read saved planner model credentials from rsi_lab_models into subprocess env."""
    try:
        core = server.api.load_core()
        models = core.models
        config = models.read(server.root)
        if not config.get("revision"):
            prior = models.legacy(server.root, core.read_settings(server.root))
            if prior:
                config = {**config, "profiles": [prior], "default_id": "legacy"}
        profile = models.selected(config, "planner", backend="liteagent")
    except Exception:  # noqa: BLE001 - fall back to ambient environment when unconfigured
        LOGGER.debug("Skipping saved planner model lookup", exc_info=True)
        return {}
    if not isinstance(profile, dict):
        return {}
    env: dict[str, str] = {}
    for src, dst in (("api_key", "OPENAI_API_KEY"), ("base_url", "OPENAI_BASE_URL"), ("model", "OPENAI_MODEL")):
        val = profile.get(src)
        if isinstance(val, str) and val.strip():
            env[dst] = val.strip()
    return env


def _parse_cursor(raw_cursor: str | None) -> dict | None:
    if not raw_cursor:
        return None
    parsed = json.loads(raw_cursor)
    if not isinstance(parsed, dict):
        raise ValueError("cursor must be a JSON object")
    return parsed


def _dispatch_interactive(server, method, path, query, body):
    controller: LabInteractiveController = server.interactive_controller
    runner: _AsyncLoopRunner = server.interactive_runner
    if path == "/api/interactive/status" and method == "GET":
        since = int(query.get("since") or 0)
        snapshot = controller.status(since=since)
        snapshot["harnesses"] = capabilities(server)["planners"]
        return {"success": True, **snapshot}, 200
    if path == "/api/interactive/start" and method == "POST":
        recipe_path = _resolve_within_root(server.root, body["recipe_path"]) if body.get("recipe_path") else None
        harness_label = str(body.get("harness") or "liteagent")
        if body.get("command"):
            spec = controller.external_spawn_spec(body["command"], env=body.get("env"))
            if harness_label == "liteagent":
                harness_label = "custom"
        else:
            planner_env = _resolve_planner_model_env(server)
            if isinstance(body.get("env"), dict):
                planner_env.update(body["env"])
            spec = default_liteagent_spawn_spec(extra_env=planner_env)
        session_id = runner.call(
            controller.start(
                spec,
                inject_corsi_mcp=bool(body.get("inject_corsi_mcp", True)),
                harness_label=harness_label,
                recipe_path=recipe_path,
            ),
            timeout=CONTROL_TIMEOUT_SEC,
        )
        payload = {
            "success": True,
            "session_id": session_id,
            "active_run_id": controller.active_run_id,
            "harness": harness_label,
        }
        if controller.host.recipe_snapshot is not None:
            payload["recipe"] = {
                "path": str(controller.host.recipe_snapshot.path),
                "sha256": controller.host.recipe_snapshot.sha256,
            }
        return payload, 200
    if path == "/api/interactive/turn" and method == "POST":
        result = runner.call(controller.send_turn(str(body.get("text") or "")), timeout=TURN_TIMEOUT_SEC)
        return {"success": True, **result}, 200
    if path == "/api/interactive/switch" and method == "POST":
        spec = controller.external_spawn_spec(body["command"], env=body.get("env"))
        harness_label = str(body.get("harness") or "custom")
        session_id = runner.call(
            controller.switch_harness(
                spec,
                inject_corsi_mcp=bool(body.get("inject_corsi_mcp", True)),
                harness_label=harness_label,
            ),
            timeout=CONTROL_TIMEOUT_SEC,
        )
        return {
            "success": True,
            "session_id": session_id,
            "active_run_id": controller.active_run_id,
            "harness": harness_label,
        }, 200
    if path == "/api/interactive/recipe" and method == "GET":
        return {"success": True, **controller.read_recipe()}, 200
    if path == "/api/interactive/recipe" and method == "POST":
        if body.get("recipe_path") and not body.get("expected_sha256"):
            snap = controller.attach_recipe(_resolve_within_root(server.root, body["recipe_path"]))
            return {
                "success": True,
                "status": "attached",
                "attached": True,
                "path": str(snap.path),
                "sha256": snap.sha256,
                "content": snap.content,
            }, 200
        result = controller.save_recipe_from_ui(
            expected_sha256=str(body.get("expected_sha256") or ""),
            content=body.get("content"),
            patch=body.get("patch"),
            validate=bool(body.get("validate", True)),
        )
        status = 200 if result.get("status") == "updated" else 409
        return {"success": result.get("status") == "updated", **result}, status
    if path == "/api/interactive/records" and method == "GET":
        limit = int(query.get("limit") or 200)
        cursor = _parse_cursor(query.get("cursor"))
        run_dir = _resolve_within_root(server.root, query["run_dir"])
        result = controller.get_run_records(
            str(run_dir),
            stream=str(query.get("stream") or "archive"),
            cursor=cursor,
            limit=limit,
        )
        return {"success": True, **result}, 200
    if path == "/api/interactive/close" and method == "POST":
        runner.call(controller.close(), timeout=CONTROL_TIMEOUT_SEC)
        return {"success": True}, 200
    return {"success": False, "error": f"Unknown interactive endpoint: {method} {path}"}, 404


def make_server(root, port=8080):
    """Serve exactly one workspace using the same dispatcher as the plugin."""
    api = load_api()
    root = api.load_core().resolve_platform_root(root)
    ownership = api.load_ownership()
    ownership.acquire(root)

    class Handler(JsonHandler):
        def route(self, method, parsed, body):
            if parsed.path.startswith("/api/"):
                query = dict(parse_qsl(parsed.query))
                if parsed.path == "/api/harnesses" and method == "POST":
                    if self.headers.get_content_type() != "application/json" or query:
                        raise ValueError("Harness 管理仅接受 JSON 请求体")
                for params in (query, body):
                    if params.get("root") and Path(params["root"]).resolve() != root:
                        raise ValueError("该服务绑定了其他工作区，请使用页面默认目录或以 --root 重新启动服务")
                if parsed.path.startswith("/api/interactive/"):
                    if method == "POST":
                        body = {**query, **body}
                    try:
                        result, status = _dispatch_interactive(server, method, parsed.path, query, body)
                    except SessionBusyError as exc:
                        result, status = {"success": False, "error": str(exc)}, 409
                    except TimeoutError as exc:
                        result, status = {"success": False, "error": str(exc) or "Interactive request timed out"}, 504
                    except (KeyError, ValueError, RuntimeError, FileNotFoundError) as exc:
                        result, status = {"success": False, "error": str(exc)}, 400
                    self.reply(result, status)
                    return
                if method == "POST":
                    body = {**query, **body}
                result = dispatch(server, method, parsed.path, query, body)
                self.reply(result, 200 if result.get("success") else 400)
                return
            if method != "GET":
                self.reply(dict(success=False, error="未知接口"), 404)
                return
            relative = unquote(parsed.path).lstrip("/") or "index.html"
            if relative == "host-bridge.js":
                relative = "standalone-bridge.js"
            target = (APP / "static" / relative).resolve()
            if not target.is_relative_to((APP / "static").resolve()) or not target.is_file():
                self.reply(dict(success=False, error="文件不存在"), 404)
                return
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self.bytes(target.read_bytes(), mime)

    server = LocalServer(("127.0.0.1", port), Handler)
    server.api, server.root = api, root
    server.registry = Registry(root, api.load_core(), lambda _probe: _default_planners())
    server.interactive_runner = _AsyncLoopRunner()
    server.interactive_controller = LabInteractiveController(root)
    original_close = server.server_close
    close_lock = threading.Lock()
    closed = False

    def _close_with_interactive() -> None:
        nonlocal closed
        with close_lock:
            if closed:
                return
            closed = True
        try:
            server.interactive_runner.call(server.interactive_controller.close(), timeout=5.0)
        except Exception:  # noqa: BLE001
            LOGGER.debug("Ignoring interactive controller shutdown error", exc_info=True)
        try:
            server.interactive_runner.stop()
        finally:
            original_close()

    server.server_close = _close_with_interactive
    atexit.register(_close_with_interactive)
    return server


def main():
    parser = argparse.ArgumentParser(description="Start standalone RSI Lab in your browser")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    server = make_server(args.root, args.port)
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def _handle_sigterm(_signum, _frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        LOGGER.info("RSI Lab: http://127.0.0.1:%s  root=%s", server.server_port, server.root)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, previous_sigterm)
        server.server_close()
        server.api.load_ownership().release_all()


if __name__ == "__main__":
    main()
