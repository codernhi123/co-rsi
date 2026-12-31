// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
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
  "/assistant-markdown.css",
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

function startLabServer(rootDir, multiple = false) {
  return new Promise((resolve, reject) => {
    const python = resolvePythonExecutable();
    const args = multiple
      ? ["-c", "import os, sys; from corsi.lab.server import main; os.chdir(sys.argv.pop(1)); main()", rootDir]
      : ["-m", "corsi.lab.server", "--root", rootDir];
    const child = spawn(python, [...args, "--port", "0"], {
      cwd: repoRoot,
      stdio: ["ignore", "pipe", "pipe"],
      env: { ...process.env, CORSI_HOME: path.join(rootDir, ".corsi"), PYTHONUNBUFFERED: "1" },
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

test("Agent restores the conversation and requires confirmation for a proposed stop", async () => {
  const page = await browser.newPage();
  const id = "d".repeat(32);
  const name = "assistant-" + id.slice(0, 16);
  const stops = [];
  try {
    await page.route("**/api/experiment-assistant?*", (route) =>
      route.fulfill({
        json: {
          success: true,
          id,
          status: "started",
          revision: 3,
          run_name: name,
          can_chat: true,
          action_proposal: {
            proposal_id: "1".repeat(32),
            thread_id: id,
            action: "run_stop",
            status: "pending",
            experiment_id: name,
            config_sha256: "a".repeat(64),
          },
          planner_runtime: "liteagent",
          history: [{ role: "assistant", text: "已提出停止建议，请确认。" }],
        },
      }),
    );
    await page.route("**/api/run?*", (route) =>
      route.fulfill({ json: { success: true, name, status: "running", phase: { label: "评估中" } } }),
    );
    await page.route("**/api/assistant/proposals/*/approve", (route) => {
      stops.push(route.request().postDataJSON().id);
      return route.fulfill({ json: { success: true, id, status: "started", revision: 3, run_name: name } });
    });
    await page.goto(`${baseUrl}/#/agent/${id}`, { waitUntil: "networkidle" });
    const card = page.locator("#agentPage .pending-continue-card").filter({ hasText: "Agent 提议" });
    const confirm = card.getByRole("button", { name: "停止实验" });
    await confirm.waitFor({ timeout: 5000 });
    assert.equal((await page.getByPlaceholder("继续追问实验进展、结果或失败原因…").count()) > 0, true);
    assert.match(await card.innerText(), /停止后可能无法恢复/);
    assert.deepEqual(stops, []);
    await confirm.click();
    await card.waitFor({ state: "hidden", timeout: 5000 });
    assert.deepEqual(stops, [id]);
  } finally {
    await page.close();
  }
});

test("resuming before the first question requires a bound proposal and fresh billing consent", async () => {
  const page = await browser.newPage();
  const name = "control-first";
  const id = "b".repeat(32);
  const uid = "f".repeat(32);
  const calls = [];
  const job = {
    success: true,
    id,
    status: "started",
    run_name: name,
    revision: 1,
    experiment_uid: uid,
    control_only: true,
    can_chat: true,
  };
  const card = {
    proposal_id: "2".repeat(32),
    thread_id: id,
    action: "run_resume",
    status: "pending",
    requires_host_auth_ack: true,
    experiment_id: name,
    config_sha256: "a".repeat(64),
  };
  try {
    await page.route("**/api/run?*", (route) =>
      route.fulfill({
        json: {
          success: true,
          name,
          experiment_uid: uid,
          status: "failed",
          resume_available: true,
          phase: { label: "评估" },
        },
      }),
    );
    await page.route("**/api/assistant/proposals", (route) => {
      calls.push(route.request().postDataJSON());
      return route.fulfill({ json: { ...job, action_proposal: card } });
    });
    await page.route("**/api/assistant/proposals/*/approve", (route) => {
      calls.push(route.request().postDataJSON());
      return route.fulfill({ json: job });
    });
    await page.goto(`${baseUrl}/#/agent/discuss/${name}`, { waitUntil: "networkidle" });
    await page.getByRole("button", { name: "恢复运行" }).click({ timeout: 5000 });
    const proposal = page.locator("#agentPage .pending-continue-card").filter({ hasText: "Agent 提议" });
    const confirm = proposal.getByRole("button", { name: "恢复实验" });
    await confirm.waitFor({ timeout: 5000 });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].run_name, name);
    assert.equal(calls[0].experiment_uid, uid);
    assert.equal(calls[0].action, "resume");
    assert.equal(await confirm.isDisabled(), true);
    await proposal.getByRole("checkbox").check({ timeout: 5000 });
    await confirm.click({ timeout: 5000 });
    await proposal.waitFor({ state: "hidden", timeout: 5000 });
    assert.equal(calls.length, 2);
    assert.equal(calls[1].id, id);
    assert.equal(calls[1].host_auth_ack, true);
  } finally {
    await page.close();
  }
});

test("MCP reviews identify the external source and direct edits back to the IDE", async () => {
  const page = await browser.newPage();
  const id = "c".repeat(32);
  try {
    await page.route("**/api/experiment-assistant?*", (route) =>
      route.fulfill({
        json: {
          success: true,
          id,
          origin: "mcp",
          status: "review",
          revision: 1,
          preview: "name: demo",
          summary: { dataset: "SearchQA" },
          action_proposal: { thread_id: id, proposal_id: "9".repeat(32), status: "pending", action: "run_start" },
        },
      }),
    );
    await page.goto(`${baseUrl}/#/agent/${id}`, { waitUntil: "networkidle" });
    const panel = page.locator("#agentPage");
    await panel.getByText(/外部 MCP 提议/).waitFor({ timeout: 5000 });
    assert.equal(await panel.locator("form.composer").isVisible(), false);
    assert.equal(await panel.getByText(/请在 IDE 中修改源配置/).isVisible(), true);
    assert.equal(await panel.getByRole("button", { name: "暂不执行" }).isEnabled(), true);
  } finally {
    await page.close();
  }
});

test("external billing acknowledgement is required again after a new proposal", async () => {
  const page = await browser.newPage();
  const id = "e".repeat(32);
  const card = {
    thread_id: id,
    proposal_id: "a".repeat(32),
    status: "pending",
    action: "run_start",
    requires_host_auth_ack: true,
    config_sha256: "1".repeat(64),
    plan_summary: { dataset: "SearchQA" },
  };
  const review = {
    success: true,
    id,
    status: "review",
    revision: 1,
    preview: "name: draft",
    changed_lines: [1],
    action_proposal: card,
    can_undo: true,
    summary: { dataset: "SearchQA" },
    message: "已生成草稿",
  };
  const decisions = [];
  try {
    await page.route("**/api/experiment-assistant?*", (route) => route.fulfill({ json: review }));
    await page.route("**/api/assistant/drafts/undo", (route) => {
      review.revision++;
      card.proposal_id = "b".repeat(32);
      review.preview = "name: previous";
      review.can_undo = false;
      return route.fulfill({ json: review });
    });
    await page.route("**/api/assistant/proposals/*/approve", (route) => {
      decisions.push({ url: route.request().url(), body: route.request().postDataJSON() });
      return route.fulfill({ json: { ...review, action_proposal: { ...card, status: "executed" } } });
    });
    await page.goto(`${baseUrl}/#/agent/${id}`, { waitUntil: "networkidle" });
    const panel = page.locator("#agentPage");
    const approve = panel.getByRole("button", { name: "启动实验", exact: true });
    const shortcut = panel.getByRole("button", { name: "确认调用真实模型并运行" });
    const ack = panel.getByRole("checkbox", { name: /宿主机登录态/ });
    await ack.waitFor({ timeout: 5000 });
    assert.equal(await approve.isDisabled(), true);
    assert.equal(await shortcut.isDisabled(), true);
    assert.equal(await panel.locator(".yaml-code mark").textContent(), "name: draft");
    await ack.check();
    assert.equal(await approve.isEnabled(), true);
    await panel.getByRole("button", { name: "撤回上一版本" }).click();
    await panel
      .locator(".yaml-code mark")
      .filter({ hasText: "previous" })
      .waitFor({ state: "attached", timeout: 5000 });
    assert.equal(await ack.isChecked(), false);
    assert.equal(await shortcut.isDisabled(), true);
    assert.deepEqual(decisions, []);
    await ack.check();
    await approve.click();
    await ack.waitFor({ state: "hidden", timeout: 5000 });
    assert.equal(decisions.length, 1);
    assert.ok(decisions[0].url.endsWith(`/${card.proposal_id}/approve`));
    assert.equal(decisions[0].body.host_auth_ack, true);
  } finally {
    await page.close();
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

test("deployed WorkSwarm sandbox opens another project's chat and rejects a card over RPC", {
  timeout: 30000,
}, async () => {
  const root = path.join(tmpWorkspace, "gateway");
  const child = spawn(resolvePythonExecutable(), ["-I", path.join(__dirname, "plugin_gateway.py"), root], {
    stdio: ["pipe", "pipe", "inherit"],
  });
  const replies = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  const host = await startHostFixtureServer(
    () =>
      `<iframe id="lab" sandbox="allow-scripts" width="1160" height="760" src="${baseUrl}/plugin/index.html#/agent"></iframe>`,
  );
  const page = await browser.newPage();
  const { pageErrors } = attachErrorCollectors(page);
  const calls = [];
  try {
    assert.equal((await replies.next()).value, "ready");
    await page.route(`${baseUrl}/plugin/**`, (route) => {
      const asset = new URL(route.request().url()).pathname.slice("/plugin/".length);
      return route.fulfill({ path: path.join(root, "plugin/frontend/dist", asset) });
    });
    await page.routeWebSocket("**/ws", (ws) => {
      ws.onMessage(async (message) => {
        const frame = JSON.parse(message);
        if (frame.method === "plugin.rsi_lab.http") calls.push(frame.params);
        child.stdin.write(message + "\n");
        const { value } = await replies.next();
        if (value) ws.send(value);
      });
    });
    await page.goto(host.hostUrl);
    const frame = page.frameLocator("#lab");
    assert.equal(await frame.locator(".workspace-picker").count(), 0);
    const history = frame.getByRole("button", { name: "对话历史", exact: true });
    await history.click({ timeout: 7000 });
    const recent = frame.locator(".thread-drawer section").last();
    await recent.getByRole("button", { name: /^查看评测进度/ }).click({ timeout: 5000 });
    const card = frame.locator("#agentPage .pending-continue-card").filter({ hasText: "Agent 提议" });
    await card.getByRole("button", { name: "暂不执行" }).click({ timeout: 6000 });
    await frame.getByText("已取消，未执行此操作。").waitFor({ timeout: 4000 });
    const active = page.frames().find((item) => item.url().includes("/plugin/index.html"));
    assert.equal(await active.evaluate(() => window.origin), "null");
    const fonts = await active.evaluate(async () => {
      const families = ["Space Grotesk", "JetBrains Mono"];
      return Promise.all(
        families.map(async (family) => {
          const faces = await document.fonts.load(`14px "${family}"`, "Lab");
          return faces.length > 0 && faces.every((face) => face.status === "loaded");
        }),
      );
    });
    assert.deepEqual(fonts, [true, true]);
    assert.equal(new URL(active.url()).searchParams.get("root"), fs.realpathSync(path.join(root, "a")));
    assert.ok(calls.some(({ path, query }) => path === "/api/experiment-assistant" && query.after_seq === "0"));
    assert.deepEqual(
      calls.filter((item) => item.method === "POST").map((item) => item.body.id),
      ["a".repeat(32)],
    );
    assert.deepEqual(pageErrors, []);
  } finally {
    await page.close();
    await closeHttpServer(host.server);
    await stopChildProcess(child);
  }
});

test("deployed WorkSwarm sandbox switches workspace in topbar without SecurityError", {
  timeout: 30000,
}, async () => {
  const root = path.join(tmpWorkspace, "gateway-switch");
  const child = spawn(resolvePythonExecutable(), ["-I", path.join(__dirname, "plugin_gateway.py"), root], {
    stdio: ["pipe", "pipe", "inherit"],
  });
  const replies = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  const host = await startHostFixtureServer(
    () =>
      `<iframe id="lab" sandbox="allow-scripts" width="1160" height="760" src="${baseUrl}/plugin/index.html#/agent"></iframe>`,
  );
  const page = await browser.newPage();
  const { pageErrors } = attachErrorCollectors(page);
  try {
    assert.equal((await replies.next()).value, "ready");
    await page.route(`${baseUrl}/plugin/**`, (route) => {
      const asset = new URL(route.request().url()).pathname.slice("/plugin/".length);
      return route.fulfill({ path: path.join(root, "plugin/frontend/dist", asset) });
    });
    await page.routeWebSocket("**/ws", (ws) => {
      ws.onMessage(async (message) => {
        child.stdin.write(message + "\n");
        const { value } = await replies.next();
        if (value) ws.send(value);
      });
    });
    await page.goto(host.hostUrl);
    const frame = page.frameLocator("#lab");
    await frame.locator("#workspaceMenu > summary").click({ timeout: 7000 });
    const targetRoot = path.join(root, "a");
    await frame.locator("#rootInput").fill(targetRoot);
    await frame.locator("#rootBtn").click();
    await frame.locator("#workspaceMenu").waitFor({ state: "attached", timeout: 5000 });
    const active = page.frames().find((item) => item.url().includes("/plugin/index.html"));
    await active.waitForFunction((expected) => window.rsiLabApp?.state?.root === expected, targetRoot, {
      timeout: 7000,
    });
    assert.equal(await active.evaluate(() => window.origin), "null");
    assert.equal(await active.evaluate(() => document.getElementById("rootInput").value), targetRoot);
    assert.deepEqual(pageErrors, []);
  } finally {
    await page.close();
    await closeHttpServer(host.server);
    await stopChildProcess(child);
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

test("JiuwenSwarm managed install confirms the fixed destination and enrolls all three roles", async () => {
  const page = await browser.newPage();
  try {
    await page.goto(`${baseUrl}/#/settings`, { waitUntil: "networkidle" });
    await page.evaluate(() => {
      const item = {
        id: "jiuwenswarm",
        roles: ["planner", "target", "worker"],
        ready: [],
        connected: false,
        planner_environment: "",
      };
      window.rsiModelSettings.mount(document.getElementById("modelSettingsPage"), {
        tab: "harness",
        harnesses: { revision: "v1", items: [item] },
        onHarness(change) {
          window.installRequest = change;
          return new Promise((resolve) => {
            window.finishInstall = () =>
              resolve({
                revision: "v2",
                items: [{ ...item, connected: true, ready: item.roles, planner_environment: "/managed" }],
              });
          });
        },
      });
    });
    const host = page.locator("#modelSettingsPage");
    await host.getByText("展开支持目录并接入").click();
    const card = host.locator('[data-harness-id="jiuwenswarm"]');
    await card.locator("input").fill("/custom");
    const install = card.getByRole("button", { name: "一键安装并接入" });
    page.once("dialog", (dialog) => dialog.dismiss());
    await install.click();
    assert.equal(await page.evaluate(() => window.installRequest), undefined);
    page.once("dialog", (dialog) => dialog.accept());
    await install.click();
    await card.locator("progress").waitFor();
    assert.deepEqual(await page.evaluate(() => window.installRequest), {
      action: "install",
      id: "jiuwenswarm",
      confirm: true,
      revision: "v1",
      profile: "",
    });
    await page.evaluate(() => window.finishInstall());
    await card.getByText("已接入 · 全角色就绪").waitFor();
    assert.equal(await card.locator(".ms-role-chip.is-ready").count(), 3);
    assert.equal(await card.locator("input").inputValue(), "/managed");
  } finally {
    await page.close();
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

test("Agent streams formatted replies while run progress and controls remain available", async () => {
  const page = await browser.newPage();
  const id = "e".repeat(32);
  const name = "assistant-" + id.slice(0, 16);
  const job = { success: true, id, revision: 4, status: "planning", can_cancel: true, run_name: name };
  const requests = [];
  let reads = 0;
  try {
    await page.addInitScript(() => {
      window.EventSource = class extends EventTarget {
        constructor() {
          super();
          window.replyStream = this;
        }
        close() {
          this.closed = true;
        }
      };
    });
    await page.route("**/api/experiment-assistant?*", (route) => route.fulfill({ json: job }));
    await page.route("**/api/run?*", (route) => {
      reads++;
      return route.fulfill({ json: { success: true, name, status: "running", phase: { label: "评估中" } } });
    });
    await page.route("**/api/experiment-assistant", (route) => {
      requests.push(route.request().postDataJSON());
      return route.fulfill({
        json: { ...job, status: "started", can_chat: true, can_cancel: false, message: "已停止生成。" },
      });
    });
    await page.goto(`${baseUrl}/#/agent/${id}`, { waitUntil: "networkidle" });
    const push = (seq, text) =>
      page.evaluate(
        (data) => {
          window.replyStream.dispatchEvent(new MessageEvent("state", { data: JSON.stringify(data) }));
        },
        { ...job, stream: { seq, text } },
      );
    const chat = page.locator("#agentPage");
    const cancel = chat.getByRole("button", { name: "停止生成" });
    await cancel.waitFor({ timeout: 5000 });
    await push(1, "当前**正在评估**");
    const body = chat.locator(".msg-body").last();
    assert.equal(await body.locator("strong").textContent({ timeout: 3000 }), "正在评估");
    await push(2, "当前**正在评估**\n- 状态 `running`\n- <img src=x onerror=alert(1)>\n```python\nprint(1)\n```");
    assert.equal(await body.locator("li code").textContent({ timeout: 3000 }), "running");
    assert.equal(await body.locator("li").count(), 2);
    assert.equal(await body.locator("img").count(), 0);
    assert.match(await body.locator("pre").textContent(), /print\(1\)/);
    const header = "| 划分 | 正确率 `correct` | F1 | lite_exact_match | 样本量 |";
    await push(3, header + "\n|---|");
    assert.equal(await body.locator("table").count(), 0);
    await push(
      4,
      [
        header,
        "|---|---:|:---:|---|---|",
        "| val（验证） | **1.0** | 1.0 | 1.0 | 3 |",
        "| test（测试） | 0.3333 | 0.6667 | 0.3333 | 3 |",
        "- 结论",
        "```",
        header,
        "|---|---|---|---|---|",
        "```",
      ].join("\n"),
    );
    const table = body.getByRole("table");
    await table.waitFor({ timeout: 3000 });
    assert.equal(await table.locator("th").count(), 5);
    assert.equal(await table.locator("th code").textContent(), "correct");
    assert.equal(await table.locator("tbody tr").count(), 2);
    assert.equal(await table.locator("td strong").textContent(), "1.0");
    assert.equal(await body.locator("li").innerText(), "结论");
    assert.match(await body.locator("pre").textContent(), /lite_exact_match/);
    assert.ok(await body.evaluate((el) => el.scrollWidth <= el.clientWidth));
    assert.equal(
      await table
        .locator("th")
        .nth(1)
        .evaluate((el) => getComputedStyle(el).textAlign),
      "right",
    );
    assert.equal(await table.evaluate((el) => getComputedStyle(el.parentElement).overflowX), "auto");
    assert.equal(await chat.getByRole("button", { name: "停止运行" }).isEnabled(), true);
    const before = reads;
    await chat.getByRole("button", { name: "刷新进度", exact: true }).first().click({ timeout: 3000 });
    await page.waitForLoadState("networkidle");
    await cancel.click({ timeout: 3000 });
    await chat.getByText("已停止生成。", { exact: true }).first().waitFor({ timeout: 5000 });
    assert.ok(reads > before);
    assert.deepEqual(
      requests.map(({ action, id, revision }) => ({ action, id, revision })),
      [{ action: "cancel", id, revision: 4 }],
    );
    assert.ok(await page.evaluate(() => window.replyStream.closed));
    const home = page.getByRole("button", { name: "返回 Co-RSI 首页" });
    await home.click();
    await chat.locator(".is-home").waitFor({ timeout: 3000 });
    assert.equal(new URL(page.url()).hash, "#/agent");
    const prompt = chat.locator(".composer textarea");
    await prompt.fill("未发送的草稿");
    await home.press("Enter");
    assert.equal(await prompt.inputValue(), "未发送的草稿");
    await page.reload();
    await chat.locator(".is-home").waitFor({ timeout: 5000 });
  } finally {
    await page.close();
  }
});

test("Floating assistant replaces partial Markdown with the final reply and releases the stream", async () => {
  const page = await browser.newPage();
  const job = { success: true, id: "f".repeat(32), revision: 1, status: "planning", can_cancel: true };
  try {
    await page.route("**/api/experiment-assistant", (route) => route.fulfill({ json: job }));
    await page.goto(`${baseUrl}/#/new`, { waitUntil: "networkidle" });
    await page.evaluate(() => {
      window.rsiAssistantStore.openStream = (_root, _id, handlers) => {
        window.replyFrame = handlers.onFrame;
        return {
          close() {
            window.replyFrame = null;
          },
        };
      };
    });
    await page.locator("#experimentBee").click();
    await page.locator("#assistantPrompt").fill("分析一下进展");
    await page.locator("#assistantPlan").click();
    await page.getByRole("button", { name: "停止生成" }).waitFor({ timeout: 5000 });
    await page.evaluate(
      (current) =>
        window.replyFrame(
          {
            ...current,
            stream: { seq: 1, text: "**正在评估**" },
          },
          false,
        ),
      job,
    );
    const answers = page.locator("#assistantMessages .assistant-msg-assistant");
    assert.equal(await answers.locator("strong").innerText({ timeout: 3000 }), "正在评估");
    await page.setViewportSize({ width: 375, height: 780 });
    await page.evaluate(
      (current) =>
        window.replyFrame(
          {
            ...current,
            status: "clarify",
            can_cancel: false,
            history: [
              { role: "user", text: "分析一下进展" },
              {
                role: "assistant",
                text: "已完成 `1/1`\n项目 | 结果\n--- | ---\na\\|b | <img src=x>\n版本 | " + "f".repeat(64),
              },
            ],
          },
          true,
        ),
      job,
    );
    assert.equal(await answers.count(), 1);
    assert.equal(await answers.locator("code").innerText({ timeout: 3000 }), "1/1");
    assert.deepEqual(await answers.locator("tbody tr").first().locator("td").allTextContents(), ["a|b", "<img src=x>"]);
    assert.equal(await answers.locator("img").count(), 0);
    assert.ok(
      await answers.locator("table").evaluate((el) => {
        const wrapper = el.parentElement;
        wrapper.scrollLeft = 40;
        const panel = el.closest(".experiment-assistant-conversation");
        return wrapper.scrollLeft > 0 && panel.scrollWidth <= panel.clientWidth;
      }),
    );
    assert.equal(await page.evaluate(() => window.replyFrame), null);
    assert.equal(await page.locator("#assistantPrompt").isEnabled(), true);
  } finally {
    await page.close();
  }
});

test("Agent uses the same interactive monitor for evaluation and evolution", async () => {
  const page = await browser.newPage();
  const id = "c".repeat(32);
  const name = "assistant-" + id.slice(0, 16);
  const job = { success: true, id, revision: 3, status: "started", run_name: name, can_chat: true };
  const detail = {
    success: true,
    name,
    status: "running",
    optimization_flow: "evaluation",
    config: { target: "example", scenario: "demo", counts: { train: 2, val: 1, test: 1 } },
    phase: { attempts_started: 0 },
    events: [{ kind: "agent_tool_started", tool_kind: "read", message: "<img>" }],
    evaluation_progress: [{ split: "test", question_count: 1, evaluated_questions: 0 }],
  };
  try {
    page.setDefaultTimeout(5000);
    await page.route("**/api/experiment-assistant?*", (route) => route.fulfill({ json: job }));
    await page.route("**/api/run?*", (route) => route.fulfill({ json: detail }));
    await page.goto(`${baseUrl}/#/agent/${id}`, { waitUntil: "networkidle" });
    const agent = page.locator("#agentPage");
    const card = agent.locator(".run-card");
    await card.getByText("0 / 1", { exact: true }).waitFor();
    assert.doesNotMatch(await card.innerText(), /轮次|<img>/);
    assert.match(await card.innerText(), /调用工具 · 读取/);
    assert.equal(await agent.locator(".orbit-step").count(), 3);
    const dialog = agent.locator(".run-monitor");
    await agent.locator('.orbit-step[data-stage="evaluate"]').click();
    await dialog.getByText("已评题数", { exact: true }).waitFor();
    assert.doesNotMatch(await dialog.innerText(), /算子/);
    await page.keyboard.press("Escape");
    await agent.locator(".orbit-port").filter({ hasText: "评测基准" }).click();
    assert.match(await dialog.innerText(), /训练集题数[\s\S]*测试集题数/);
    await page.keyboard.press("Escape");
    await page.setViewportSize({ width: 390, height: 820 });
    await card.getByRole("button", { name: "查看记录" }).click();
    await dialog.getByText("最近事件", { exact: true }).waitFor();
    await page.keyboard.press("Escape");
    detail.optimization_flow = "gepa";
    detail.evaluation_progress = [];
    await agent.getByRole("button", { name: "刷新进度", exact: true }).first().click();
    await agent.locator('.orbit-step[data-stage="gate"]').waitFor();
    assert.equal(await agent.locator(".orbit-step").count(), 6);
    assert.equal(await agent.locator('.orbit-step[data-stage="evaluate"]').count(), 0);
  } finally {
    await page.close();
  }
});

test("Agent history keeps the home composer centered and separates experiments from recent chats", async () => {
  const context = await browser.newContext();
  const page = await context.newPage();
  const { pageErrors } = attachErrorCollectors(page);
  try {
    await page.goto(`${baseUrl}/#/agent`, { waitUntil: "networkidle" });
    const composer = page.locator("#agentPage .composer");
    const before = await composer.boundingBox();
    const toggle = page.getByRole("button", { name: "对话历史", exact: true });
    await toggle.click();
    const drawer = page.getByRole("dialog", { name: "对话历史" });
    await drawer.getByText("最近对话").waitFor();
    assert.equal(await drawer.locator("h3").first().textContent(), "实验");
    assert.equal(await drawer.locator(".thread-create").textContent(), "新建对话");
    assert.equal(await drawer.locator("details").count(), 0);
    assert.equal(await drawer.locator(".thread-add").count(), 0);
    assert.equal(await drawer.locator("section").count(), 2);
    assert.deepEqual(await composer.boundingBox(), before);
    await page.keyboard.press("Escape");
    await drawer.waitFor({ state: "hidden" });
    await page.route("**/api/assistant/threads?*", async (route) => {
      const data = await (await route.fetch()).json();
      data.threads = ["首次实验规划", "分析评测结果", "普通对话"].map((title, i) => ({
        title,
        thread_id: String(i).repeat(32),
        workspace_root: tmpWorkspace,
        bound_experiment_id: i === 2 ? null : "searchqa-trial",
      }));
      await route.fulfill({ json: data });
    });
    await page.setViewportSize({ width: 375, height: 780 });
    await toggle.click();
    await drawer.getByText("最近对话").waitFor();
    assert.equal(await drawer.getByRole("button", { name: /新建对话/ }).count(), 1);
    assert.equal(
      await drawer.locator("details summary").evaluate((el) => el.childNodes[0]?.textContent?.trim()),
      "searchqa-trial",
    );
    assert.equal(await drawer.locator("details summary .project-badge").textContent(), path.basename(tmpWorkspace));
    await drawer.locator("details summary").click();
    assert.equal(await drawer.locator("details .thread-row").count(), 2);
    assert.equal(await drawer.locator("section").last().locator(".thread-row").count(), 3);
    assert.equal(await drawer.locator(".thread-add").count(), 0);
    assert.ok((await drawer.boundingBox()).width <= 375);
    await drawer.locator(".thread-create").click();
    await drawer.waitFor({ state: "hidden" });
    assert.deepEqual(pageErrors, []);
  } finally {
    await context.close();
  }
});

test("registered runs group by project and open a same-name archive under its own root", async () => {
  const project = path.join(tmpWorkspace, "research & tests");
  const official = path.join(project, ".corsi/workspaces/official");
  const fixture = spawnSync(
    resolvePythonExecutable(),
    [
      "-c",
      [
        "from pathlib import Path",
        "from tests.support.rsi_lab import RecordBuilder",
        "import sys",
        "root = Path(sys.argv[1])",
        "for parent in (root / 'local_runs', root / '.corsi/runs'):",
        "    RecordBuilder(parent / 'same/run').call(parent.name)",
        "RecordBuilder(root / 'local_runs/second/run').call('second')",
        "(root / 'local_runs/docs/run').mkdir(parents=True)",
      ].join("\n"),
      project,
    ],
    { cwd: repoRoot, encoding: "utf8" },
  );
  assert.equal(fixture.status, 0, fixture.stderr);
  const started = await startLabServer(project, true);
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  const { pageErrors } = attachErrorCollectors(page);
  try {
    await page.goto(started.baseUrl + "/#/runs");
    const selector = page.getByRole("combobox", { name: "所属项目" });
    const rows = page.locator("#runList .run-row");
    await rows.nth(2).waitFor({ timeout: 15000 });
    assert.equal(await rows.count(), 3);
    assert.equal(await selector.inputValue(), "");
    const local = rows.filter({ hasText: "research & tests" }).filter({ hasText: "same" });
    const other = rows.filter({ hasText: "官方案例" });
    await page.locator("#compareToggle").click();
    await local.click();
    await other.click();
    assert.equal(await other.getAttribute("aria-pressed"), "false");
    assert.equal(await local.getAttribute("aria-pressed"), "true");
    await page.locator("#compareToggle").click();
    await selector.selectOption(fs.realpathSync(official));
    assert.equal(await rows.count(), 1);
    assert.equal(await page.locator("#tickTotal").textContent(), "1");
    await selector.selectOption(fs.realpathSync(project));
    assert.equal(await rows.count(), 2);
    await page.setViewportSize({ width: 375, height: 780 });
    assert.ok(await selector.isVisible());
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.locator("#runReset").click();
    assert.equal(await rows.count(), 3);
    await local.locator("..").locator("summary").click();
    const agent = await local.locator("..").getByText("Agent 对话").getAttribute("href");
    assert.equal(new URL(agent).searchParams.get("root"), fs.realpathSync(project));
    const response = page.waitForResponse((res) => new URL(res.url()).pathname === "/api/run");
    await local.click();
    const detail = await response;
    assert.equal(new URL(detail.url()).searchParams.get("root"), fs.realpathSync(project));
    assert.equal((await detail.json()).calls[0].call_id, "local_runs");
    assert.deepEqual(pageErrors, []);
  } finally {
    await page.close();
    await stopChildProcess(started.child);
  }
});

test("a new chat stays unbound before approval and opens a separate discussion for a saved experiment", async () => {
  const project = path.join(tmpWorkspace, "my-agent");
  const official = path.join(project, ".corsi/workspaces/official");
  fs.mkdirSync(path.join(project, "examples/searchqa"), { recursive: true });
  const recipe = "examples/searchqa/recipe.yaml";
  fs.copyFileSync(path.join(repoRoot, recipe), path.join(project, recipe));
  for (const name of ["corsi-experiment", "corsi-adapter"]) {
    const skill = path.join(".agents/skills", name);
    fs.cpSync(path.join(repoRoot, skill), path.join(project, skill), { recursive: true });
  }
  const started = await startLabServer(project, true);
  const page = await browser.newPage({ viewport: { width: 375, height: 780 } });
  const { pageErrors } = attachErrorCollectors(page);
  try {
    const profile = {
      id: "local",
      name: "Local",
      model: "mock",
      api_key: "dummy-only",
      base_url: "https://example.org",
    };
    await page.goto(started.baseUrl + "/#/agent");
    const unconfigured = page.locator("#agentPage .case-card").filter({ hasText: "SearchQA" }).first();
    await unconfigured.getByText("待配置模型").waitFor({ timeout: 30000 });
    await unconfigured.click();
    await page.getByText("请在「环境配置 → 模型管理」保存默认模型连接。").waitFor({ timeout: 5000 });
    const setup = await page.request.post(started.baseUrl + "/api/settings", {
      data: { model_config: { revision: "", profiles: [profile], default_id: "local", roles: {} } },
    });
    assert.ok(setup.ok());
    await page.goto(started.baseUrl + "/#/new");
    const scenario = page.locator("#benchmarkSelect");
    await scenario.selectOption("werewolf_arena");
    const manualMode = page.locator("#executionMode");
    assert.equal(await manualMode.inputValue(), "os_light");
    await manualMode.selectOption("container");
    assert.equal(await page.locator("#imageInput").inputValue(), "corsi-werewolf-three-backends:local");
    await scenario.selectOption("searchqa");
    assert.ok(await manualMode.isHidden());
    await page.goto(started.baseUrl + "/#/agent");
    const text = page.locator("#agentPage .composer textarea");
    const history = page.locator("#agentPage .thread-toggle");
    const drawer = page.locator(".thread-drawer");
    await text.waitFor();
    assert.equal(await page.locator(".workspace-picker").count(), 0);
    assert.ok(await text.evaluate((el) => el.closest(".composer").scrollWidth <= el.closest(".composer").clientWidth));
    await page.setViewportSize({ width: 1360, height: 820 });
    const card = page.locator("#agentPage .case-card").filter({ hasText: "SearchQA" }).first();
    await card.waitFor({ timeout: 30000 });
    await page.locator("#agentPage .case-more").click();
    const game = page.locator("#agentPage .case-card").filter({ hasText: "狼人杀" });
    await game.click({ timeout: 10000 });
    const mode = page.getByRole("combobox", { name: "运行方式" });
    assert.equal(await mode.inputValue(), "os_light");
    await mode.selectOption("container");
    assert.equal(await mode.inputValue(), "container");
    await page.keyboard.press("Escape");
    await card.click({ timeout: 30000 });
    const guide = page.locator("dialog.case-guide[open]");
    await guide.waitFor({ timeout: 10000 });
    await guide.getByRole("button", { name: "确认并生成方案" }).click();
    const proposal = page.locator("#agentPage .pending-continue-card").filter({ hasText: "Agent 提议" });
    await proposal.waitFor({ timeout: 45000 });
    const threadId = new URL(page.url()).hash.split("/").at(-1);
    assert.match(threadId, /^[0-9a-f]{32}$/);
    await history.click();
    await drawer.getByText("最近对话").waitFor();
    assert.equal(await drawer.locator("details").count(), 0);
    await drawer.getByRole("button", { name: "新建对话", exact: true }).click();
    await page.waitForURL((url) => url.hash === "#/agent");
    assert.equal(await text.inputValue(), "");
    await history.click();
    await drawer.locator("section").last().locator(".thread-row button").first().click();
    await proposal.waitFor({ timeout: 15000 });
    await page.reload();
    await proposal.waitFor({ timeout: 15000 });
    assert.equal(new URL(page.url()).searchParams.get("root"), fs.realpathSync(official));
    assert.equal(new URL(page.url()).hash, "#/agent/" + threadId);
    const data = await (await page.request.get(started.baseUrl + "/api/assistant/threads")).json();
    assert.deepEqual(
      data.threads.map((thread) => thread.bound_experiment_id),
      [null],
    );
    const archive = path.join(project, ".corsi/runs/searchqa-trial");
    fs.mkdirSync(path.join(archive, "input"), { recursive: true });
    fs.writeFileSync(path.join(archive, "input/recipe.yaml"), "benchmark: {name: searchqa}\n");
    fs.writeFileSync(path.join(archive, "result.json"), "{}");
    await history.click();
    await drawer.locator("details summary").filter({ hasText: "searchqa-trial" }).click({ timeout: 10000 });
    await drawer.getByRole("button", { name: "另开对话" }).click();
    await page.waitForURL((url) => url.hash === "#/agent/discuss/searchqa-trial");
    await page.reload();
    await page.locator(".conversation-experiment").filter({ hasText: "searchqa-trial" }).waitFor();
    assert.equal(await proposal.isVisible(), false);
    const id = "e".repeat(32);
    await page.route("**/api/experiment-assistant", async (route) => {
      const body = route.request().postDataJSON();
      assert.equal(body.run_name, "searchqa-trial");
      assert.equal(body.id, undefined);
      assert.equal(body.prompt, "分析这次运行");
      await route.fulfill({
        json: {
          success: true,
          id,
          revision: 1,
          status: "started",
          run_name: body.run_name,
          can_chat: true,
          reply: "分析完成",
        },
      });
    });
    await text.fill("分析这次运行");
    await text.press("Enter");
    await page.waitForURL((url) => url.hash === "#/agent/" + id, { timeout: 8000 });
    await page.locator(".topbar .brand svg").click({ timeout: 3000 });
    await page.locator("#agentPage .is-home .case-card").first().waitFor({ timeout: 15000 });
    assert.equal(new URL(page.url()).hash, "#/agent");
    assert.equal(new URL(page.url()).searchParams.get("root"), fs.realpathSync(official));
    assert.ok(await page.locator("#experimentContext").isHidden());
    await history.click();
    await drawer.locator("details summary").filter({ hasText: "searchqa-trial" }).waitFor({ timeout: 5000 });
    assert.deepEqual(pageErrors, []);
  } finally {
    await page.close();
    await stopChildProcess(started.child);
  }
});
