// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { randomUUID } = require("node:crypto");

const MODE = "agent.code.normal";
const DEFAULT_RPC_TIMEOUT_MS = 45000;
const CONNECT_TIMEOUT_MS = 10000;
const CLOSE_GRACE_MS = 1500;

function createPendingTracker(defaultTimeoutMs = DEFAULT_RPC_TIMEOUT_MS) {
  const pending = new Map();

  function register(id, method, resolve, reject, timeoutMs = defaultTimeoutMs) {
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`${method} 请求超时`));
    }, timeoutMs);
    pending.set(id, { resolve, reject, timer });
    return id;
  }

  function settle(frame) {
    if (frame?.type !== "res") {
      return false;
    }
    const request = pending.get(frame.id);
    if (!request) {
      return false;
    }
    pending.delete(frame.id);
    clearTimeout(request.timer);
    if (frame.ok) {
      request.resolve(frame.payload || {});
    } else {
      request.reject(new Error(frame.error || frame.code || "Gateway 请求失败"));
    }
    return true;
  }

  function rejectAll(error) {
    for (const request of pending.values()) {
      clearTimeout(request.timer);
      request.reject(error);
    }
    pending.clear();
  }

  function size() {
    return pending.size;
  }

  return { register, settle, rejectAll, size };
}

function handleGatewayFrame(rawOrFrame, { tracker, onEvent }) {
  let frame = rawOrFrame;
  if (typeof rawOrFrame === "string") {
    try {
      frame = JSON.parse(rawOrFrame);
    } catch {
      return false;
    }
  }
  if (!frame || typeof frame !== "object") {
    return false;
  }
  if (frame.type === "res") {
    return tracker ? tracker.settle(frame) : false;
  }
  if (frame.type === "event") {
    if (onEvent) {
      onEvent(frame.event, frame.payload || {}, frame.session_id);
    }
    return true;
  }
  return false;
}

function isCancelInterrupt(payload) {
  const safe = payload || {};
  return safe.success !== false && (safe.intent === "cancel" || safe.action === "cancel" || safe.cancelled === true);
}

function applyNativeEvent(event, payload, outerSession, context) {
  const safePayload = payload || {};
  if ((safePayload.session_id || outerSession) !== context.sessionId) {
    return { handled: false, terminal: false };
  }
  const save = context.save;
  const state = context.state;
  const isCancelled = context.isCancelled || (() => false);

  if (event === "chat.tool_call") {
    state.tool_calls = (state.tool_calls || 0) + 1;
    state.progress = "WorkSwarm 正在执行工具";
    if (save) {
      save(state);
    }
    return { handled: true, terminal: false };
  }

  if (event === "chat.ask_user_question") {
    state.progress = "请在桌面任务中回答问题";
    if (save) {
      save(state);
    }
    return { handled: true, terminal: false };
  }

  if (event === "chat.final") {
    if (safePayload.event_type !== "runtime.accepted") {
      context.sawFinal = true;
    }
    return { handled: true, terminal: false };
  }

  if (event === "chat.error") {
    if (isCancelled()) {
      return { handled: true, terminal: true, exitCode: 130 };
    }
    return {
      handled: true,
      terminal: true,
      error: new Error("WorkSwarm 原生任务报错，请查看桌面会话"),
    };
  }

  if (event === "chat.interrupt_result" && isCancelInterrupt(safePayload)) {
    return { handled: true, terminal: true, exitCode: 130, stopReason: "cancelled" };
  }

  if (event === "chat.processing_status" && safePayload.is_complete && !safePayload.is_processing) {
    if (isCancelled() || !context.sawFinal) {
      return { handled: true, terminal: true, exitCode: 130, stopReason: "cancelled" };
    }
    return { handled: true, terminal: true, exitCode: 0, stopReason: "end_turn" };
  }

  return { handled: false, terminal: false };
}

function saveJsonAtomic(filePath, data) {
  const temp = `${filePath}.tmp`;
  fs.writeFileSync(temp, JSON.stringify(data));
  fs.renameSync(temp, filePath);
}

