// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import nativeHelpers from "../../../../plugins/rsi-lab/tools/rsi_lab_native.cjs";

const { applyNativeEvent, createPendingTracker, handleGatewayFrame, isCancelInterrupt, saveJsonAtomic } = nativeHelpers;

test("createPendingTracker resolves, rejects, times out, and rejects all on close", async () => {
  const tracker = createPendingTracker(50);

  const resolved = new Promise((resolve, reject) => {
    tracker.register("id-1", "chat.send", resolve, reject);
  });
  assert.equal(tracker.size(), 1);
  assert.equal(tracker.settle({ type: "res", id: "id-1", ok: true, payload: { accepted: true } }), true);
  assert.deepEqual(await resolved, { accepted: true });
  assert.equal(tracker.size(), 0);

  const failed = new Promise((resolve, reject) => {
    tracker.register("id-2", "chat.send", resolve, reject);
  });
  assert.equal(tracker.settle({ type: "res", id: "id-2", ok: false, error: "boom" }), true);
  await assert.rejects(() => failed, /boom/);

  const closed = new Promise((resolve, reject) => {
    tracker.register("id-3", "chat.interrupt", resolve, reject, 10000);
  });
  tracker.rejectAll(new Error("Gateway 已断开"));
  await assert.rejects(() => closed, /Gateway 已断开/);
  assert.equal(tracker.size(), 0);

  const timedOut = new Promise((resolve, reject) => {
    tracker.register("id-4", "chat.send", resolve, reject, 15);
  });
  await assert.rejects(() => timedOut, /chat\.send 请求超时/);
  assert.equal(tracker.size(), 0);
});

test("handleGatewayFrame parses JSON, routes res/event frames, and ignores invalid data", async () => {
  const tracker = createPendingTracker(5000);
  const promise = new Promise((resolve, reject) => {
    tracker.register("r1", "ping", resolve, reject);
  });
  const events = [];
  const onEvent = (event, payload, sessionId) => {
    events.push({ event, payload, sessionId });
  };

  assert.equal(handleGatewayFrame("not-json", { tracker, onEvent }), false);
  assert.equal(handleGatewayFrame(JSON.stringify({ type: "unknown" }), { tracker, onEvent }), false);
  assert.equal(
    handleGatewayFrame(JSON.stringify({ type: "res", id: "r1", ok: true, payload: { ok: 1 } }), { tracker, onEvent }),
    true,
  );
  assert.deepEqual(await promise, { ok: 1 });

  assert.equal(
    handleGatewayFrame(
      JSON.stringify({ type: "event", event: "chat.tool_call", session_id: "s1", payload: { name: "ls" } }),
      { tracker, onEvent },
    ),
    true,
  );
  assert.deepEqual(events, [{ event: "chat.tool_call", payload: { name: "ls" }, sessionId: "s1" }]);
});

test("applyNativeEvent handles run-mode lifecycle events and session filtering", () => {
  const saved = [];
  let cancelled = false;
  const state = { tool_calls: 0, progress: "" };
  const context = {
    mode: "run",
    sessionId: "sess-1",
    state,
    save: (next) => saved.push({ ...next }),
    isCancelled: () => cancelled,
    sawFinal: false,
  };

  const ignored = applyNativeEvent("chat.tool_call", { session_id: "other" }, "sess-1", context);
  assert.deepEqual(ignored, { handled: false, terminal: false });

  const toolRes = applyNativeEvent("chat.tool_call", {}, "sess-1", context);
  assert.deepEqual(toolRes, { handled: true, terminal: false });
  assert.equal(state.tool_calls, 1);

  const askRes = applyNativeEvent("chat.ask_user_question", {}, "sess-1", context);
  assert.deepEqual(askRes, { handled: true, terminal: false });
  assert.equal(state.progress, "请在桌面任务中回答问题");
  assert.equal(saved.length, 2);

  applyNativeEvent("chat.final", { event_type: "runtime.accepted" }, "sess-1", context);
  assert.equal(context.sawFinal, false);

  applyNativeEvent("chat.final", { content: "done" }, "sess-1", context);
  assert.equal(context.sawFinal, true);

  const completeRes = applyNativeEvent(
    "chat.processing_status",
    { is_complete: true, is_processing: false },
    "sess-1",
    context,
  );
  assert.deepEqual(completeRes, { handled: true, terminal: true, exitCode: 0, stopReason: "end_turn" });

  const errRes = applyNativeEvent("chat.error", {}, "sess-1", context);
  assert.equal(errRes.handled, true);
  assert.equal(errRes.terminal, true);
  assert.match(errRes.error.message, /WorkSwarm 原生任务报错/);

  cancelled = true;
  const cancelledErr = applyNativeEvent("chat.error", {}, "sess-1", context);
  assert.deepEqual(cancelledErr, { handled: true, terminal: true, exitCode: 130 });
});

