// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"use strict";

// Thin client: all job writes and background pipelines belong to the Gateway.
const { randomUUID } = require("node:crypto");
const { parseArgs } = require("node:util");
const MAX_TIMEOUT_MS = 2_147_483_647;

function request(argv) {
  const { values: v, positionals } = parseArgs({
    args: argv,
    allowPositionals: true,
    options: {
      root: { type: "string" },
      port: { type: "string", default: "19000" },
      timeout: { type: "string", default: "180000" },
      name: { type: "string" },
      experiment: { type: "string" },
      image: { type: "string" },
      "env-file": { type: "string" },
      steps: { type: "string" },
      container: { type: "string" },
      "run-dir": { type: "string" },
      execute: { type: "boolean", default: false },
      confirm: { type: "boolean", default: false },
      help: { type: "boolean", default: false },
    },
  });
  if (v.help) return null;
  const action = positionals[0];
  const routes = { start: "/api/start", adopt: "/api/adopt", list: "/api/runs", detail: "/api/run", stop: "/api/stop" };
  if (positionals.length !== 1 || !Object.hasOwn(routes, action))
    throw new Error("需要指定 start、adopt、list、detail 或 stop");
  if (!v.root) throw new Error("需要 --root 指定平台绝对路径");
  const port = Number(v.port);
  const timeout = Number(v.timeout);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("--port 必须为有效端口");
  if (!Number.isInteger(timeout) || timeout < 1 || timeout > MAX_TIMEOUT_MS) {
    throw new Error(`--timeout 必须为 1..${MAX_TIMEOUT_MS} 之间的整数毫秒`);
  }
  if (action !== "list" && !v.name) throw new Error("需要 --name");
  if (action === "start" && !v.experiment) throw new Error("start 需要 --experiment");
  if (action === "adopt" && (!v.container || !v["run-dir"])) throw new Error("adopt 需要 --container 和 --run-dir");
  if (v.execute && action !== "start") throw new Error("--execute 仅适用于 start");
  if (v.execute && !v.confirm) throw new Error("实际运行需要 --execute --confirm");
  const body = { root: v.root };
  if (v.name) body.name = v.name;
  if (action === "start") {
    Object.assign(body, { run_name: v.name, experiment: v.experiment, dry_run: !v.execute, confirm: v.confirm });
    if (v.image) body.image = v.image;
    if (v["env-file"]) body.env_file = v["env-file"];
    if (v.steps) {
      body.steps = v.steps.split(",");
      if (body.steps.some((step) => !["prepare", "init", "run"].includes(step)))
        throw new Error("--steps 使用 prepare,init,run 的子集");
    }
  }
  if (action === "adopt") Object.assign(body, { container: v.container, run_dir: v["run-dir"] });
  return {
    port,
    timeout,
    params: { method: ["list", "detail"].includes(action) ? "GET" : "POST", path: routes[action], body },
  };
}

function isObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function callGateway({ port, timeout, params }) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(`ws://127.0.0.1:${port}/ws`);
    const id = randomUUID();
    let settled = false;
    const finish = (error, payload) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      // Do not wait for a broken peer's close handshake to finish the CLI.
      ws.close();
      if (error) reject(error);
      else resolve(payload);
    };
    const timer = setTimeout(() => finish(new Error("Gateway 请求超时；请先查询运行状态再重试变更")), timeout);
    ws.addEventListener("open", () => {
      ws.send(JSON.stringify({ type: "req", id, method: "plugin.rsi_lab.http", params }));
    });
    ws.addEventListener("message", (message) => {
      let frame;
      try {
        frame = JSON.parse(message.data);
      } catch {
        return;
      }
      if (!isObject(frame) || frame.type !== "res" || frame.id !== id) return;
      if (!frame.ok) finish(new Error(frame.error || frame.code || "Gateway 拒绝请求"));
      else if (!isObject(frame.payload) || typeof frame.payload.success !== "boolean")
        finish(new Error("Gateway 响应格式无效"));
      else finish(null, frame.payload);
    });
    ws.addEventListener("error", () => finish(new Error("无法连接本地 WorkSwarm Gateway；请确认已启动并加载 RSI Lab")));
    ws.addEventListener("close", () => finish(new Error("Gateway 已断开；请先查询运行状态再重试变更")));
  });
}

async function main(argv) {
  try {
    const operation = request(argv);
    if (!operation) {
      process.stdout.write(
        "Usage: node rsi_lab_cli.cjs --root <absolute-path> [--port 19000] <start|adopt|list|detail|stop> [options]\n" +
          "start --name NAME --experiment YAML [--image IMAGE] [--env-file PATH] [--steps prepare,init,run] [--execute --confirm]\n" +
          "adopt --name NAME --container NAME_OR_ID --run-dir /absolute/container/run\n" +
          `detail/stop --name NAME; --timeout MILLISECONDS (1..${MAX_TIMEOUT_MS}, default 180000)\n`,
      );
      return 0;
    }
    const result = await callGateway(operation);
    process.stdout.write(JSON.stringify(result) + "\n");
    return result.success ? 0 : 1;
  } catch (error) {
    process.stdout.write(JSON.stringify({ success: false, code: "CLI_ERROR", error: error.message }) + "\n");
    return 1;
  }
}

if (require.main === module)
  main(process.argv.slice(2)).then((code) => {
    // Flush the JSON before exiting; a dead peer must not prolong close handshake.
    process.stdout.write("", () => process.exit(code));
  });
module.exports = { request, callGateway, main };
