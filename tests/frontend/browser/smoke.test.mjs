// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "../../..");

const DEFAULT_CHROME_CANDIDATES = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"];

const CORE_ASSETS = [
  "/",
  "/tokens.css",
  "/styles.css",
  "/model-settings.css",
  "/theme.js",
  "/standalone-bridge.js",
  "/assistant-store.js",
  "/agent-view.css",
  "/agent-view.js",
  "/app.js",
  "/model-settings.js",
  "/agent.js",
  "/experiment-assistant.css",
  "/experiment-assistant.js",
];

function whichExecutable(command) {
  const result = spawnSync("which", [command], { encoding: "utf8" });
  if (result.status !== 0) {
    return "";
  }
  const candidate = result.stdout.trim().split(/\r?\n/)[0];
  if (candidate && fs.existsSync(candidate)) {
    return candidate;
  }
  return "";
}

function resolveChromeExecutable() {
  const envBin = (process.env.CORSI_CHROME_BIN || "").trim();
  if (envBin) {
    if (fs.existsSync(envBin)) {
      return envBin;
    }
    throw new Error(`FE_BROWSER_MISSING: CORSI_CHROME_BIN does not exist: ${envBin}`);
  }
  for (const candidate of DEFAULT_CHROME_CANDIDATES) {
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  for (const cmd of ["google-chrome", "chromium", "chromium-browser"]) {
    const found = whichExecutable(cmd);
    if (found) {
      return found;
    }
  }
  const playwrightBin = chromium.executablePath();
  if (playwrightBin && fs.existsSync(playwrightBin)) {
    return playwrightBin;
  }
  throw new Error(
    "FE_BROWSER_MISSING: no Chrome/Chromium executable found. " +
      "Install Google Chrome / Chromium, set CORSI_CHROME_BIN, or run `npx playwright-core install chromium`.",
  );
}

function resolvePythonExecutable() {
  const envCorsiPython = (process.env.CORSI_PYTHON_BIN || "").trim();
  if (envCorsiPython) {
    return envCorsiPython;
  }
  const envPython = (process.env.PYTHON || "").trim();
  if (envPython) {
    return envPython;
  }
  for (const candidate of [
    path.join(repoRoot, ".venv", "bin", "python"),
    path.resolve(repoRoot, "../../.venv/bin/python"),
  ]) {
    if (fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return "python3";
}

function startLabServer(rootDir) {
  return new Promise((resolve, reject) => {
    const python = resolvePythonExecutable();
    const child = spawn(python, ["-m", "corsi.lab.server", "--root", rootDir, "--port", "0"], {
      cwd: repoRoot,
      stdio: ["ignore", "pipe", "pipe"],
      env: { ...process.env, PYTHONUNBUFFERED: "1" },
    });
    let output = "";
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) {
        return;
      }
      settled = true;
      stopChildProcess(child).finally(() => {
        reject(new Error(`Timed out waiting for RSI Lab server startup. Output:\n${output}`));
      });
    }, 15000);

    const onData = (chunk) => {
      output += chunk.toString("utf8");
      const match = output.match(/RSI Lab:\s*(http:\/\/127\.0\.0\.1:\d+)/);
      if (match && !settled) {
        settled = true;
        clearTimeout(timer);
        resolve({ child, baseUrl: match[1] });
      }
    };
    child.stdout.on("data", onData);
    child.stderr.on("data", onData);
    child.on("error", (err) => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimeout(timer);
      reject(err);
    });
    child.on("exit", (code, signal) => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimeout(timer);
      reject(new Error(`RSI Lab server exited early (code=${code}, signal=${signal}). Output:\n${output}`));
    });
  });
}

async function stopChildProcess(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) {
    return;
  }
  await new Promise((resolve) => {
    const forceTimer = setTimeout(() => {
      try {
        child.kill("SIGKILL");
      } catch {
        /* Process may already have exited. */
      }
    }, 4000);
    child.once("exit", () => {
      clearTimeout(forceTimer);
      resolve();
    });
    try {
      child.kill("SIGTERM");
    } catch {
      clearTimeout(forceTimer);
      resolve();
    }
  });
}

function startHostFixtureServer(htmlFactory) {
  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
      res.end(htmlFactory(req.url || "/"));
    });
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ server, hostUrl: `http://127.0.0.1:${addr.port}` });
    });
  });
}

