// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const { createHash } = require("node:crypto");
const { spawn } = require("node:child_process");
const path = require("node:path");
const cli = path.resolve(__dirname, "../../../plugins/rsi-lab/tools/rsi_lab_cli.cjs");
const { request } = require(cli);

// Independent WebSocket peer, rather than mocking the client under test.
async function gateway(t, handler) {
  const sockets = new Set();
  const server = http.createServer();
  server.on("upgrade", (req, socket) => {
    sockets.add(socket);
    socket.on("error", () => {}); // CLI may exit immediately after flushing its JSON.
    socket.on("close", () => sockets.delete(socket));
    const accept = createHash("sha1")
      .update(req.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11")
      .digest("base64");
    socket.write(
      `HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );
    let pending = Buffer.alloc(0);
    socket.on("data", (chunk) => {
      pending = Buffer.concat([pending, chunk]);
      while (pending.length >= 2) {
        const opcode = pending[0] & 15;
        let size = pending[1] & 127;
        let offset = 2;
        if (size === 126) {
          if (pending.length < 4) return;
          size = pending.readUInt16BE(2);
          offset = 4;
        }
        assert.notEqual(size, 127);
        if (pending.length < offset + 4 + size) return;
        const mask = pending.subarray(offset, offset + 4);
        const body = Buffer.from(pending.subarray(offset + 4, offset + 4 + size));
        for (let i = 0; i < body.length; i++) body[i] ^= mask[i % 4];
        pending = pending.subarray(offset + 4 + size);
        if (opcode === 8) {
          socket.end(Buffer.from([0x88, 0]));
          return;
        }
        if (opcode !== 1) continue;
        handler(
          JSON.parse(body.toString()),
          (response) => {
            const data = Buffer.from(JSON.stringify(response));
            const header =
              data.length < 126
                ? Buffer.from([0x81, data.length])
                : Buffer.from([0x81, 126, data.length >> 8, data.length & 255]);
            socket.write(Buffer.concat([header, data]));
          },
          socket,
        );
      }
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    for (const socket of sockets) socket.destroy();
    await new Promise((resolve) => server.close(resolve));
  });
  return server.address().port;
}

function run(args) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [cli, ...args], { stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (data) => {
      stdout += data;
    });
    child.stderr.on("data", (data) => {
      stderr += data;
    });
    child.on("error", reject);
    child.on("exit", (code) => resolve({ code, stdout, stderr, payload: JSON.parse(stdout) }));
  });
}

test("start defaults to preview; actual execution uses the existing Gateway route", async (t) => {
  const requests = [];
  const port = await gateway(t, (frame, reply) => {
    requests.push(frame);
    reply({ type: "res", id: frame.id, ok: true, payload: { success: true, accepted: true } });
  });
  const args = [
    "--root",
    "/project",
    "--port",
    String(port),
    "start",
    "--name",
    "demo",
    "--experiment",
    "examples/test.yaml",
  ];
  const preview = await run(args);
  assert.equal(preview.code, 0, preview.stdout + preview.stderr);
  assert.equal(requests[0].method, "plugin.rsi_lab.http");
  assert.equal(requests[0].params.path, "/api/start");
  assert.equal(requests[0].params.method, "POST");
  assert.equal(requests[0].params.body.dry_run, true);
  assert.equal((await run([...args, "--execute"])).code, 1);
  assert.equal(requests.length, 1);
  assert.equal((await run([...args, "--execute", "--confirm", "--steps", "init,run"])).code, 0);
  assert.equal(requests[1].params.body.dry_run, false);
  assert.deepEqual(requests[1].params.body.steps, ["init", "run"]);
});

test("adopt, list, detail and stop map to public requests", async (t) => {
  const requests = [];
  const port = await gateway(t, (frame, reply) => {
    requests.push(frame.params);
    reply({ type: "res", id: frame.id, ok: true, payload: { success: true } });
  });
  const args = ["--root", "/project", "--port", String(port)];
  assert.equal(
    (await run([...args, "adopt", "--name", "demo", "--container", "external", "--run-dir", "/custom/run"])).code,
    0,
  );
  assert.deepEqual(requests[0].body, { root: "/project", name: "demo", container: "external", run_dir: "/custom/run" });
  for (const action of ["list", "detail", "stop"]) {
    assert.equal((await run([...args, action, ...(action === "list" ? [] : ["--name", "demo"])])).code, 0);
  }
  assert.deepEqual(
    requests.map((item) => [item.method, item.path]),
    [
      ["POST", "/api/adopt"],
      ["GET", "/api/runs"],
      ["GET", "/api/run"],
      ["POST", "/api/stop"],
    ],
  );
});

test("business failure keeps error code and exits nonzero", async (t) => {
  const port = await gateway(t, (frame, reply) =>
    reply({
      type: "res",
      id: frame.id,
      ok: true,
      payload: { success: false, code: "RUN_CONFLICT", error: "Already bound" },
    }),
  );
  const result = await run(["--root", "/project", "--port", String(port), "stop", "--name", "demo"]);
  assert.equal(result.code, 1);
  assert.equal(result.payload.code, "RUN_CONFLICT");
});

test("disconnect and timeout fail once without replaying a mutation", async (t) => {
  for (const mode of ["disconnect", "timeout"]) {
    let requests = 0;
    const port = await gateway(t, (frame, reply, socket) => {
      requests++;
      if (mode === "disconnect") socket.destroy();
    });
    const result = await run([
      "--root",
      "/project",
      "--port",
      String(port),
      "--timeout",
      "500",
      "stop",
      "--name",
      "demo",
    ]);
    assert.equal(result.code, 1);
    assert.equal(result.payload.code, "CLI_ERROR");
    assert.equal(requests, 1);
  }
});

test("unknown actions are rejected before connecting", async () => {
  const args = ["--root", "/project", "--name", "demo"];
  for (const action of ["toString", "constructor", "unknown"]) {
    assert.throws(() => request([...args, action]), /需要指定 start/);
  }
  // The entry point reports all parser failures through the same catch block.
  const result = await run([...args, "constructor"]);
  assert.equal(result.code, 1);
  assert.match(result.payload.error, /需要指定 start/);
});

test("timeout is bounded by the representable Node timer range", () => {
  const args = ["--root", "/project", "list", "--timeout"];
  for (const value of [1, 2147483647]) {
    assert.equal(request([...args, String(value)]).timeout, value);
  }
  for (const value of [0, 1.5, 2147483648]) {
    assert.throws(() => request([...args, String(value)]), /--timeout.*2147483647/);
  }
});

test("unrelated or invalid frame shapes do not interrupt a valid response", async (t) => {
  const port = await gateway(t, (frame, reply) => {
    reply(null);
    reply([{ type: "res", id: frame.id }]);
    reply({ type: "res", id: "another-request", ok: false, error: "wrong response" });
    reply({ type: "res", id: frame.id, ok: true, payload: { success: true, runs: [] } });
  });
  const result = await run(["--root", "/project", "--port", String(port), "list"]);
  assert.equal(result.code, 0);
  assert.deepEqual(result.payload, { success: true, runs: [] });
});

test("matching responses must contain an object payload with a boolean success", async (t) => {
  const port = await gateway(t, (frame, reply) => {
    reply({ type: "res", id: frame.id, ok: true, payload: [] });
  });
  const result = await run(["--root", "/project", "--port", String(port), "list"]);
  assert.equal(result.code, 1);
  assert.match(result.payload.error, /Gateway 响应格式无效/);
});