test("applyNativeEvent handles interrupt_result and processing_status without final in run mode", () => {
  assert.equal(isCancelInterrupt({ success: true, intent: "cancel" }), true);
  assert.equal(isCancelInterrupt({ success: true, action: "cancel" }), true);
  assert.equal(isCancelInterrupt({ success: true, cancelled: true }), true);
  assert.equal(isCancelInterrupt({ success: false, intent: "cancel" }), false);

  const runCtx = {
    mode: "run",
    sessionId: "sess-2",
    state: { tool_calls: 0, progress: "" },
    isCancelled: () => false,
    sawFinal: false,
  };
  assert.deepEqual(applyNativeEvent("chat.interrupt_result", { success: false, intent: "cancel" }, "sess-2", runCtx), {
    handled: false,
    terminal: false,
  });
  assert.deepEqual(applyNativeEvent("chat.interrupt_result", { success: true, intent: "cancel" }, "sess-2", runCtx), {
    handled: true,
    terminal: true,
    exitCode: 130,
    stopReason: "cancelled",
  });
  assert.deepEqual(
    applyNativeEvent("chat.processing_status", { is_complete: true, is_processing: false }, "sess-2", runCtx),
    { handled: true, terminal: true, exitCode: 130, stopReason: "cancelled" },
  );

  // After sawFinal, cancellation still overrides completion status.
  const cancelledAfterFinal = {
    mode: "run",
    sessionId: "sess-3",
    state: { tool_calls: 0, progress: "" },
    isCancelled: () => true,
    sawFinal: true,
  };
  assert.deepEqual(
    applyNativeEvent(
      "chat.processing_status",
      { is_complete: true, is_processing: false },
      "sess-3",
      cancelledAfterFinal,
    ),
    { handled: true, terminal: true, exitCode: 130, stopReason: "cancelled" },
  );
  assert.deepEqual(applyNativeEvent("chat.unknown_event", {}, "sess-3", cancelledAfterFinal), {
    handled: false,
    terminal: false,
  });
});

test("saveJsonAtomic writes valid JSON atomically without leaving temp files", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "corsi-native-test-"));
  try {
    const file = path.join(dir, "native-session.json");
    saveJsonAtomic(file, { session_id: "s-1", tool_calls: 2 });
    assert.deepEqual(JSON.parse(fs.readFileSync(file, "utf8")), { session_id: "s-1", tool_calls: 2 });
    assert.deepEqual(fs.readdirSync(dir), ["native-session.json"]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("handleGatewayFrame handles error fallback codes, unknown IDs, and non-object JSON", async () => {
  const tracker = createPendingTracker(5000);
  const rejected = new Promise((resolve, reject) => {
    tracker.register("err-1", "test.call", resolve, reject);
  });
  assert.equal(
    handleGatewayFrame(JSON.stringify({ type: "res", id: "err-1", ok: false, code: "E_BAD" }), { tracker }),
    true,
  );
  await assert.rejects(() => rejected, /E_BAD/);

  const fallbackErr = new Promise((resolve, reject) => {
    tracker.register("err-2", "test.call", resolve, reject);
  });
  assert.equal(tracker.settle({ type: "res", id: "err-2", ok: false }), true);
  await assert.rejects(() => fallbackErr, /Gateway 请求失败/);

  assert.equal(tracker.settle({ type: "res", id: "unknown-id", ok: true }), false);
  assert.equal(handleGatewayFrame("null", { tracker }), false);
  assert.equal(handleGatewayFrame("123", { tracker }), false);

  const events = [];
  assert.equal(
    handleGatewayFrame(
      { type: "event", event: "chat.final", payload: { ok: true }, session_id: "s-9" },
      { tracker, onEvent: (ev, payload, sid) => events.push({ ev, payload, sid }) },
    ),
    true,
  );
  assert.deepEqual(events, [{ ev: "chat.final", payload: { ok: true }, sid: "s-9" }]);
});