function closeHttpServer(server) {
  if (!server) {
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    server.close(() => resolve());
    server.closeAllConnections?.();
  });
}

function buildMinimalTankReplay() {
  const row = ".....";
  const map = [row, row, row, row, row];
  const tanks = [0, 1, 2, 3].map((seat) => ({
    seat,
    x: seat + 0.5,
    y: 1.5,
    hull: 0,
    turret: 0,
    hp: 3,
    lives: 3,
    kills: 0,
    stars: 0,
    score: 0,
    alive: true,
    skill: null,
    fault: false,
    effects: {},
  }));
  return {
    complete: true,
    rules_version: "local-tank-v1",
    seed: 42,
    reason: "time_limit",
    duration_ticks: 10,
    roster: [{ id: "hunter" }, { id: "collector" }, { id: "guardian" }, { id: "tactician" }],
    standings: {
      hunter: { rank: 1 },
      collector: { rank: 2 },
      guardian: { rank: 3 },
      tactician: { rank: 4 },
    },
    events: [],
    frames: [{ tick: 0, map, pickups: [], bombs: [], shells: [], tanks }],
  };
}

function attachErrorCollectors(page, { ignoreApiOrigin403 = false } = {}) {
  const pageErrors = [];
  const consoleErrors = [];
  page.on("pageerror", (error) => {
    pageErrors.push(error.message || String(error));
  });
  page.on("console", (msg) => {
    if (msg.type() !== "error") {
      return;
    }
    const text = msg.text();
    const loc = msg.location()?.url || "";
    if (ignoreApiOrigin403 && loc.startsWith(`${baseUrl}/api/`) && /ORIGIN_INVALID|status of 403/.test(text)) {
      return;
    }
    consoleErrors.push(`${text}${loc ? ` (${loc})` : ""}`);
  });
  return { pageErrors, consoleErrors };
}

let tmpWorkspace = "";
let labServer = null;
let baseUrl = "";
let browser = null;

before(async () => {
  const executablePath = resolveChromeExecutable();
  tmpWorkspace = fs.mkdtempSync(path.join(os.tmpdir(), "corsi-lab-smoke-"));
  const started = await startLabServer(tmpWorkspace);
  labServer = started.child;
  baseUrl = started.baseUrl;
  browser = await chromium.launch({
    executablePath,
    headless: true,
  });
});

after(async () => {
  try {
    if (browser) {
      await browser.close();
    }
  } finally {
    try {
      await stopChildProcess(labServer);
    } finally {
      if (tmpWorkspace) {
        fs.rmSync(tmpWorkspace, { recursive: true, force: true });
      }
    }
  }
});

test("cold boot serves all core assets with 200 and keeps app globals clean", async () => {
  for (const assetPath of CORE_ASSETS) {
    const response = await fetch(`${baseUrl}${assetPath}`);
    assert.equal(response.status, 200, `Expected HTTP 200 for ${assetPath}, got ${response.status}`);
    assert.ok((await response.arrayBuffer()).byteLength > 0, `Empty asset: ${assetPath}`);
  }

  const context = await browser.newContext();
  const page = await context.newPage();
  const { pageErrors, consoleErrors } = attachErrorCollectors(page);
  try {
    await page.goto(`${baseUrl}/`, { waitUntil: "networkidle" });
    await page.waitForFunction(() => Boolean(window.rsiLabApp && window.rsiModelSettings), { timeout: 10000 });

    const state = await page.evaluate(() => ({
      hash: window.location.hash,
      theme: document.documentElement.dataset.theme || "",
      agentVisible: Boolean(document.querySelector('[data-page="agent"]')?.hidden === false),
      beeHidden: Boolean(document.getElementById("experimentBee")?.hidden),
      hasRsiLabApp: Boolean(window.rsiLabApp),
      hasRsiModelSettings: Boolean(window.rsiModelSettings),
      leakedApi: Object.hasOwn(window, "api"),
      leakedRenderRuns: Object.hasOwn(window, "renderRuns"),
    }));
    assert.equal(state.hasRsiLabApp, true);
    assert.equal(state.hasRsiModelSettings, true);
    assert.equal(state.leakedApi, false, "window.api must not leak in production");
    assert.equal(state.leakedRenderRuns, false, "window.renderRuns must not leak in production");
    assert.equal(state.agentVisible, true, "Default route / must render Agent Home");
    assert.equal(state.theme, "light", "Default Agent Home must boot in light theme");
    assert.equal(state.beeHidden, true, "#experimentBee must stay hidden on #/agent");
    assert.deepEqual(pageErrors, [], `Unexpected pageerror(s): ${pageErrors.join("; ")}`);
    assert.deepEqual(consoleErrors, [], `Unexpected console.error(s): ${consoleErrors.join("; ")}`);
  } finally {
    await context.close();
  }
});