function main(argv = process.argv.slice(2)) {
  const [action, port, directory] = argv;
  const job = path.resolve(directory);
  const sessionFile = path.join(job, "native-session.json");
  const viewId = randomUUID();
  const ws = new WebSocket(`ws://127.0.0.1:${Number(port)}/ws`);
  const tracker = createPendingTracker(DEFAULT_RPC_TIMEOUT_MS);
  let notify = () => {};
  let disconnected = () => {};
  let closing = false;

  function send(method, params, stream = false) {
    return new Promise((resolve, reject) => {
      const id = randomUUID();
      tracker.register(id, method, resolve, reject);
      ws.send(JSON.stringify({ type: "req", id, method, params, ...(stream && { is_stream: true }) }));
    });
  }

  ws.addEventListener("message", (message) => {
    handleGatewayFrame(message.data, {
      tracker,
      onEvent: (event, payload, sessionId) => {
        notify(event, payload, sessionId);
      },
    });
  });

  ws.addEventListener("close", () => {
    const error = new Error("WorkSwarm Gateway 已断开，请在桌面端核对任务");
    tracker.rejectAll(error);
    disconnected(error);
  });

  function save(state) {
    saveJsonAtomic(sessionFile, state);
  }

  function isCancelled() {
    return fs.existsSync(path.join(job, "cancel.request"));
  }

  async function run() {
    const workspace = path.join(job, "workspace");
    // Creation belongs to the injected SDK service. This adapter only uses the
    // ordinary desktop chat/approval channel for that persisted native session.
    const state = JSON.parse(fs.readFileSync(sessionFile, "utf8"));
    if (!state.session_id || !state.project_id) {
      throw new Error("原生任务尚未由 SDK 创建");
    }
    const { session_id: sessionId, project_id: projectId } = state;
    if (isCancelled()) {
      return 130;
    }

    const finished = new Promise((resolve, reject) => {
      const context = {
        mode: "run",
        sessionId,
        state,
        save,
        isCancelled,
        sawFinal: false,
      };
      disconnected = reject;
      notify = (event, payload, outerSession) => {
        const result = applyNativeEvent(event, payload, outerSession, context);
        if (!result.terminal) {
          return;
        }
        if (result.error) {
          reject(result.error);
        } else {
          resolve(result.exitCode);
        }
      };
    });
    // Attach immediately because a terminal frame can precede the send response.
    finished.catch(() => {});
    try {
      await send(
        "chat.send",
        {
          session_id: sessionId,
          mode: MODE,
          work_mode: "code",
          project_id: projectId,
          project_dir: workspace,
          content: fs.readFileSync(path.join(job, "request.txt"), "utf8"),
          view_id: viewId,
        },
        true,
      );
      state.progress = action === "repair" ? "WorkSwarm 正在修正验证问题" : "WorkSwarm 正在适配";
      save(state);
      if (isCancelled()) {
        await send("chat.interrupt", { session_id: sessionId, mode: MODE, intent: "cancel" });
      }
      const code = await finished;
      state.progress = code === 0 ? "桌面任务已结束" : "桌面任务已取消";
      save(state);
      return code;
    } finally {
      notify = () => {};
      disconnected = () => {};
    }
  }

  async function cancel() {
    if (!fs.existsSync(sessionFile)) {
      return 0;
    }
    const { session_id: sessionId } = JSON.parse(fs.readFileSync(sessionFile, "utf8"));
    if (!sessionId) {
      return 0;
    }
    const response = await send("chat.interrupt", { session_id: sessionId, mode: MODE, intent: "cancel" });
    if (response.success === false) {
      throw new Error("WorkSwarm 未确认取消，请在桌面任务里核对");
    }
    return 0;
  }

  const connecting = setTimeout(() => {
    console.error("无法连接 WorkSwarm Gateway");
    process.exitCode = 1;
    ws.close();
  }, CONNECT_TIMEOUT_MS);

  ws.addEventListener("error", () => {
    if (closing) {
      return;
    }
    clearTimeout(connecting);
    console.error("WorkSwarm Gateway 连接异常");
    process.exitCode = 1;
  });

  ws.addEventListener("open", async () => {
    clearTimeout(connecting);
    try {
      process.exitCode = await (action === "cancel" ? cancel() : run());
    } catch (error) {
      console.error(error.message);
      process.exitCode = 1;
    } finally {
      closing = true;
      const closeTimer = setTimeout(() => process.exit(process.exitCode ?? 0), CLOSE_GRACE_MS);
      ws.addEventListener("close", () => clearTimeout(closeTimer), { once: true });
      ws.close();
    }
  });
}

module.exports = {
  applyNativeEvent,
  createPendingTracker,
  handleGatewayFrame,
  isCancelInterrupt,
  main,
  saveJsonAtomic,
};

if (require.main === module) {
  main();
}
