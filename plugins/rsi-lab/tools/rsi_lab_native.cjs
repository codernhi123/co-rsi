// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const { randomUUID } = require("node:crypto");

const [action, port, directory] = process.argv.slice(2);
const job = path.resolve(directory);
const sessionFile = path.join(job, "native-session.json");
const viewId = randomUUID();
const mode = "agent.code.normal";
const ws = new WebSocket(`ws://127.0.0.1:${Number(port)}/ws`);
const pending = new Map();
let notify = () => {};
let disconnected = () => {};
let closing = false;

function send(method, params, stream = false) {
  return new Promise((resolve, reject) => {
    const id = randomUUID();
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`${method} 请求超时`));
    }, 45000);
    pending.set(id, { resolve, reject, timer });
    ws.send(JSON.stringify({ type: "req", id, method, params, ...(stream && { is_stream: true }) }));
  });
}

ws.addEventListener("message", (message) => {
  let frame;
  try { frame = JSON.parse(message.data); } catch { return; }
  if (frame.type === "res") {
    const request = pending.get(frame.id);
    if (!request) return;
    pending.delete(frame.id);
    clearTimeout(request.timer);
    if (frame.ok) request.resolve(frame.payload || {});
    else request.reject(new Error(frame.error || frame.code || "Gateway 请求失败"));
    return;
  }
  if (frame.type === "event") notify(frame.event, frame.payload || {}, frame.session_id);
});
ws.addEventListener("close", () => {
  const error = new Error("WorkSwarm Gateway 已断开，请在桌面端核对任务");
  for (const request of pending.values()) {
    clearTimeout(request.timer);
    request.reject(error);
  }
  pending.clear();
  disconnected(error);
});

function save(state) {
  const temp = sessionFile + ".tmp";
  fs.writeFileSync(temp, JSON.stringify(state));
  fs.renameSync(temp, sessionFile);
}