test("standalone #/new shows #experimentBee and opens unified assistant dialog", async () => {
  const context = await browser.newContext();
  const page = await context.newPage();
  const { pageErrors, consoleErrors } = attachErrorCollectors(page);
  try {
    await page.goto(`${baseUrl}/#/new`, { waitUntil: "networkidle" });
    await page.waitForSelector('[data-page="new"]:not([hidden])', { timeout: 10000 });
    await page.waitForFunction(() => document.getElementById("experimentBee")?.hidden === false, { timeout: 10000 });

    await page.click("#experimentBee");
    await page.waitForFunction(() => Boolean(document.getElementById("experimentAssistant")?.open), {
      timeout: 5000,
    });

    const dialogState = await page.evaluate(() => ({
      openHomeHref: document.getElementById("assistantOpenHome")?.getAttribute("href") || "",
      hasConversation: Boolean(document.getElementById("assistantConversation")),
      hasMessages: Boolean(document.getElementById("assistantMessages")),
    }));
    assert.match(dialogState.openHomeHref, /^#\/agent(\/[a-f0-9]{32})?$/);
    assert.equal(dialogState.hasConversation, true, "Expected #assistantConversation inside #experimentAssistant");
    assert.equal(dialogState.hasMessages, true, "Expected #assistantMessages inside #experimentAssistant");
    assert.deepEqual(pageErrors, [], `Unexpected pageerror(s): ${pageErrors.join("; ")}`);
    assert.deepEqual(consoleErrors, [], `Unexpected console.error(s): ${consoleErrors.join("; ")}`);
  } finally {
    await context.close();
  }
});

test("editing a reviewed plan preserves the selected operator until reset", async () => {
  const page = await browser.newPage();
  try {
    await page.addInitScript(() => {
      globalThis.__RSI_LAB_TEST__ = true;
    });
    await page.goto(`${baseUrl}/#/new`, { waitUntil: "networkidle" });
    const result = await page.evaluate(() => {
      const { state, applyAssistantPlan } = window.rsiLabApp;
      const base = { path: "preview.yaml", benchmark: "searchqa", operators: { optimize: "original" } };
      state.catalog = {
        experiments: [base],
        scale_defaults: { max_attempts: 100 },
        method_templates: [],
        stages: [{ stage: "optimize", label: "优化" }],
        operators: [{ stage: "optimize", name: "reviewed", registered: true }],
      };
      applyAssistantPlan({
        form: {
          base: base.path,
          name: "sample",
          optimization_object: "harness",
          max_attempts: 100,
          operators: { optimize: "reviewed" },
          connection_revision: state.modelConfig?.revision,
          harness_revision: state.harnesses?.revision,
        },
        summary: { num_epochs: 1, counts: { train: 6, val: 3, test: 3 } },
        preview: "name: sample",
      });
      const selected = document.querySelector("#operatorFields select").value;
      const input = document.getElementById("tokenLimit");
      input.value = "50000";
      input.dispatchEvent(new Event("input", { bubbles: true }));
      const edited = window.experimentPayload();
      document.getElementById("resetOperators").click();
      return { selected, edited, reset: window.experimentPayload() };
    });
    assert.equal(result.selected, "reviewed");
    assert.equal(result.edited.token_limit, 50000);
    assert.deepEqual(result.edited.operators, { optimize: "reviewed" });
    assert.deepEqual(result.reset.operators, {});
    assert.equal(result.reset.num_epochs, 1);
  } finally {
    await page.close();
  }
});

test("route switching toggles [data-page] visibility without JS errors", async () => {
  const context = await browser.newContext();
  const page = await context.newPage();
  const { pageErrors, consoleErrors } = attachErrorCollectors(page);
  try {
    await page.goto(`${baseUrl}/#/runs`, { waitUntil: "networkidle" });
    await page.waitForFunction(() => Boolean(window.rsiLabApp), { timeout: 10000 });

    const expectedRoutes = [
      { hash: "#/runs", page: "runs" },
      { hash: "#/new", page: "new" },
      { hash: "#/settings", page: "settings" },
      { hash: "#/agent", page: "agent" },
    ];
    for (const route of expectedRoutes) {
      await page.evaluate((nextHash) => {
        window.location.hash = nextHash;
      }, route.hash);
      await page.waitForFunction(
        (targetPage) => {
          const node = document.querySelector(`[data-page="${targetPage}"]`);
          return Boolean(node && node.hidden === false);
        },
        route.page,
        { timeout: 10000 },
      );
      const visibility = await page.evaluate(() => {
        const nodes = [...document.querySelectorAll("[data-page]")];
        return Object.fromEntries(nodes.map((node) => [node.dataset.page, !node.hidden]));
      });
      assert.equal(visibility[route.page], true, `Expected [data-page="${route.page}"] visible for ${route.hash}`);
      for (const [name, isVisible] of Object.entries(visibility)) {
        if (name !== route.page) {
          assert.equal(isVisible, false, `Expected [data-page="${name}"] hidden on ${route.hash}`);
        }
      }
    }
    const shell = page.locator("#agentPage .shell");
    await shell.waitFor({ state: "visible" });
    const original = await shell.elementHandle();
    const reloads = [];
    page.on("request", (request) => {
      if (new URL(request.url()).pathname === "/agent-view.css") reloads.push(request.url());
    });
    for (const target of ["runs", "new", "settings"]) {
      await page.click(`[data-nav="${target}"]`);
      await page.locator(`[data-page="${target}"]:not([hidden])`).waitFor();
      await page.click("#agentLink");
      await shell.waitFor({ state: "visible" });
      assert.ok(await original.isVisible(), "Agent navigation should reuse the styled shadow root");
    }
    assert.deepEqual(reloads, []);
    assert.deepEqual(pageErrors, [], `Unexpected pageerror(s): ${pageErrors.join("; ")}`);
    assert.deepEqual(consoleErrors, [], `Unexpected console.error(s): ${consoleErrors.join("; ")}`);
  } finally {
    await context.close();
  }
});

test("theme toggle flips data-theme and updates computed --bg and --ink tokens", async () => {
  const context = await browser.newContext();
  const page = await context.newPage();
  const { pageErrors, consoleErrors } = attachErrorCollectors(page);
  try {
    await page.goto(`${baseUrl}/#/runs`, { waitUntil: "networkidle" });
    await page.waitForSelector("#themeToggle", { timeout: 10000 });

    const beforeTheme = await page.evaluate(() => {
      const style = getComputedStyle(document.documentElement);
      return {
        theme: document.documentElement.dataset.theme || "",
        bg: style.getPropertyValue("--bg").trim(),
        ink: style.getPropertyValue("--ink").trim(),
      };
    });
    assert.ok(beforeTheme.bg.length > 0, "Expected computed --bg token before toggle");
    assert.ok(beforeTheme.ink.length > 0, "Expected computed --ink token before toggle");

    await page.click("#themeToggle");
    await page.waitForFunction((prev) => (document.documentElement.dataset.theme || "") !== prev, beforeTheme.theme, {
      timeout: 5000,
    });

    const afterTheme = await page.evaluate(() => {
      const style = getComputedStyle(document.documentElement);
      return {
        theme: document.documentElement.dataset.theme || "",
        bg: style.getPropertyValue("--bg").trim(),
        ink: style.getPropertyValue("--ink").trim(),
      };
    });
    assert.notEqual(afterTheme.theme, beforeTheme.theme);
    assert.notEqual(afterTheme.bg, beforeTheme.bg, "Expected --bg to change when toggling theme");
    assert.notEqual(afterTheme.ink, beforeTheme.ink, "Expected --ink to change when toggling theme");
    assert.deepEqual(pageErrors, [], `Unexpected pageerror(s): ${pageErrors.join("; ")}`);
    assert.deepEqual(consoleErrors, [], `Unexpected console.error(s): ${consoleErrors.join("; ")}`);
  } finally {
    await context.close();
  }
});

test("WorkSwarm Origin: null sandbox iframe loads classic IIFE bundles without CORS or SecurityError", async () => {
  const fixture = await startHostFixtureServer(
    () =>
      `<!doctype html><meta charset="utf-8"><title>sandbox-host</title>` +
      `<iframe id="sandboxed" sandbox="allow-scripts" src="${baseUrl}/index.html"></iframe>`,
  );
  const context = await browser.newContext();
  const page = await context.newPage();
  const { pageErrors, consoleErrors } = attachErrorCollectors(page, { ignoreApiOrigin403: true });
  try {
    await page.goto(fixture.hostUrl, { waitUntil: "domcontentloaded" });
    const frameHandle = await page.waitForSelector("#sandboxed", { timeout: 10000 });
    const frame = await frameHandle.contentFrame();
    assert.ok(frame, "Expected contentFrame for sandboxed iframe");

    await frame.waitForFunction(
      () => Boolean(window.rsiLabApp && window.rsiModelSettings && document.getElementById("startupStatus")),
      null,
      { timeout: 10000 },
    );
    await frame.evaluate(() => {
      // Simulate WorkSwarm host-bridge delivering plugin.rsi_lab.meta capabilities
      // over WebSocket RPC (standalone server.py sends no ACAO header for Origin: null).
      if (window.rsiLabHost) {
        window.rsiLabHost.capabilities = { assistant: true, dataset_agent: true };
      }
      window.location.hash = "#/new";
      window.dispatchEvent(new Event("rsi-lab-ready"));
      window.dispatchEvent(new Event("hashchange"));
    });
    await frame.waitForFunction(
      () => {
        const panel = document.querySelector('[data-page="new"]');
        const bee = document.getElementById("experimentBee");
        return Boolean(panel && bee && bee.hidden === false);
      },
      null,
      { timeout: 10000 },
    );
    const state = await frame.evaluate(() => ({
      origin: window.origin,
      hasRsiLabApp: Boolean(window.rsiLabApp),
      hasRsiModelSettings: Boolean(window.rsiModelSettings),
      hasStartupStatus: Boolean(document.getElementById("startupStatus")),
      beeHidden: Boolean(document.getElementById("experimentBee")?.hidden),
    }));
    assert.equal(state.origin, "null");
    assert.equal(state.hasRsiLabApp, true);
    assert.equal(state.hasRsiModelSettings, true);
    assert.equal(state.hasStartupStatus, true);
    assert.equal(state.beeHidden, false, "#experimentBee must be visible on #/new inside Origin: null sandbox");

    const fatalConsole = consoleErrors.filter((msg) => {
      // Standalone server.py intentionally sends no ACAO headers for Origin: null on /api/* and /fonts/*.
      if (/Access to (fetch|font) at 'http:\/\/127\.0\.0\.1:\d+\/(api|fonts)\//.test(msg)) {
        return false;
      }
      if (/Failed to load resource: net::ERR_FAILED \(http:\/\/127\.0\.0\.1:\d+\/(api|fonts)\//.test(msg)) {
        return false;
      }
      return true;
    });
    assert.deepEqual(pageErrors, [], `Unexpected pageerror(s) in sandbox: ${pageErrors.join("; ")}`);
    assert.deepEqual(fatalConsole, [], `Unexpected sandbox console error(s): ${fatalConsole.join("; ")}`);
  } finally {
    await context.close();
    await closeHttpServer(fixture.server);
  }
});

test("reverting the JiuwenSwarm directory restores the save and connect conditions", async () => {
  const page = await browser.newPage();
  try {
    await page.goto(`${baseUrl}/#/settings`, { waitUntil: "networkidle" });
    for (const connected of [true, false]) {
      await page.evaluate((connected) => {
        const host = document.getElementById("modelSettingsPage");
        const item = {
          id: "jiuwenswarm",
          roles: ["planner"],
          ready: ["planner"],
          connected,
          planner_environment: "/original",
        };
        window.rsiModelSettings.mount(host, {
          tab: "harness",
          harnesses: { items: [item] },
          config: { profiles: [{ id: "p1", name: "Example", model: "sample" }] },
        });
      }, connected);
      const host = page.locator("#modelSettingsPage");
      if (!connected) await host.getByText("展开支持目录并接入").click();
      const card = host.locator('[data-harness-id="jiuwenswarm"]');
      const directory = card.locator('input[id^="msSwarmDirectory"]');
      const save = card.locator("[data-save-harness]");
      assert.equal(await save.isDisabled(), connected);
      if (connected) await card.locator("select").selectOption("p1");
      assert.equal(await save.isEnabled(), true);
      await directory.fill("/changed");
      assert.equal(await save.isDisabled(), true);
      assert.equal(await host.locator(".ms-alert").isVisible(), true);
      await directory.fill("/original");
      assert.equal(await save.isEnabled(), true);
      assert.equal(await host.locator(".ms-alert").isVisible(), false);
    }
  } finally {
    await page.close();
  }
});

test("settings route mounts .ms-root inside #modelSettingsPage", async () => {
  const context = await browser.newContext();
  const page = await context.newPage();
  const { pageErrors, consoleErrors } = attachErrorCollectors(page);
  try {
    await page.goto(`${baseUrl}/#/settings`, { waitUntil: "networkidle" });
    await page.waitForSelector("#modelSettingsPage .ms-root", { timeout: 10000 });
    const mounted = await page.evaluate(() => {
      const container = document.getElementById("modelSettingsPage");
      return Boolean(container && !container.hidden && container.querySelector(".ms-root"));
    });
    assert.equal(mounted, true);
    assert.deepEqual(pageErrors, [], `Unexpected pageerror(s): ${pageErrors.join("; ")}`);
    assert.deepEqual(consoleErrors, [], `Unexpected console.error(s): ${consoleErrors.join("; ")}`);
  } finally {
    await context.close();
  }
});

test("tank game replay performs sandbox MessageChannel handshake and renders replay", async () => {
  const fixture = await startHostFixtureServer(
    () =>
      `<!doctype html><meta charset="utf-8"><title>game-host</title>` +
      `<iframe id="gameFrame" sandbox="allow-scripts" src="${baseUrl}/games/tank.html"></iframe>`,
  );
  const context = await browser.newContext();
  const page = await context.newPage();
  const { pageErrors, consoleErrors } = attachErrorCollectors(page);
  try {
    await page.goto(fixture.hostUrl, { waitUntil: "domcontentloaded" });
    const frameHandle = await page.waitForSelector("#gameFrame", { timeout: 10000 });
    const frame = await frameHandle.contentFrame();
    assert.ok(frame, "Expected contentFrame for game iframe");
    await frame.waitForSelector("#arena", { state: "attached", timeout: 10000 });
    await frame.waitForSelector('script[src="player.js"]', { state: "attached", timeout: 10000 });

    const handshake = await page.evaluate(
      (replay) =>
        new Promise((resolve, reject) => {
          const iframe = document.getElementById("gameFrame");
          const channel = new MessageChannel();
          const timer = setTimeout(() => reject(new Error("Game handshake timed out")), 10000);
          channel.port1.onmessage = (event) => {
            const msg = event.data || {};
            if (msg.type === "connected") {
              channel.port1.postMessage({ type: "replay", game_id: "tank", replay });
              return;
            }
            if (msg.type === "ready") {
              clearTimeout(timer);
              resolve({ ok: true });
              return;
            }
            if (msg.type === "error") {
              clearTimeout(timer);
              reject(new Error(`Game player reported error: ${msg.message}`));
            }
          };
          channel.port1.start();
          iframe.contentWindow.postMessage({ type: "corsi-game-connect" }, "*", [channel.port2]);
        }),
      buildMinimalTankReplay(),
    );
    assert.deepEqual(handshake, { ok: true });

    const rendered = await frame.evaluate(() => ({
      seed: document.getElementById("seed")?.textContent || "",
      mapSize: document.getElementById("map-size")?.textContent || "",
      statusText: document.getElementById("status")?.textContent || "",
      statusError: document.getElementById("status")?.classList?.contains("error") || false,
    }));
    assert.equal(rendered.seed, "42");
    assert.equal(rendered.mapSize, "5 × 5");
    assert.match(rendered.statusText, /完整对局/);
    assert.equal(rendered.statusError, false);

    const componentError = await frame.evaluate(() => document.getElementById("component-error")?.textContent || "");
    assert.equal(componentError, "");
    assert.deepEqual(pageErrors, [], `Unexpected pageerror(s): ${pageErrors.join("; ")}`);
    assert.deepEqual(consoleErrors, [], `Unexpected console.error(s): ${consoleErrors.join("; ")}`);
  } finally {
    await context.close();
    await closeHttpServer(fixture.server);
  }
});
