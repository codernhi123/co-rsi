# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone entry: python -m corsi.lab.server --root <existing checkout>."""

from __future__ import annotations

import argparse
import atexit
import importlib.util
import logging
import mimetypes
import signal
import threading
from pathlib import Path
from urllib.parse import parse_qsl, unquote

from .acp_planner import AcpPlannerDriver
from .harnesses import Registry
from .http import JsonHandler, LocalServer

APP = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)


def load_api():
    path = APP / "tools/rsi_lab_api.py"
    spec = importlib.util.spec_from_file_location("standalone_lab_api", path)
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    return api


def capabilities(server, snapshot=None):
    if server.planners and snapshot is None:
        snapshot = server.registry.view()
    planners = server.planners
    if planners:
        items = snapshot["items"]
        ready = {item["id"] for item in items if item["connected"] and "planner" in item["ready"]}
        fallback = planners["default"] if planners["default"] in ready else "liteagent"
        planners = {
            "default": "jiuwenswarm" if "jiuwenswarm" in ready else fallback,
            "runtimes": [item for item in planners["runtimes"] if item["id"] in ready],
        }
    dataset = server.planner_driver is None and (
        not planners or any(row["id"] == "codex" for row in planners["runtimes"])
    )
    return {
        "assistant": server.agent_enabled,
        "dataset_agent": server.agent_enabled and dataset,
        "planners": planners,
    }


def prepare_request(server, path, params):
    if path in ("/api/settings", "/api/experiment") and params.get("agent_backend") in ("workswarm", "codex"):
        server.registry.require("worker", params["agent_backend"])
    checked = path in ("/api/start", "/api/experiment") and "harness_revision" in params
    if checked and params["harness_revision"] != server.registry.revision():
        raise ValueError("Harness 接入已更新，请刷新后重新核对方案")
    if path == "/api/dataset-import" and params.get("action") not in ("inspect", "apply", "cancel"):
        if not capabilities(server)["dataset_agent"]:
            raise ValueError("生成数据集适配代码需要启用助手并配置 Codex CLI")
    if path != "/api/experiment-assistant" or params.get("action") != "plan":
        return
    if not server.agent_enabled:
        raise ValueError("助手已禁用，请移除 --no-agent 后重新启动")
    if server.planners and not params.get("id"):
        config = server.api.load_core().models.read(server.root)
        saved = config["roles"].get("planner", {}).get("backend")
        default = capabilities(server)["planners"]["default"]
        runtime = str(params.get("planner_runtime") or "").strip() or saved or default
        params["planner_runtime"] = runtime
        if not runtime:
            raise ValueError("请选择已接入的规划助手")
        server.registry.require("planner", runtime)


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
            method, path, query, body, default_root=str(server.root), native_agent=server.agent_launcher
        )
    finally:
        context.reset(token)
    if result.get("success") and path in ("/api/bootstrap", "/api/meta"):
        snapshot = registry.view()
        result = {**result, "harnesses": snapshot, "capabilities": capabilities(server, snapshot)}
        if path == "/api/meta":
            result["runtime"] = "standalone"
    return result


def make_server(root, port=8080, *, launcher=None, agent_enabled=True, agent_command=None):
    """Serve exactly one workspace using the same dispatcher and assistant API as the plugin."""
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
                if method == "GET" and parsed.path == "/api/experiment-assistant/stream":
                    assistant = server.api.load_experiment_assistant()
                    core = server.api.load_core()
                    job_id = str(query.get("id") or "").strip()
                    token = core.models.registry.set(server.registry)
                    try:
                        payload, last_seq = assistant.stream_state(core, root, job_id)
                    finally:
                        core.models.registry.reset(token)
                    self.begin_sse()
                    sent_done = payload.get("status") != "planning"
                    self.send_sse("done" if sent_done else "state", payload)
                    while not sent_done:
                        next_payload, next_seq = assistant.wait_stream(core, root, job_id, last_seq, timeout=15.0)
                        if next_seq == last_seq and next_payload.get("status") == "planning":
                            self.send_sse_comment("ping")
                            payload = next_payload
                            continue
                        last_seq = next_seq
                        payload = next_payload
                        sent_done = payload.get("status") != "planning"
                        self.send_sse("done" if sent_done else "state", payload)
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

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("Agent 服务未启用，请重新启动并移除 --no-agent")

    planner_driver = None
    try:
        if launcher is not None:
            server.agent_launcher = launcher
            server.agent_enabled = bool(agent_enabled)
            server.planners = None
        elif agent_enabled:
            planner_driver = AcpPlannerDriver(root, api.load_core(), agent_command=agent_command)
            server.agent_launcher = planner_driver.launch
            server.agent_enabled = True
            server.planners = planner_driver.planners()
        else:
            server.agent_launcher = unavailable
            server.agent_enabled = False
            server.planners = None
    except Exception:
        if planner_driver is not None:
            planner_driver.close()
        server.server_close()
        ownership.release(root)
        raise
    server.planner_driver = planner_driver

    def planner_status(environment):
        if server.planner_driver is not None:
            server.planners = server.planner_driver.planners(environment=environment)
        return server.planners

    server.registry = Registry(root, api.load_core(), planner_status)

    original_close = server.server_close
    close_lock = threading.Lock()
    closed = False

    def _close_with_planner() -> None:
        nonlocal closed
        with close_lock:
            if closed:
                return
            closed = True
        atexit.unregister(_close_with_planner)
        try:
            if server.planner_driver is not None:
                server.planner_driver.close()
        except Exception:  # noqa: BLE001
            LOGGER.debug("Ignoring ACP planner shutdown error", exc_info=True)
        finally:
            original_close()

    server.server_close = _close_with_planner
    atexit.register(_close_with_planner)
    return server


def main():
    parser = argparse.ArgumentParser(description="Start standalone RSI Lab in your browser")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--no-agent", action="store_true", help="Explicitly disable Agent features")
    parser.add_argument("--agent-command", help="Use an explicit ACP-compatible CLI as the codex planner override")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    server = make_server(
        args.root,
        args.port,
        agent_enabled=not args.no_agent,
        agent_command=args.agent_command,
    )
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