async function run() {
  const workspace = path.join(job, "workspace");
  // Creation belongs to the injected SDK service. This adapter only uses the
  // ordinary desktop chat/approval channel for that persisted native session.
  const state = JSON.parse(fs.readFileSync(sessionFile, "utf8"));
  if (!state.session_id || !state.project_id) throw new Error("原生任务尚未由 SDK 创建");
  const { session_id: sessionId, project_id: projectId } = state;
  if (fs.existsSync(path.join(job, "cancel.request"))) return 130;

  const finished = new Promise((resolve, reject) => {
    let final = false;
    disconnected = reject;
    notify = (event, payload, outerSession) => {
      if ((payload.session_id || outerSession) !== sessionId) return;
      if (event === "chat.tool_call") {
        state.tool_calls++;
        state.progress = "WorkSwarm 正在执行工具";
        save(state);
      } else if (event === "chat.ask_user_question") {
        state.progress = "请在桌面任务中回答问题";
        save(state);
      } else if (event === "chat.final") {
        if (payload.event_type !== "runtime.accepted") final = true;
      } else if (event === "chat.error") {
        if (fs.existsSync(path.join(job, "cancel.request"))) resolve(130);
        else reject(new Error("WorkSwarm 原生任务报错，请查看桌面会话"));
      } else if (event === "chat.interrupt_result" && payload.success !== false
          && (payload.intent === "cancel" || payload.action === "cancel" || payload.cancelled === true)) {
        resolve(130);
      } else if (event === "chat.processing_status" && payload.is_complete && !payload.is_processing) {
        if (!final || fs.existsSync(path.join(job, "cancel.request"))) resolve(130);
        else resolve(0);
      }
    };
  });
  // Attach immediately because a terminal frame can precede the send response.
  finished.catch(() => {});
  try {
    await send("chat.send", {
      session_id: sessionId, mode, work_mode: "code", project_id: projectId, project_dir: workspace,
      content: fs.readFileSync(path.join(job, "request.txt"), "utf8"), view_id: viewId,
    }, true);
    state.progress = action === "repair" ? "WorkSwarm 正在修正验证问题" : "WorkSwarm 正在适配";
    save(state);
    if (fs.existsSync(path.join(job, "cancel.request"))) {
      await send("chat.interrupt", { session_id: sessionId, mode, intent: "cancel" });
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

async function interactiveTurn() {
  const resultFile = path.join(job, "turn-result.json");
  const reqFile = path.join(job, "turn-request.json");
  const req = JSON.parse(fs.readFileSync(reqFile, "utf8"));
  const workspace = req.cwd || path.join(job, "workspace");
  const state = JSON.parse(fs.readFileSync(sessionFile, "utf8"));
  if (!state.session_id || !state.project_id) throw new Error("原生会话尚未由 SDK 创建");
  const { session_id: sessionId, project_id: projectId } = state;

  const events = [];
  let outputText = "";
  let stopReason = "end_turn";

  function writeResult(payload) {
    const temp = resultFile + ".tmp";
    fs.writeFileSync(temp, JSON.stringify(payload));
    fs.renameSync(temp, resultFile);
  }

  if (fs.existsSync(path.join(job, "cancel.request"))) {
    writeResult({ output_text: "", stop_reason: "cancelled", events });
    return 130;
  }

  const finished = new Promise((resolve) => {
    let sawFinal = false;
    disconnected = (err) => {
      events.push({ kind: "warning", payload: { message: err.message }, timestamp: Date.now() / 1000 });
      stopReason = "error";
      resolve(1);
    };
    notify = (event, payload, outerSession) => {
      if ((payload.session_id || outerSession) !== sessionId) return;
      const ts = Date.now() / 1000;
      if (event === "chat.tool_call") {
        state.tool_calls = (state.tool_calls || 0) + 1;
        state.progress = "WorkSwarm 正在执行工具";
        save(state);
        events.push({ kind: "tool_call", payload, timestamp: ts });
      } else if (event === "chat.final") {
        if (payload.event_type !== "runtime.accepted") {
          sawFinal = true;
          const text = payload.content ?? payload.text ?? payload.message ?? "";
          if (typeof text === "string" && text) outputText = text;
          events.push({ kind: "message", payload: { text: outputText }, timestamp: ts });
        }
      } else if (event === "chat.error") {
        const message = payload.error || payload.message || "WorkSwarm 原生对话报错";
        events.push({ kind: "warning", payload: { message }, timestamp: ts });
        if (fs.existsSync(path.join(job, "cancel.request"))) {
          stopReason = "cancelled";
          resolve(130);
        } else {
          stopReason = "error";
          if (!outputText) outputText = String(message);
          resolve(1);
        }
      } else if (event === "chat.interrupt_result" && payload.success !== false
          && (payload.intent === "cancel" || payload.action === "cancel" || payload.cancelled === true)) {
        stopReason = "cancelled";
        resolve(130);
      } else if (event === "chat.processing_status" && payload.is_complete && !payload.is_processing) {
        if (fs.existsSync(path.join(job, "cancel.request"))) {
          stopReason = "cancelled";
          resolve(130);
        } else if (!sawFinal) {
          stopReason = "cancelled";
          resolve(130);
        } else {
          stopReason = "end_turn";
          resolve(0);
        }
      }
    };
  });
  try {
    await send("chat.send", {
      session_id: sessionId, mode, work_mode: "code", project_id: projectId, project_dir: workspace,
      content: String(req.text || ""), view_id: viewId,
    }, true);
    state.progress = "WorkSwarm 正在回复";
    save(state);
    if (fs.existsSync(path.join(job, "cancel.request"))) {
      await send("chat.interrupt", { session_id: sessionId, mode, intent: "cancel" });
    }
    const code = await finished;
    writeResult({ output_text: outputText, stop_reason: stopReason, events });
    state.progress = code === 0 ? "已回复" : code === 130 ? "已取消" : "执行失败";
    save(state);
    return code;
  } finally {
    notify = () => {};
    disconnected = () => {};
  }
}

async function cancel() {
  if (!fs.existsSync(sessionFile)) return 0;
  const { session_id: sessionId } = JSON.parse(fs.readFileSync(sessionFile, "utf8"));
  if (!sessionId) return 0;
  const response = await send("chat.interrupt", { session_id: sessionId, mode, intent: "cancel" });
  if (response.success === false) throw new Error("WorkSwarm 未确认取消，请在桌面任务里核对");
  return 0;
}

const connecting = setTimeout(() => {
  console.error("无法连接 WorkSwarm Gateway");
  process.exitCode = 1;
  ws.close();
}, 10000);
ws.addEventListener("error", () => {
  if (closing) return;
  clearTimeout(connecting);
  console.error("WorkSwarm Gateway 连接异常");
  process.exitCode = 1;
});
ws.addEventListener("open", async () => {
  clearTimeout(connecting);
  try {
    process.exitCode = await (
      action === "cancel" ? cancel() : action === "interactive" ? interactiveTurn() : run()
    );
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  } finally {
    closing = true;
    const closeTimer = setTimeout(() => process.exit(process.exitCode ?? 0), 1500);
    ws.addEventListener("close", () => clearTimeout(closeTimer), { once: true });
    ws.close();
  }
});
