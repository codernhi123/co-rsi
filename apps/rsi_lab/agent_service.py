# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent local tasks with a fixed planning runtime per assistant session."""

import argparse
import hashlib
import hmac
import importlib.metadata
import importlib.util
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from urllib.parse import parse_qs

from . import harnesses, swarm_environment
from .http import JsonHandler, LocalServer
from .planner import PROTOCOL
from .server import load_api

LOGGER = logging.getLogger(__name__)


def package_version(*names):
    for name in names:
        try:
            return importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue
    return ""


def swarm_runtime():
    custom = os.environ.get("CORSI_SWARM_PYTHON")
    if custom:
        return custom if swarm_environment.compatible(Path(custom)) else ""
    try:
        from .swarm_planner import available

        if available():
            return sys.executable
    except ImportError:
        pass
    managed = swarm_environment.managed_python()
    return str(managed) if swarm_environment.compatible(managed) else ""


def planners(command, swarm_python=None):
    if swarm_python is None:
        swarm_python = swarm_runtime()
    swarm = bool(swarm_python)
    lite = importlib.util.find_spec("openjiuwen") is not None
    codex = bool(command or shutil.which("codex"))
    swarm_version = package_version("workswarm", "jiuwenswarm") if swarm_python == sys.executable else ""
    if swarm_python == str(swarm_environment.managed_python()):
        swarm_version = swarm_environment.VERSION
    rows = (
        ("liteagent", "LiteAgent", lite, "缺少 openJiuwen", package_version("openjiuwen")),
        ("jiuwenswarm", "JiuwenSwarm", swarm, "缺少兼容的 JiuwenSwarm SDK", swarm_version),
        ("codex", "Codex", codex, "未安装 Codex CLI", ""),
    )
    return {
        "default": "codex" if command else "liteagent",
        "runtimes": [
            {"id": key, "label": label, "available": ok, "reason": "" if ok else reason, "version": version}
            for key, label, ok, reason, version in rows
        ],
    }


