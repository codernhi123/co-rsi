# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone entry: python -m apps.rsi_lab.server --root <existing checkout>."""

import argparse
import importlib.util
import logging
import mimetypes
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qsl, unquote

from . import swarm_environment
from .agent_client import AgentClient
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


def attach_agent(server, client):
    health = client.request("/health")
    if health.get("root") != str(server.root):
        raise RuntimeError("Agent 服务绑定了其他工作区")
    if not health.get("planners"):
        raise RuntimeError("旧版 Agent 服务仍在运行，请先用 corsi-lab-agent --root <目录> --stop 停止空闲服务")
    server.planners = health["planners"]
    server.agent_client = client
    server.agent_launcher = client.launch
    server.agent_enabled = True


def capabilities(server, snapshot=None):
    planners = server.planners
    if planners:
        items = (snapshot or server.registry.view())["items"]
        ready = {item["id"] for item in items if item["connected"] and "planner" in item["ready"]}
        planners = {
            "default": planners["default"] if planners["default"] in ready else "liteagent",
            "runtimes": [item for item in planners["runtimes"] if item["id"] in ready],
        }
    dataset = not planners or any(row["id"] == "codex" for row in planners["runtimes"])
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
        runtime = params.setdefault("planner_runtime", saved or default)
        if not runtime:
            raise ValueError("请选择已接入的规划助手")
        server.registry.require("planner", runtime)


def dispatch(server, method, path, query, body):
    registry = server.registry
    if path == "/api/harnesses":
        if method == "POST" and body.get("action") == "install":
            if body.get("id") != "jiuwenswarm" or body.get("confirm") is not True or not server.agent_client:
                raise ValueError("请在启用规划助手后明确确认安装 JiuwenSwarm")
            if body.get("revision") != registry.revision():
                raise ValueError("环境配置已更新，请重新检测")
            swarm_environment.install()
            snapshot = registry.view(probe=True)
        else:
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


def make_server(root, port=8080, *, launcher=None):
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
                if method == "GET" and parsed.path == "/api/experiment-assistant/stream":
                    assistant = server.api.load_experiment_assistant()
                    core = server.api.load_core()
                    job_id = str(query.get("id") or "").strip()
                    launcher = (
                        server.agent_launcher
                        if getattr(server.agent_launcher, "__self__", None) is not None
                        else None
                    )
                    token = core.models.registry.set(server.registry)
                    try:
                        payload, last_seq = assistant.stream_state(core, root, job_id, launcher=launcher)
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
            target = (APP / "frontend" / relative).resolve()
            if not target.is_relative_to((APP / "frontend").resolve()) or not target.is_file():
                self.reply(dict(success=False, error="文件不存在"), 404)
                return
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            self.bytes(target.read_bytes(), mime)

    server = LocalServer(("127.0.0.1", port), Handler)
    server.api, server.root = api, root

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("Agent 服务未启用，请重新启动并移除 --no-agent")

    server.agent_launcher = launcher or unavailable
    server.agent_enabled = launcher is not None
    server.planners = None
    server.agent_client = None

    def planner_status(probe):
        if probe and server.agent_client:
            server.planners = server.agent_client.request("/recheck", {})["planners"]
        return server.planners

    server.registry = Registry(root, api.load_core(), planner_status)
    return server


def main():
    parser = argparse.ArgumentParser(description="Start standalone RSI Lab in your browser")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--agent-port", type=int, default=8081)
    parser.add_argument("--no-agent", action="store_true", help="Explicitly disable Agent features")
    parser.add_argument("--agent-command", help="Use an explicit Codex-compatible CLI as the default planner")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    agent = None
    # Bind ownership before launching a second service or changing any job state.
    server = make_server(args.root, args.port)
    try:
        if not args.no_agent:
            command = [
                sys.executable,
                "-m",
                "apps.rsi_lab.agent_service",
                "--root",
                str(server.root),
                "--port",
                str(args.agent_port),
            ]
            if args.agent_command:
                command += ["--command", args.agent_command]
            client = AgentClient(server.root, args.agent_port)
            if not client.ready():
                agent = subprocess.Popen(
                    command,
                    cwd=APP.parents[1],
                    start_new_session=os.name != "nt",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                )
                client.wait_ready(agent)
            attach_agent(server, client)
        LOGGER.info("RSI Lab: http://127.0.0.1:%s  root=%s", server.server_port, server.root)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.api.load_ownership().release_all()
        # The Agent service deliberately survives a Web restart. Stop it explicitly
        # through its authenticated shutdown endpoint when no task is running.


if __name__ == "__main__":
    main()
