// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "../../../..");
const bridgePath = path.join(repoRoot, "plugins/rsi-lab/frontend/dist/host-bridge.js");
const bridgeCode = fs.readFileSync(bridgePath, "utf8");

function loadBridge({ href = "http://127.0.0.1:5173/index.html", metaPort = null } = {}) {
  const hostStateNode = { textContent: "", className: "" };
  const sockets = [];
  const timers = new Map();
  let nextTimerId = 1;

  class FakeWebSocket {
    constructor(url) {
      this.url = url;
      this.readyState = 0;
      this.sent = [];
      this.listeners = new Map();
      sockets.push(this);
    }

    addEventListener(type, fn) {
      const list = this.listeners.get(type) || [];
      list.push(fn);
      this.listeners.set(type, list);
    }

    emit(type, event = {}) {
      for (const fn of this.listeners.get(type) || []) {
        fn(event);
      }
    }

    open() {
      this.readyState = 1;
      this.emit("open");
    }

    send(raw) {
      this.sent.push(JSON.parse(raw));
    }

    close() {
      this.readyState = 3;
      this.emit("close");
    }
  }

  const fakeWindow = {
    location: { href },
    fetch: null,
    rsiLabHost: null,
  };
  const fakeDocument = {
    getElementById(id) {
      return id === "hostState" ? hostStateNode : null;
    },
    querySelector(selector) {
      if (selector === 'meta[name="rsi-lab-gateway-port"]' && metaPort !== null) {
        return { content: metaPort };
      }
      return null;
    },
  };

  const sandbox = {
    window: fakeWindow,
    document: fakeDocument,
    WebSocket: FakeWebSocket,
    URL,
    Promise,
    Map,
    Set,
    Error,
    Date,
    Number,
    String,
    JSON,
    Boolean,
    setTimeout(fn, ms) {
      const id = nextTimerId++;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
  };
  vm.runInNewContext(bridgeCode, sandbox, { filename: "host-bridge.js" });

  return {
    window: fakeWindow,
    hostStateNode,
    sockets,
    timers,
    flushTimersByDelay(delayMs) {
      for (const [id, entry] of [...timers.entries()]) {
        if (entry.ms === delayMs) {
          timers.delete(id);
          entry.fn();
        }
      }
    },
  };
}

test("host-bridge maps loopback port 5173 to default Gateway port 19000", async () => {
  for (const href of ["http://127.0.0.1:5173/", "http://localhost:5173/app"]) {
    const env = loadBridge({ href });
    const connectPromise = env.window.rsiLabHost.connect();
    assert.equal(env.sockets.length, 1);
    const expectedHost = new URL(href).hostname;
    assert.equal(env.sockets[0].url, `ws://${expectedHost}:19000/ws`);
    env.sockets[0].open();
    await connectPromise;
    assert.equal(env.window.rsiLabHost.isReady(), true);
    assert.equal(env.hostStateNode.textContent, "宿主就绪");
    assert.equal(env.hostStateNode.className, "chip ok");
  }
});

test("host-bridge honors valid meta gateway port and upgrades https to wss", async () => {
  const localEnv = loadBridge({ href: "http://127.0.0.1:5173/", metaPort: "21345" });
  const localPromise = localEnv.window.rsiLabHost.connect();
  assert.equal(localEnv.sockets[0].url, "ws://127.0.0.1:21345/ws");
  localEnv.sockets[0].open();
  await localPromise;

  const tlsEnv = loadBridge({ href: "https://lab.example.org:8443/index.html" });
  const tlsPromise = tlsEnv.window.rsiLabHost.connect();
  assert.equal(tlsEnv.sockets[0].url, "wss://lab.example.org:8443/ws");
  tlsEnv.sockets[0].open();
  await tlsPromise;
});

test("host-bridge rejects invalid meta gateway ports and non-local overrides", async () => {
  const cases = [
    { href: "http://127.0.0.1:5173/", metaPort: "abc" },
    { href: "http://127.0.0.1:5173/", metaPort: "0" },
    { href: "http://127.0.0.1:5173/", metaPort: "70000" },
    { href: "https://remote.example.org/", metaPort: "19000" },
  ];
  for (const cfg of cases) {
    const env = loadBridge(cfg);
    await assert.rejects(() => env.window.rsiLabHost.connect(), /Gateway 端口配置无效/);
    assert.equal(env.sockets.length, 0);
    assert.equal(env.hostStateNode.className, "chip bad");
  }
});

test("host-bridge rejects pending RPCs on socket close and updates hostState on error", async () => {
  const env = loadBridge({ href: "http://127.0.0.1:19000/" });
  const rpcPromise = env.window.rsiLabHost.rpc("plugin.rsi_lab.meta", {});
  env.sockets[0].open();
  await Promise.resolve();
  assert.equal(env.sockets[0].sent.length, 1);

  env.sockets[0].emit("error");
  assert.equal(env.hostStateNode.textContent, "宿主连接失败");
  assert.equal(env.hostStateNode.className, "chip bad");

  env.sockets[0].close();
  await assert.rejects(() => rpcPromise, /宿主连接已断开/);
  assert.equal(env.window.rsiLabHost.isReady(), false);
  assert.equal(env.hostStateNode.textContent, "宿主断开");
  assert.equal(env.hostStateNode.className, "chip bad");
});

test("host-bridge clears pending RPC after timeout and ignores late response", async () => {
  const env = loadBridge({ href: "http://127.0.0.1:19000/" });
  const rpcPromise = env.window.rsiLabHost.rpc("plugin.rsi_lab.meta", {});
  env.sockets[0].open();
  await Promise.resolve();

  const requestId = env.sockets[0].sent[0].id;
  env.flushTimersByDelay(120000);
  await assert.rejects(() => rpcPromise, /宿主请求超时/);
  assert.equal(env.timers.size, 0);

  env.sockets[0].emit("message", {
    data: JSON.stringify({ type: "res", id: requestId, ok: true, payload: { default_root: "/tmp" } }),
  });
  assert.equal(env.window.rsiLabHost.isReady(), true);
  assert.equal(env.hostStateNode.textContent, "宿主就绪");

  // Follow-up RPC must still resolve cleanly without colliding with the expired ID.
  const followUp = env.window.rsiLabHost.rpc("plugin.rsi_lab.meta", {});
  await Promise.resolve();
  const followUpId = env.sockets[0].sent[1].id;
  assert.notEqual(followUpId, requestId);
  env.sockets[0].emit("message", {
    data: JSON.stringify({ type: "res", id: followUpId, ok: true, payload: { default_root: "/lab" } }),
  });
  assert.deepEqual(await followUp, { default_root: "/lab" });
});

test("host-bridge defaultRoot populates window.rsiLabHost.capabilities from plugin.rsi_lab.meta", async () => {
  const env = loadBridge({ href: "http://127.0.0.1:19000/" });
  const rootPromise = env.window.rsiLabHost.defaultRoot();
  env.sockets[0].open();
  await Promise.resolve();
  assert.equal(env.sockets[0].sent.length, 1);
  assert.equal(env.sockets[0].sent[0].method, "plugin.rsi_lab.meta");

  const metaId = env.sockets[0].sent[0].id;
  const capabilities = {
    assistant: true,
    planners: { default: "liteagent", runtimes: [{ id: "liteagent", available: true }] },
  };
  env.sockets[0].emit("message", {
    data: JSON.stringify({
      type: "res",
      id: metaId,
      ok: true,
      payload: { default_root: "/workspace", capabilities },
    }),
  });
  assert.equal(await rootPromise, "/workspace");
  assert.deepEqual(env.window.rsiLabHost.capabilities, capabilities);

  // When capabilities is omitted in meta response, defaultRoot still resolves cleanly.
  const secondPromise = env.window.rsiLabHost.defaultRoot();
  await Promise.resolve();
  const secondId = env.sockets[0].sent[1].id;
  env.sockets[0].emit("message", {
    data: JSON.stringify({
      type: "res",
      id: secondId,
      ok: true,
      payload: { default_root: "/workspace-2" },
    }),
  });
  assert.equal(await secondPromise, "/workspace-2");
});