class Tasks:
    """Own durable sessions and idempotent requests; interrupted calls are not replayed."""

    def __init__(self, root, command=None):
        self.root = Path(root).resolve()
        self.directory = self.root / "local_runs/.rsi_lab/agent-service"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._stream_cv = threading.Condition(self.lock)
        self._streams = {}
        self.processes = {}
        self.command = command or [shutil.which("codex") or "codex"]
        valid_argv = isinstance(self.command, list) and bool(self.command)
        if not valid_argv or not all(isinstance(item, str) and item for item in self.command):
            raise ValueError("Agent command 必须是非空 JSON argv 数组")
        self.custom_command = command
        self.swarm_python = swarm_runtime()
        self.planners = planners(command, self.swarm_python)
        self.db = sqlite3.connect(self.directory / "tasks.sqlite3", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE IF NOT EXISTS sessions (directory TEXT PRIMARY KEY, session_id TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS bindings (directory TEXT PRIMARY KEY, runtime TEXT, model TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS progress (task_id TEXT, message TEXT)")
        self.db.execute("CREATE INDEX IF NOT EXISTS progress_by_task ON progress(task_id)")
        self.db.execute("CREATE TABLE IF NOT EXISTS task_streams (task_id TEXT PRIMARY KEY, payload TEXT)")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, directory TEXT, "
            "action TEXT, request TEXT, status TEXT, code INTEGER, error TEXT)"
        )
        self.db.execute(
            "UPDATE tasks SET status='interrupted', code=1, "
            "error='Agent 服务中断，请核对工作区后重新提交' "
            "WHERE status IN ('running','queued','cancelling')"
        )
        self.db.commit()

    def job(self, raw):
        directory = Path(raw).resolve()
        base = self.root / "local_runs/.rsi_lab"
        valid_name = len(directory.name) == 32 and all(c in "0123456789abcdef" for c in directory.name)
        workspace = directory / "workspace"
        valid_workspace = workspace.is_dir() and workspace.resolve().is_relative_to(directory)
        parents = (base / "experiment-assistant", base / "dataset-imports")
        if directory.parent not in parents or not valid_name or not valid_workspace:
            raise ValueError("无效的受管 Agent 任务目录")
        return directory

    def _stream_state(self, task_id):
        with self.lock:
            live = self._streams.get(task_id)
            if live is not None:
                return {
                    "seq": int(live.get("seq", 0)),
                    "text": str(live.get("text", "")),
                    "reasoning": str(live.get("reasoning", "")),
                    "reply": str(live.get("reply", "")),
                    "steps": [dict(item) for item in live.get("steps", [])],
                }
            row = self.db.execute("SELECT payload FROM task_streams WHERE task_id=?", (task_id,)).fetchone()
            if row and row[0]:
                try:
                    loaded = json.loads(row[0])
                    if isinstance(loaded, dict):
                        return {
                            "seq": int(loaded.get("seq", 0)),
                            "text": str(loaded.get("text", "")),
                            "reasoning": str(loaded.get("reasoning", "")),
                            "reply": str(loaded.get("reply", "")),
                            "steps": [dict(item) for item in loaded.get("steps", []) if isinstance(item, dict)],
                        }
                except ValueError:
                    pass
            return {"seq": 0, "text": "", "reasoning": "", "reply": "", "steps": []}

    def _record_stream_event(self, task_id, event):
        kind = event.get("type")
        if kind not in ("step", "reasoning", "text", "reply"):
            return
        with self.lock:
            stream = self._streams.get(task_id)
            if stream is None:
                stream = {"seq": 0, "text": "", "reasoning": "", "reply": "", "steps": []}
                self._streams[task_id] = stream
            if kind == "step":
                step_id = str(event.get("id") or "")
                entry = {
                    "id": step_id,
                    "kind": str(event.get("kind") or "tool")[:32],
                    "label": str(event.get("label") or "")[:160],
                    "status": str(event.get("status") or "running")[:24],
                }
                if event.get("detail"):
                    entry["detail"] = str(event.get("detail"))[:160]
                steps = stream["steps"]
                idx = next((i for i, item in enumerate(steps) if step_id and item.get("id") == step_id), -1)
                if idx >= 0:
                    steps[idx] = entry
                elif len(steps) < 40:
                    steps.append(entry)
                else:
                    steps[-1] = entry
            elif kind == "text":
                delta = str(event.get("delta") or "")
                if delta:
                    stream["text"] = (stream["text"] + delta)[-32768:]
            elif kind == "reasoning":
                delta = str(event.get("delta") or "")
                if delta:
                    stream["reasoning"] = (stream["reasoning"] + delta)[-16384:]
            elif kind == "reply":
                stream["reply"] = str(event.get("text") or "")[:16384]
            stream["seq"] += 1
            self._stream_cv.notify_all()

    def _persist_stream(self, task_id):
        with self.lock:
            live = self._streams.get(task_id)
            if live is not None:
                self.db.execute(
                    "INSERT OR REPLACE INTO task_streams VALUES (?,?)",
                    (task_id, json.dumps(live, ensure_ascii=False)),
                )
                self.db.commit()
            self._stream_cv.notify_all()

    def wait_stream(self, task_id, last_seq, timeout=15.0):
        with self.lock:
            task = self.get(task_id)
            seq = int((task.get("stream") or {}).get("seq", 0))
            if seq != last_seq or task.get("code") is not None:
                return task
            self._stream_cv.wait(timeout=timeout)
            return self.get(task_id)

    def get(self, task_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise ValueError("Agent 任务不存在")
            result = dict(row)
            session = self.db.execute(
                "SELECT session_id FROM sessions WHERE directory=?",
                (row["directory"],),
            ).fetchone()
            result["session_id"] = session[0] if session else None
            binding = self.db.execute(
                "SELECT runtime, model FROM bindings WHERE directory=?", (row["directory"],)
            ).fetchone()
            result["runtime"], result["model"] = tuple(binding) if binding else ("codex", "")
            events = self.db.execute(
                "SELECT message FROM progress WHERE task_id=? ORDER BY rowid DESC LIMIT 16", (task_id,)
            ).fetchall()
            result["events"] = [item[0] for item in reversed(events)]
            stream = self._stream_state(task_id)
            result["steps"] = stream.get("steps", [])
            result["stream"] = stream
            return result

    def binding(self, directory, runtime, model):
        bound = self.db.execute("SELECT runtime, model FROM bindings WHERE directory=?", (str(directory),)).fetchone()
        legacy = self.db.execute("SELECT 1 FROM tasks WHERE directory=? LIMIT 1", (str(directory),)).fetchone()
        if bound or legacy:
            saved = tuple(bound) if bound else ("codex", "")
            if (runtime or saved[0], model or saved[1]) != saved:
                raise ValueError("更换规划后端或模型需要新建对话")
            return saved
        if directory.parent.name == "dataset-imports":
            return "codex", ""
        runtime = runtime or self.planners["default"]
        if not any(item["id"] == runtime and item["available"] for item in self.planners["runtimes"]):
            raise ValueError("所选规划后端不可用，请检查依赖")
        if not isinstance(model, str) or (model and not re.fullmatch(r"[\w.:/@+-]{1,160}", model)):
            raise ValueError("规划模型名称无效")
        if runtime == "codex" and model:
            raise ValueError("Codex 由 CLI 配置模型")
        return runtime, model

    def submit(self, raw, action, request, *, runtime="", model=""):
        directory = self.job(raw)
        if action not in ("run", "revise", "repair") or not isinstance(request, str) or len(request) > 1_000_000:
            raise ValueError("无效的 Agent 请求")
        # Retrying after a lost HTTP response attaches to the same request.
        task_id = hashlib.sha256(json.dumps([str(directory), action, request], ensure_ascii=False).encode()).hexdigest()
        with self.lock:
            backend, model_name = self.binding(directory, runtime, model)
            if self.db.execute("SELECT id FROM tasks WHERE id=?", (task_id,)).fetchone():
                return self.get(task_id)
            explicit_cli = backend == "codex" and self.custom_command
            if not explicit_cli and backend not in harnesses.read(self.root)["profiles"]:
                raise ValueError("规划后端尚未接入，请在环境配置中接入 Harness")
            active = self.db.execute(
                "SELECT id FROM tasks WHERE directory=? AND status IN ('queued','running','cancelling')",
                (str(directory),),
            ).fetchone()
            if active:
                raise ValueError("该会话已有执行中的请求")
            interrupted = self.db.execute(
                "SELECT id FROM tasks WHERE directory=? AND status='interrupted'",
                (str(directory),),
            ).fetchone()
            if interrupted:
                raise ValueError("原 Agent 执行状态未知，请核对并停止原进程后新建任务")
            self.db.execute("INSERT OR IGNORE INTO bindings VALUES (?,?,?)", (str(directory), backend, model_name))
            if backend != "codex":
                self.db.execute("INSERT OR IGNORE INTO sessions VALUES (?,?)", (str(directory), directory.name))
            self.db.execute(
                "INSERT INTO tasks VALUES (?,?,?,?, 'queued',NULL,NULL)",
                (task_id, str(directory), action, request),
            )
            self.db.commit()
            threading.Thread(target=self.run, args=(task_id,), daemon=True).start()
            return self.get(task_id)

    def update(self, task_id, status, code=None, error=None):
        with self.lock:
            self.db.execute("UPDATE tasks SET status=?,code=?,error=? WHERE id=?", (status, code, error, task_id))
            self.db.commit()
            self._stream_cv.notify_all()

    def invocation(self, task, directory):
        if task["runtime"] == "codex":
            argv = [*self.command, "exec"]
            if task["session_id"]:
                argv += ["--sandbox", "workspace-write", "resume", "--json"]
            else:
                argv += ["--json", "--sandbox", "workspace-write"]
            argv.append("--skip-git-repo-check")
            if task["session_id"]:
                argv.append(task["session_id"])
            return [*argv, "-"], directory / "workspace", task["request"]
        payload = {key: task[key] for key in ("directory", "request", "runtime", "model")}
        python = self.swarm_python if task["runtime"] == "jiuwenswarm" else sys.executable
        if not python:
            raise ValueError("规划后端不可用，请重新检测")
        flags = ["-E", "-s"] if python != sys.executable else []
        # Never import Python modules from the task's writable workspace.
        return (
            [python, *flags, "-X", "utf8", "-m", "apps.rsi_lab.planner"],
            Path(__file__).resolve().parents[2],
            json.dumps(payload),
        )

    def native_output(self, process, task_id):
        expired = threading.Event()

        def stop():
            if process.poll() is None:
                expired.set()
                process.kill()

        timeout = threading.Timer(240, stop)
        timeout.start()
        try:
            error = self.read_events(process, task_id)
            process.wait()
            return "规划进程超时，请检查模型服务后重试。" if expired.is_set() else error
        finally:
            timeout.cancel()

    def read_events(self, process, task_id):
        error = None
        for line in process.stdout:
            if not line.startswith(PROTOCOL):
                continue
            try:
                event = json.loads(line.removeprefix(PROTOCOL))
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("error"):
                error = event["error"]
            if event.get("progress"):
                with self.lock:
                    self.db.execute("INSERT INTO progress VALUES (?,?)", (task_id, str(event["progress"])[:160]))
                    self.db.commit()
                    stream = self._streams.setdefault(
                        task_id, {"seq": 0, "text": "", "reasoning": "", "reply": "", "steps": []}
                    )
                    stream["seq"] += 1
                    self._stream_cv.notify_all()
            if event.get("type") in ("step", "reasoning", "text", "reply"):
                self._record_stream_event(task_id, event)
        return error

    def _record_progress_line(self, task_id, text):
        label = str(text or "").strip()[:160]
        if not label:
            return
        with self.lock:
            self.db.execute("INSERT INTO progress VALUES (?,?)", (task_id, label))
            self.db.commit()
            stream = self._streams.setdefault(
                task_id, {"seq": 0, "text": "", "reasoning": "", "reply": "", "steps": []}
            )
            stream["seq"] += 1
            self._stream_cv.notify_all()

    def codex_output(self, process, directory, task_id):
        streamed_items = set()
        with (directory / f"standalone-{task_id[:12]}.jsonl").open("w", encoding="utf-8") as log:
            for line in process.stdout:
                log.write(line)
                log.flush()
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                ev_type = str(event.get("type") or "")
                if ev_type == "thread.started" and event.get("thread_id"):
                    with self.lock:
                        self.db.execute(
                            "INSERT OR REPLACE INTO sessions VALUES (?,?)", (str(directory), event["thread_id"])
                        )
                        self.db.commit()
                        self._stream_cv.notify_all()
                elif ev_type == "turn.started":
                    self._record_stream_event(
                        task_id,
                        {
                            "type": "step",
                            "id": "codex-turn",
                            "kind": "model",
                            "label": "Codex · 正在分析与规划",
                            "status": "running",
                        },
                    )
                    self._record_progress_line(task_id, "Codex · 正在分析与规划")
                elif ev_type == "turn.completed":
                    self._record_stream_event(
                        task_id,
                        {
                            "type": "step",
                            "id": "codex-turn",
                            "kind": "model",
                            "label": "Codex · 正在分析与规划",
                            "status": "done",
                        },
                    )
                elif ev_type in ("item.started", "item.completed"):
                    item = event.get("item") if isinstance(event.get("item"), dict) else {}
                    item_id = str(item.get("id") or "")
                    item_type = str(item.get("type") or "")
                    status = "running" if ev_type == "item.started" else "done"
                    if item_type == "command_execution":
                        label = "Codex · 检查工作区与技能"
                        self._record_stream_event(
                            task_id,
                            {
                                "type": "step",
                                "id": item_id or "codex-cmd",
                                "kind": "tool",
                                "label": label,
                                "status": status,
                            },
                        )
                        if ev_type == "item.started":
                            self._record_progress_line(task_id, label)
                    elif item_type == "file_change":
                        label = "Codex · 写入方案文件"
                        self._record_stream_event(
                            task_id,
                            {
                                "type": "step",
                                "id": item_id or "codex-file",
                                "kind": "tool",
                                "label": label,
                                "status": status,
                            },
                        )
                        if ev_type == "item.started":
                            self._record_progress_line(task_id, label)
                    elif item_type == "mcp_tool_call":
                        tool_name = str(item.get("tool") or item.get("name") or "工具")
                        label = f"Codex · 调用 {tool_name}"
                        self._record_stream_event(
                            task_id,
                            {
                                "type": "step",
                                "id": item_id or f"codex-mcp-{tool_name}",
                                "kind": "tool",
                                "label": label,
                                "status": status,
                            },
                        )
                        if ev_type == "item.started":
                            self._record_progress_line(task_id, label)
                    elif item_type == "reasoning" and ev_type == "item.completed":
                        text = str(item.get("text") or "")
                        if text and item_id not in streamed_items:
                            self._record_stream_event(task_id, {"type": "reasoning", "delta": text})
                    elif item_type == "agent_message" and ev_type == "item.completed":
                        text = str(item.get("text") or "")
                        if text and item_id not in streamed_items:
                            self._record_stream_event(task_id, {"type": "text", "delta": text})
                elif ev_type in ("item/agentMessage/delta", "item.agent_message.delta"):
                    item_id = str(event.get("itemId") or event.get("item_id") or "")
                    if item_id:
                        streamed_items.add(item_id)
                    delta = str(event.get("delta") or "")
                    if delta:
                        self._record_stream_event(task_id, {"type": "text", "delta": delta})
                elif ev_type in ("item/reasoning/textDelta", "item/reasoning/summaryTextDelta"):
                    item_id = str(event.get("itemId") or event.get("item_id") or "")
                    if item_id:
                        streamed_items.add(item_id)
                    delta = str(event.get("delta") or "")
                    if delta:
                        self._record_stream_event(task_id, {"type": "reasoning", "delta": delta})

    def run(self, task_id):
        task = self.get(task_id)
        directory = Path(task["directory"])
        code, error = 1, None
        try:
            argv, cwd, prompt = self.invocation(task, directory)
            with self.lock:
                if self.get(task_id)["status"] == "cancelled":
                    return
                process = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT if task["runtime"] == "codex" else subprocess.DEVNULL,
                    text=True,
                    bufsize=1,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    start_new_session=os.name != "nt",
                )
                self.processes[task_id] = process
                self.update(task_id, "running")
            process.stdin.write(prompt)
            process.stdin.close()
            if task["runtime"] == "codex":
                self.codex_output(process, directory, task_id)
            else:
                error = self.native_output(process, task_id)
            code = process.wait()
        except Exception as exc:
            error = str(exc)
        finally:
            with self.lock:
                process = self.processes.pop(task_id, None)
                if process and process.poll() is None:
                    process.kill()
                    process.wait()
                cancelled = self.get(task_id)["status"] in ("cancelled", "cancelling")
                status = "cancelled" if cancelled else "completed" if code == 0 else "failed"
                self.update(task_id, status, 130 if cancelled else code, error)
                self._persist_stream(task_id)

    def cancel(self, task_id):
        with self.lock:
            task = self.get(task_id)
            if task["status"] not in ("queued", "running", "cancelling"):
                return task
            process = self.processes.get(task_id)
            self.update(task_id, "cancelling" if process else "cancelled", None if process else 130)
            if process:
                # Terminate descendants as well: tool commands must not outlive cancellation.
                if os.name == "nt":
                    system_root = Path(os.environ.get("SystemRoot", "C:/Windows"))
                    taskkill = system_root / "System32" / "taskkill.exe"
                    subprocess.run(
                        [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        check=False,
                    )
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            return self.get(task_id)


def make_server(root, port=8081, command=None):
    root = load_api().load_core().resolve_platform_root(root)
    # The listening port is bound before Tasks reconciles running records.
    server = LocalServer(("127.0.0.1", port), JsonHandler)
    try:
        api = load_api()
        ownership = api.load_ownership()
        ownership.acquire(root, "agent-service.lock")
        tasks = Tasks(root, command)
        token_file = tasks.directory / "token"
        if not token_file.exists():
            token_file.write_text(secrets.token_urlsafe(32), encoding="ascii")
            if os.name != "nt":
                token_file.chmod(0o600)
        token = token_file.read_text(encoding="ascii")

        class Handler(JsonHandler):
            def route(self, method, parsed, body):
                if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token):
                    self.reply(dict(success=False, error="Agent 服务认证失败"), 403)
                    return
                if parsed.path == "/recheck" and method == "POST":
                    importlib.invalidate_caches()
                    tasks.swarm_python = swarm_runtime()
                    tasks.planners = planners(tasks.custom_command, tasks.swarm_python)
                    self.reply(dict(success=True, root=str(root), planners=tasks.planners))
                elif parsed.path == "/health" and method == "GET":
                    self.reply(dict(success=True, root=str(root), planners=tasks.planners))
                elif parsed.path == "/tasks" and method == "POST":
                    task = tasks.submit(
                        body["directory"],
                        body["action"],
                        body["request"],
                        runtime=body.get("runtime", ""),
                        model=body.get("model", ""),
                    )
                    self.reply(dict(success=True, task=task))
                elif parsed.path == "/task" and method == "GET":
                    self.reply(dict(success=True, task=tasks.get(parse_qs(parsed.query).get("id", [""])[0])))
                elif parsed.path == "/task/stream" and method == "GET":
                    task_id = parse_qs(parsed.query).get("id", [""])[0]
                    task = tasks.get(task_id)
                    self.begin_sse()
                    stream = task.get("stream") or {}
                    last_seq = int(stream.get("seq", 0))
                    prev_text_len = len(stream.get("text", ""))
                    prev_reasoning_len = len(stream.get("reasoning", ""))
                    sent_done = False
                    self.send_sse("snapshot", {"task": task})
                    while task.get("code") is None:
                        updated = tasks.wait_stream(task_id, last_seq, timeout=15.0)
                        next_stream = updated.get("stream") or {}
                        next_seq = int(next_stream.get("seq", 0))
                        if next_seq == last_seq and updated.get("code") is None:
                            self.send_sse_comment("ping")
                            task = updated
                            continue
                        text = next_stream.get("text", "")
                        reasoning = next_stream.get("reasoning", "")
                        text_delta = text[prev_text_len:] if len(text) >= prev_text_len else text
                        reasoning_delta = (
                            reasoning[prev_reasoning_len:] if len(reasoning) >= prev_reasoning_len else reasoning
                        )
                        prev_text_len = len(text)
                        prev_reasoning_len = len(reasoning)
                        last_seq = next_seq
                        task = updated
                        is_done = task.get("code") is not None
                        payload = {
                            "seq": next_seq,
                            "session_id": task.get("session_id"),
                            "text_delta": text_delta,
                            "reasoning_delta": reasoning_delta,
                            "reply": next_stream.get("reply", ""),
                            "steps": next_stream.get("steps", []),
                            "events": task.get("events", []),
                            "status": task.get("status"),
                            "code": task.get("code"),
                            "error": task.get("error"),
                        }
                        self.send_sse("done" if is_done else "update", payload)
                        if is_done:
                            sent_done = True
                    if not sent_done:
                        self.send_sse("done", {"task": task})
                elif parsed.path == "/cancel" and method == "POST":
                    self.reply(dict(success=True, task=tasks.cancel(body["id"])))
                elif parsed.path == "/shutdown" and method == "POST":
                    with tasks.lock:
                        active = tasks.db.execute(
                            "SELECT id FROM tasks WHERE status IN ('queued','running','cancelling')"
                        ).fetchone()
                        if active:
                            raise ValueError("Agent 仍有任务执行中，请等待完成或先取消")
                        self.reply(dict(success=True))
                        threading.Thread(target=server.shutdown, daemon=True).start()
                else:
                    self.reply(dict(success=False, error="未知 Agent 接口"), 404)

        server.RequestHandlerClass = Handler
        server.tasks = tasks
        return server
    except Exception:
        server.server_close()
        raise


def main():
    parser = argparse.ArgumentParser(description="Persistent RSI Lab Agent service")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--command", help="Override the Codex command and make it the default planner")
    parser.add_argument("--stop", action="store_true", help="Stop an idle Agent service")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.stop:
        from .agent_client import AgentClient

        AgentClient(args.root, args.port).request("/shutdown", {})
        return
    server = make_server(args.root, args.port, json.loads(args.command) if args.command else None)
    LOGGER.info("RSI Lab Agent: 127.0.0.1:%s", server.server_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
