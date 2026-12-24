# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for WorkSwarm-native /api/interactive/* plugin controller."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
PLUGIN_DIR = REPO_ROOT / "plugins" / "rsi-lab"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_plugin_native_interactive_has_zero_corsi_imports() -> None:
    """Gateway process does not have corsi installed; plugin modules must never import it."""
    for rel in ("extension.py", "tools/rsi_lab_native_interactive.py", "tools/rsi_lab_native.py"):
        tree = ast.parse((PLUGIN_DIR / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("corsi"), f"{rel} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("corsi"), f"{rel} imports from {node.module}"


def test_native_interactive_status_switch_recipe_cas_and_records(tmp_path: Path) -> None:
    native_mod = _load_module("test_native_mod", PLUGIN_DIR / "tools" / "rsi_lab_native.py")
    inter_mod = _load_module("test_inter_mod", PLUGIN_DIR / "tools" / "rsi_lab_native_interactive.py")
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text("name: demo\nloop:\n  max_attempts: 1\n", encoding="utf-8")

    ctrl = inter_mod.NativeInteractiveController(tmp_path, native_module=native_mod)
    loop = asyncio.new_event_loop()
    try:
        st = ctrl.handle(
            "GET", "/api/interactive/status", {}, {},
            client=None, loop=loop, user_id="u1", gateway_port=19000,
        )
        assert st["success"] is True
        assert st["host_managed"] is True
        assert st["harness"] == "jiuwenswarm"
        assert st["active"] is False

        sw = ctrl.handle(
            "POST", "/api/interactive/switch", {}, {"command": ["codex-acp"]},
            client=None, loop=loop, user_id="u1", gateway_port=19000,
        )
        assert sw["success"] is False
        assert sw["http_status"] == 400

        attached = ctrl.handle(
            "POST", "/api/interactive/recipe", {}, {"recipe_path": "recipe.yaml"},
            client=None, loop=loop, user_id="u1", gateway_port=19000,
        )
        assert attached["success"] is True
        assert attached["status"] == "attached"

        conflict = ctrl.handle(
            "POST", "/api/interactive/recipe", {},
            {"expected_sha256": "0" * 64, "content": "name: changed\n"},
            client=None, loop=loop, user_id="u1", gateway_port=19000,
        )
        assert conflict["success"] is False
        assert conflict["http_status"] == 409
        assert conflict["status"] == "hash_conflict"

        secret = ctrl.handle(
            "POST", "/api/interactive/recipe", {},
            {"expected_sha256": attached["sha256"], "content": "api_key: literal-secret\n"},
            client=None, loop=loop, user_id="u1", gateway_port=19000,
        )
        assert secret["success"] is False
        assert secret["http_status"] == 400

        updated = ctrl.handle(
            "POST", "/api/interactive/recipe", {},
            {"expected_sha256": attached["sha256"], "content": "name: demo-v2\nloop:\n  max_attempts: 2\n"},
            client=None, loop=loop, user_id="u1", gateway_port=19000,
        )
        assert updated["success"] is True
        assert updated["status"] == "updated"
        assert "demo-v2" in recipe.read_text(encoding="utf-8")

        run_dir = tmp_path / "run"
        run_dir.mkdir()
        (run_dir / "archive.jsonl").write_text(json.dumps({"id": "a1"}) + "\n", encoding="utf-8")
        paged = ctrl.handle(
            "GET", "/api/interactive/records", {"run_dir": "run", "stream": "archive", "limit": "10"}, {},
            client=None, loop=loop, user_id="u1", gateway_port=19000,
        )
        assert paged["success"] is True
    finally:
        loop.close()


def test_native_interactive_start_busy_does_not_mutate_recipe(tmp_path: Path) -> None:
    native_mod = _load_module("test_native_mod_busy", PLUGIN_DIR / "tools" / "rsi_lab_native.py")
    inter_mod = _load_module("test_inter_mod_busy", PLUGIN_DIR / "tools" / "rsi_lab_native_interactive.py")
    r1 = tmp_path / "r1.yaml"
    r2 = tmp_path / "r2.yaml"
    r1.write_text("name: first\n", encoding="utf-8")
    r2.write_text("name: second\n", encoding="utf-8")

    ctrl = inter_mod.NativeInteractiveController(tmp_path, native_module=native_mod)
    loop = asyncio.new_event_loop()
    try:
        ctrl._attach_recipe_locked("r1.yaml")
        ctrl._busy = True
        res = ctrl.handle(
            "POST", "/api/interactive/start", {}, {"recipe_path": "r2.yaml"},
            client=object(), loop=loop, user_id="u1", gateway_port=19000,
        )
        assert res["success"] is False
        assert res["http_status"] == 409
        assert ctrl._recipe_path == r1.resolve()
    finally:
        ctrl._busy = False
        loop.close()


@pytest.mark.skipif(shutil.which("node") is None, reason="node binary required for rsi_lab_native.cjs test")
def test_native_interactive_turn_over_loopback_websocket(tmp_path: Path) -> None:
    """Exercise rsi_lab_native.cjs interactive action end-to-end against a loopback WS Gateway."""
    script_path = PLUGIN_DIR / "tools" / "rsi_lab_native.cjs"
    native_mod = _load_module("test_native_mod_ws", PLUGIN_DIR / "tools" / "rsi_lab_native.py")
    inter_mod = _load_module("test_inter_mod_ws", PLUGIN_DIR / "tools" / "rsi_lab_native_interactive.py")

    mock_server_js = r"""
const http = require("node:http");
const crypto = require("node:crypto");

const server = http.createServer();
function encodeText(str) {
  const payload = Buffer.from(str, "utf8");
  if (payload.length < 126) {
    return Buffer.concat([Buffer.from([0x81, payload.length]), payload]);
  }
  const header = Buffer.alloc(4);
  header[0] = 0x81; header[1] = 126; header.writeUInt16BE(payload.length, 2);
  return Buffer.concat([header, payload]);
}
function decodeFrames(buf) {
  const frames = [];
  let off = 0;
  while (off + 2 <= buf.length) {
    const op = buf[off] & 0x0f;
    const b1 = buf[off + 1];
    const masked = (b1 & 0x80) !== 0;
    let len = b1 & 0x7f;
    let pos = off + 2;
    if (len === 126) { if (pos + 2 > buf.length) break; len = buf.readUInt16BE(pos); pos += 2; }
    const mask = masked ? buf.subarray(pos, pos + 4) : null;
    if (masked) pos += 4;
    if (pos + len > buf.length) break;
    const data = Buffer.from(buf.subarray(pos, pos + len));
    if (masked) for (let i = 0; i < data.length; i++) data[i] ^= mask[i % 4];
    frames.push({ op, text: op === 1 ? data.toString("utf8") : "" });
    off = pos + len;
  }
  return { frames, rest: buf.subarray(off) };
}
server.on("upgrade", (req, socket) => {
  const key = req.headers["sec-websocket-key"];
  const accept = crypto.createHash("sha1").update(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
  socket.write(
    "HTTP/1.1 101 Switching Protocols\r\n" +
    "Upgrade: websocket\r\nConnection: Upgrade\r\n" +
    "Sec-WebSocket-Accept: " + accept + "\r\n\r\n"
  );
  let buf = Buffer.alloc(0);
  socket.on("data", (chunk) => {
    buf = Buffer.concat([buf, chunk]);
    const decoded = decodeFrames(buf);
    buf = decoded.rest;
    for (const item of decoded.frames) {
      if (item.op === 8) {
        socket.write(Buffer.from([0x88, 0x00]));
        socket.end();
        return;
      }
      if (item.op !== 1) continue;
      const frame = JSON.parse(item.text);
      if (frame.type === "req" && frame.method === "chat.send") {
        const sid = frame.params.session_id;
        socket.write(encodeText(JSON.stringify({ type: "res", id: frame.id, ok: true, payload: {} })));
        socket.write(encodeText(JSON.stringify({
          type: "event", event: "chat.tool_call", session_id: sid,
          payload: { session_id: sid, tool: "recipe_plan" }
        })));
        socket.write(encodeText(JSON.stringify({
          type: "event", event: "chat.final", session_id: sid,
          payload: { session_id: sid, content: "原生回复:" + frame.params.content }
        })));
        socket.write(encodeText(JSON.stringify({
          type: "event", event: "chat.processing_status", session_id: sid,
          payload: { session_id: sid, is_complete: true, is_processing: false }
        })));
      }
    }
  });
});
server.listen(0, "127.0.0.1", () => {
  process.stdout.write(String(server.address().port) + "\n");
});
"""
    ws_proc = subprocess.Popen(
        [shutil.which("node") or "node", "-e", mock_server_js],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert ws_proc.stdout is not None
        port = int(ws_proc.stdout.readline().strip())

        class _FakeSessions:
            def __init__(self, core, client, loop, user_id):
                self._core = core

            async def ensure_session(self, directory):
                state = {"project_id": "proj-1", "session_id": "sess-1", "tool_calls": 0}
                self._core.write_managed_json(Path(directory) / "native-session.json", state)
                return state

        ctrl = inter_mod.NativeInteractiveController(
            tmp_path,
            native_module=native_mod,
            node_script=script_path,
            sessions_factory=_FakeSessions,
        )
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        try:
            started = ctrl.handle(
                "POST", "/api/interactive/start", {}, {},
                client=object(), loop=loop, user_id="u1", gateway_port=port,
            )
            assert started["success"] is True
            assert started["session_id"] == "sess-1"
            assert started["host_managed"] is True

            turn = ctrl.handle(
                "POST", "/api/interactive/turn", {}, {"text": "你好"},
                client=object(), loop=loop, user_id="u1", gateway_port=port,
            )
            assert turn["success"] is True
            assert turn["output_text"] == "原生回复:你好"
            assert turn["stop_reason"] == "end_turn"
            assert any(ev["kind"] == "tool_call" for ev in turn["events"])
        finally:
            ctrl.close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=3.0)
            loop.close()
    finally:
        ws_proc.terminate()
        ws_proc.wait(timeout=3.0)
        assert sys.version_info >= (3, 11)
        time.sleep(0.01)


def test_host_bridge_honors_http_status() -> None:
    """Verify host-bridge.js exposes all 7 interactive routes and honors body.http_status."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    bridge_path = PLUGIN_DIR / "frontend" / "dist" / "host-bridge.js"
    code = r"""
const fs = require("node:fs");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const src = fs.readFileSync(process.argv[1], "utf8");
let sent = null;
class FakeWS {
  constructor() {
    this.readyState = 1;
    this.listeners = new Map();
    setImmediate(() => this.listeners.get("open")?.());
  }
  addEventListener(name, fn) { this.listeners.set(name, fn); }
  send(raw) {
    const req = JSON.parse(raw);
    sent = req;
    const payload = req.params.path === "/api/interactive/recipe"
      ? { success: false, http_status: 409, status: "hash_conflict" }
      : { success: true, active: false };
    setImmediate(() => this.listeners.get("message")?.({ data: JSON.stringify({ type: "res", id: req.id, ok: true, payload }) }));
  }
  close() {}
}
const win = { location: { href: "http://127.0.0.1:19000/" }, WebSocket: FakeWS };
const doc = { getElementById: () => null, querySelector: () => null };
const ctx = vm.createContext({ window: win, document: doc, WebSocket: FakeWS, URL, setTimeout, clearTimeout, setImmediate, console });
vm.runInContext(src, ctx);
(async () => {
  const r1 = await win.fetch("/api/interactive/status");
  assert.equal(r1.status, 200);
  const r2 = await win.fetch("/api/interactive/recipe", { method: "POST", body: JSON.stringify({ expected_sha256: "x", content: "y" }) });
  assert.equal(r2.status, 409);
  assert.equal(r2.ok, false);
  for (const p of ["/api/interactive/start", "/api/interactive/turn", "/api/interactive/switch", "/api/interactive/records", "/api/interactive/close"]) {
    const r = await win.fetch(p, { method: "POST", body: "{}" });
    assert.equal(r.status, 200);
  }
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run([node, "-e", code, str(bridge_path)], capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_native_envelope_prefers_request_wire_and_falls_back_to_gateway_normalize(monkeypatch) -> None:
    import types

    native_mod = _load_module("test_native_mod_env", PLUGIN_DIR / "tools" / "rsi_lab_native.py")
    seen: list[str] = []

    class _FakeReqMethod:
        def __init__(self, value: str) -> None:
            self.value = value

    def _make_stub(tag: str) -> types.ModuleType:
        mod = types.ModuleType(tag)

        def _e2a_from_agent_fields(**kwargs: Any) -> dict[str, Any]:
            seen.append(tag)
            return kwargs

        mod.e2a_from_agent_fields = _e2a_from_agent_fields  # type: ignore[attr-defined]
        return mod

    msg_mod = types.ModuleType("jiuwenswarm.common.schema.message")
    msg_mod.ReqMethod = _FakeReqMethod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jiuwenswarm.common.schema.message", msg_mod)
    monkeypatch.setitem(sys.modules, "jiuwenswarm.common.e2a.request_wire", _make_stub("request_wire"))
    monkeypatch.setitem(sys.modules, "jiuwenswarm.common.e2a.gateway_normalize", _make_stub("gateway_normalize"))

    env1 = native_mod.NativeSessions._envelope("project.create", {"name": "a"}, "u1")
    assert env1["req_method"].value == "project.create"
    assert seen == ["request_wire"]

    # Simulate 0.2.9 where request_wire does not exist.
    monkeypatch.setitem(sys.modules, "jiuwenswarm.common.e2a.request_wire", None)  # type: ignore[arg-type]
    env2 = native_mod.NativeSessions._envelope("session.create", {"title": "b"}, "u1")
    assert env2["req_method"].value == "session.create"
    assert seen == ["request_wire", "gateway_normalize"]
