# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Attach shared assistant and dataset workflows to the durable Agent service."""

import json
import threading
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

_RECEIPT_LOCK = threading.RLock()


def save_receipt(receipt, state):
    """Publish atomically, tolerating short Windows reads from status polling."""
    with _RECEIPT_LOCK:
        temporary = receipt.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
            for attempt in range(10):
                try:
                    temporary.replace(receipt)
                    return
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.02)
        finally:
            temporary.unlink(missing_ok=True)


class AgentClient:
    def __init__(self, root, port=8081):
        self.root, self.port = Path(root).resolve(), port
        self.token_file = self.root / "local_runs/.rsi_lab/agent-service/token"
        self.opener = build_opener(ProxyHandler({}))

    def request(self, path, body=None):
        token = self.token_file.read_text(encoding="ascii")
        request = Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        try:
            with self.opener.open(request, timeout=10) as response:
                result = json.load(response)
        except HTTPError as error:
            with error:
                result = json.load(error)
        if not result.get("success"):
            raise RuntimeError(result.get("error", "Agent 请求失败"))
        return result

    def ready(self):
        try:
            return self.request("/health").get("root") == str(self.root)
        except (OSError, URLError, ValueError):
            return False

    def wait_ready(self, process):
        for _ in range(100):
            if self.ready():
                return
            if process.poll() is not None:
                raise RuntimeError("Agent 服务启动失败，请核对端口及启动日志")
            time.sleep(0.1)
        raise RuntimeError("Agent 服务启动超时")

    @staticmethod
    def _build_state(directory, task, revision):
        stream = task.get("stream") if isinstance(task.get("stream"), dict) else {}
        steps = task.get("steps") if isinstance(task.get("steps"), list) else stream.get("steps", [])
        return {
            "provider": "standalone",
            "project_id": directory.name,
            "session_id": task.get("session_id"),
            "task_id": task["id"],
            "title": "RSI Lab Agent",
            "planner_runtime": task.get("runtime", "codex"),
            "planner_model": task.get("model", ""),
            "revision": revision,
            "events": task.get("events", []),
            "steps": steps,
            "stream": {
                "seq": int(stream.get("seq", 0)),
                "text": str(stream.get("text", "")),
                "reasoning": str(stream.get("reasoning", "")),
                "reply": str(stream.get("reply", "")),
                "steps": steps,
            },
            "progress": "Agent 正在执行" if task["code"] is None else "Agent 任务已结束",
        }

    def _open_stream(self, task_id):
        token = self.token_file.read_text(encoding="ascii")
        url = urlunsplit(("", "", "/task/stream", urlencode({"id": task_id}), ""))
        request = Request(
            f"http://127.0.0.1:{self.port}{url}",
            headers={"Authorization": "Bearer " + token, "Accept": "text/event-stream"},
        )
        return self.opener.open(request, timeout=30)

    def _consume_stream(self, directory, task, revision, on_update):
        receipt = directory / "agent-session.json"
        current = dict(task)
        current.setdefault(
            "stream",
            {"seq": 0, "text": "", "reasoning": "", "reply": "", "steps": current.get("steps", [])},
        )
        last_saved_at = 0.0
        last_steps = list(current.get("steps") or [])

        def publish_state(force=False):
            nonlocal last_saved_at, last_steps
            state = self._build_state(directory, current, revision)
            now = time.monotonic()
            steps_changed = state["steps"] != last_steps
            if force or steps_changed or (now - last_saved_at) >= 0.08:
                save_receipt(receipt, state)
                last_saved_at = now
                last_steps = list(state["steps"])
            if on_update is not None:
                on_update(state)

        with self._open_stream(current["id"]) as response:
            ctype = ""
            if hasattr(response, "headers") and response.headers is not None:
                ctype = str(response.headers.get("Content-Type", ""))
            if "text/event-stream" not in ctype:
                raise ValueError("Non-SSE stream response")
            event_name = "message"
            data_lines = []
            while True:
                raw_line = response.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        raw_data = "\n".join(data_lines)
                        data_lines.clear()
                        payload = json.loads(raw_data)
                        if event_name == "snapshot" and isinstance(payload.get("task"), dict):
                            current = dict(payload["task"])
                            publish_state(force=current.get("code") is not None)
                        elif event_name in ("update", "done"):
                            if isinstance(payload.get("task"), dict):
                                current = dict(payload["task"])
                            else:
                                stream = dict(current.get("stream") or {})
                                stream["seq"] = int(payload.get("seq", stream.get("seq", 0)))
                                if payload.get("session_id"):
                                    current["session_id"] = payload["session_id"]
                                if payload.get("text_delta"):
                                    stream["text"] = (str(stream.get("text", "")) + payload["text_delta"])[-32768:]
                                if payload.get("reasoning_delta"):
                                    stream["reasoning"] = (
                                        str(stream.get("reasoning", "")) + payload["reasoning_delta"]
                                    )[-16384:]
                                if "reply" in payload and payload["reply"]:
                                    stream["reply"] = str(payload["reply"])[:16384]
                                if isinstance(payload.get("steps"), list):
                                    stream["steps"] = payload["steps"]
                                    current["steps"] = payload["steps"]
                                current["stream"] = stream
                                if isinstance(payload.get("events"), list):
                                    current["events"] = payload["events"]
                                if "status" in payload:
                                    current["status"] = payload["status"]
                                if "code" in payload:
                                    current["code"] = payload["code"]
                                if "error" in payload:
                                    current["error"] = payload["error"]
                            publish_state(force=current.get("code") is not None or event_name == "done")
                        event_name = "message"
                        if current.get("code") is not None:
                            return current
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
        return current

    def launch(self, directory, _gateway_port=0, *, action="run", runtime="", model="", revision=1, on_update=None):
        """Wait for an idempotent task; the Agent process survives this caller."""
        directory = Path(directory)
        receipt = directory / "agent-session.json"
        with _RECEIPT_LOCK:
            prior = json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file() else {}
        if action != "cancel" and (directory / "native-session.json").is_file() and not prior:
            raise RuntimeError("该助手会话由 WorkSwarm 创建，请在原入口继续或新建独立任务")
        if action != "cancel" and (directory / "cancel.request").exists():
            return 130
        if action == "cancel":
            if not prior.get("task_id"):
                return 0
            task = self.request("/cancel", {"id": prior["task_id"]})["task"]
        else:
            payload = dict(
                directory=str(directory),
                action=action,
                request=(directory / "request.txt").read_text(encoding="utf-8"),
            )
            if runtime:
                payload.update(runtime=runtime, model=model)
            task = self.request("/tasks", payload)["task"]

        state = self._build_state(directory, task, revision)
        save_receipt(receipt, state)
        if on_update is not None:
            on_update(state)

        done_event = threading.Event()
        cancel_sent = False

        def watch_cancel():
            nonlocal cancel_sent
            while not done_event.wait(0.25):
                if not cancel_sent and (directory / "cancel.request").exists():
                    cancel_sent = True
                    try:
                        self.request("/cancel", {"id": task["id"]})
                    except (OSError, URLError, RuntimeError, ValueError):
                        cancel_sent = False

        watcher = None
        if task["code"] is None and action != "cancel":
            watcher = threading.Thread(target=watch_cancel, daemon=True)
            watcher.start()

        try:
            while task["code"] is None:
                try:
                    task = self._consume_stream(directory, task, revision, on_update)
                except (OSError, URLError, ValueError):
                    if task["code"] is not None:
                        break
                    if (directory / "cancel.request").exists() and task["status"] != "cancelling":
                        task = self.request("/cancel", {"id": task["id"]})["task"]
                    else:
                        time.sleep(0.3)
                        task_url = urlunsplit(("", "", "/task", urlencode({"id": task["id"]}), ""))
                        task = self.request(task_url)["task"]
                state = self._build_state(directory, task, revision)
                save_receipt(receipt, state)
                if on_update is not None:
                    on_update(state)
        finally:
            done_event.set()
            if watcher is not None:
                watcher.join(timeout=0.5)

        if task.get("error"):
            raise RuntimeError(task["error"])
        return 0 if action == "cancel" and task["code"] == 130 else task["code"]
