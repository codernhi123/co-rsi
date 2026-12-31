// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/**
 * WorkSwarm host bridge for the CO-RSI workbench.
 *
 * The page runs inside a Gateway-hosted iframe and has no HTTP backend of its
 * own. This file keeps the existing console code untouched by shimming
 * `window.fetch` onto Gateway RPC calls over `/ws`. The default local desktop
 * Web proxy rejects opaque iframe origins, so that layout uses Gateway directly.
 */
(function bridge(window, document) {
  const WS_PATH = "/ws";
  const RPC_HTTP = "plugin.rsi_lab.http";
  const RPC_META = "plugin.rsi_lab.meta";
  const RPC_TIMEOUT_MS = 120000;
  const CONNECT_TIMEOUT_MS = 8000;
  const API_PATHS = new Set([
    "/api/bootstrap",
    "/api/runs",
    "/api/run",
    "/api/log",
    "/api/call-record",
    "/api/artifact",
    "/api/game-replay",
    "/api/experiment",
    "/api/artifact/export",
    "/api/start",
    "/api/dataset-import",
    "/api/experiment-assistant",
    "/api/assistant/threads",
    "/api/assistant/threads/delete",
    "/api/assistant/events",
    "/api/assistant/drafts/undo",
    "/api/assistant/proposals",
    "/api/stop",
    "/api/resume",
    "/api/checkpoints",
    "/api/events",
    "/api/delete",
    "/api/jobs",
    "/api/meta",
    "/api/images",
    "/api/overview",
    "/api/compare",
    "/api/settings",
  ]);
  const PROPOSAL_DECISION = /^\/api\/assistant\/proposals\/[a-f0-9]{32}\/(?:approve|reject)$/;

  const pending = new Map();
  let socket = null;
  let connecting = null;
  let sequence = 0;
  let hostReady = false;

  function hostState(text, kind) {
    const node = document.getElementById("hostState");
    if (!node) return;
    node.textContent = text;
    node.className = `chip ${kind}`;
  }

  function socketURL() {
    const page = new URL(window.location.href);
    if (page.protocol !== "http:" && page.protocol !== "https:") {
      throw new Error("请通过 WorkSwarm 打开 CO-RSI。");
    }
    const url = new URL(WS_PATH, page);
    if (url.origin !== page.origin) throw new Error("宿主连接必须保持同源。");
    const local = ["127.0.0.1", "localhost", "[::1]"].includes(page.hostname);
    const configuredPort = document.querySelector?.('meta[name="rsi-lab-gateway-port"]')?.content;
    if (configuredPort) {
      if (!local || !/^\d+$/.test(configuredPort) || Number(configuredPort) < 1 || Number(configuredPort) > 65535) {
        throw new Error("Gateway 端口配置无效；仅允许指定本机端口。");
      }
      url.port = String(Number(configuredPort));
    } else if (local && page.protocol === "http:" && page.port === "5173") {
      // WorkSwarm's default desktop Web proxy (5173) rejects Origin:null.
      // Keep the same loopback host and use its documented Gateway port.
      url.port = "19000";
    }
    url.protocol = page.protocol === "https:" ? "wss:" : "ws:";
    return url.href;
  }

  function rejectPending(message) {
    for (const request of pending.values()) {
      clearTimeout(request.timer);
      request.reject(new Error(message));
    }
    pending.clear();
  }

  function connect() {
    if (socket && socket.readyState === 1) return Promise.resolve();
    if (connecting) return connecting;
    hostState("连接宿主…", "idle");
    let resolveConnect;
    let rejectConnect;
    const promise = new Promise((resolve, reject) => {
      resolveConnect = resolve;
      rejectConnect = reject;
    });
    connecting = promise;
    let next;
    try {
      next = new WebSocket(socketURL());
    } catch (error) {
      connecting = null;
      hostState("宿主不可用", "bad");
      rejectConnect(error);
      return promise;
    }
    socket = next;
    const timer = setTimeout(() => {
      connecting = null;
      hostState("宿主连接超时", "bad");
      rejectConnect(new Error("宿主连接超时。"));
      try {
        next.close();
      } catch (error) {
        void error;
      }
    }, CONNECT_TIMEOUT_MS);

    next.addEventListener("open", () => {
      if (socket !== next) return;
      clearTimeout(timer);
      connecting = null;
      hostReady = true;
      hostState("宿主就绪", "ok");
      resolveConnect();
    });
    next.addEventListener("message", (event) => {
      if (socket !== next) return;
      let frame;
      try {
        frame = JSON.parse(event.data);
      } catch (error) {
        void error;
        return;
      }
      if (!frame || frame.type !== "res") return;
      const request = pending.get(frame.id);
      if (!request) return;
      pending.delete(frame.id);
      clearTimeout(request.timer);
      if (frame.ok === true) request.resolve(frame.payload || {});
      else {
        const error = new Error(frame.error || "宿主请求失败。");
        error.code = frame.code || "RSI_LAB_RPC_FAILED";
        request.reject(error);
      }
    });
    next.addEventListener("error", () => {
      if (socket !== next) return;
      clearTimeout(timer);
      connecting = null;
      hostState("宿主连接失败", "bad");
      rejectConnect(new Error("宿主连接失败，请核对 WorkSwarm Gateway 端口。"));
    });
    next.addEventListener("close", () => {
      clearTimeout(timer);
      if (socket !== next) return;
      socket = null;
      connecting = null;
      hostReady = false;
      hostState("宿主断开", "bad");
      rejectConnect(new Error("宿主握手完成前连接已关闭，请核对 WorkSwarm Gateway。"));
      rejectPending("宿主连接已断开。");
    });
    return promise;
  }

  function rpc(method, params) {
    const ensure = socket && socket.readyState === 1 ? Promise.resolve() : connect();
    return ensure.then(
      () =>
        new Promise((resolve, reject) => {
          const id = `rsi-lab-${Date.now()}-${++sequence}`;
          const timer = setTimeout(() => {
            pending.delete(id);
            reject(new Error("宿主请求超时。"));
          }, RPC_TIMEOUT_MS);
          pending.set(id, { resolve, reject, timer });
          try {
            socket.send(JSON.stringify({ type: "req", id, method, params: params || {} }));
          } catch (error) {
            clearTimeout(timer);
            pending.delete(id);
            reject(error);
          }
        }),
    );
  }

  function makeResponse(payload) {
    const body = payload && typeof payload === "object" ? payload : {};
    const status = Number.isInteger(body.http_status) ? body.http_status : body.success === true ? 200 : 400;
    const ok = status >= 200 && status < 300 && body.success === true;
    return {
      ok,
      status,
      async json() {
        return body;
      },
      async text() {
        return JSON.stringify(body);
      },
    };
  }

  window.fetch = function shimmedFetch(input, init) {
    let url;
    try {
      url = new URL(typeof input === "string" ? input : input.url, window.location.href);
    } catch (error) {
      return Promise.reject(error);
    }
    const method = String((init && init.method) || (input && input.method) || "GET").toUpperCase();
    if (!API_PATHS.has(url.pathname) && !(method === "POST" && PROPOSAL_DECISION.test(url.pathname))) {
      return Promise.reject(new Error(`CO-RSI 只支持宿主接口，拒绝访问 ${url.pathname}`));
    }
    const query = {};
    for (const [key, value] of url.searchParams.entries()) query[key] = value;
    let body = {};
    const rawBody = init && typeof init.body === "string" ? init.body : "";
    if (rawBody) {
      try {
        body = JSON.parse(rawBody) || {};
      } catch (error) {
        return Promise.resolve(
          makeResponse({ success: false, code: "BODY_INVALID", error: `请求体不是合法 JSON：${error.message}` }),
        );
      }
    }
    return rpc(RPC_HTTP, { method, path: url.pathname, query, body }).then(
      (payload) => makeResponse(payload),
      (error) => makeResponse({ success: false, code: error.code || "HOST_OFFLINE", error: error.message }),
    );
  };

  async function defaultRoot() {
    const meta = await rpc(RPC_META, {});
    if (window.rsiLabHost) {
      window.rsiLabHost.capabilities = meta?.capabilities || { assistant: true, dataset_agent: true };
    }
    return meta?.default_root || "";
  }

  window.rsiLabHost = { rpc, connect, defaultRoot, isReady: () => hostReady };
})(window, document);
