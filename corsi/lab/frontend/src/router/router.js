// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Workspace bootstrap connection, hash routing, run context header, and model settings mount.

import { api, post } from "../api/client.js";
import { hooks, registerHooks } from "../hooks.js";
import { labStorage, state } from "../state/store.js";
import { $, animateRoute, toast } from "../ui/dom.js";

// Keep shared helpers imported for explicit module dependency tracking while dispatching via hooks.
void api;
void post;
void toast;
void animateRoute;

export function safeReplaceState(url) {
  try {
    history.replaceState(null, "", url);
  } catch {
    // Some sandboxed iframe hosts restrict history mutations.
  }
}

export function renderWorkspaceMenu(root, workspaces) {
  const menu = $("workspaceMenu");
  if (!menu) return;
  const list = Array.isArray(workspaces) ? workspaces : window.rsiLabHost?.registeredWorkspaces || [];
  const label = $("workspaceLabel");
  if (label) {
    const active = list.find((item) => item.workspace_root === root);
    label.textContent = active?.name || (root ? root.split(/[\\/]/).filter(Boolean).pop() : "工作区") || "工作区";
  }
  const container = $("workspaceList");
  if (container) {
    container.hidden = list.length === 0;
    if (list.length) {
      const names = list.map((item) => item.name);
      container.replaceChildren(
        ...list.map((item) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "btn ghost small workspace-option";
          btn.dataset.workspaceRoot = item.workspace_root;
          btn.setAttribute("aria-current", String(item.workspace_root === root));
          const display = names.indexOf(item.name) === names.lastIndexOf(item.name) ? item.name : item.workspace_root;
          btn.textContent = display;
          btn.title = item.workspace_root;
          return btn;
        }),
      );
    } else {
      container.replaceChildren();
    }
  }
  if (window.rsiLabHost?.runtime === "standalone") {
    menu.hidden = Boolean(root) && list.length === 0 && !window.rsiLabHost.frontendRoot;
  }
}

export async function connect({ startup = false } = {}) {
  const root = $("rootInput").value.trim();
  if (!root) {
    hooks.toast("请填写 CO-RSI 项目根目录", "bad");
    return;
  }
  const changingRoot = state.root && state.root !== root;
  if (changingRoot) {
    if (!closeModelSettings()) {
      return;
    }
    state.modelConfig = null;
    state.harnesses = null;
    state.lastRouteHash = "";
    state.lastViewedRun = null;
    state.detailViewRun = null;
    updateRunContext(null);
    window.rsiAgent?.leave();
    state.gallery = null;
    state.galleryDirty = false;
    state.yamlSource = null;
    state.workspaceRequest = Symbol(root);
    state.routeRequest = null;
    state.catalog = null;
    state.runs = [];
    state.runProjects = [];
    state.unavailableProjects = [];
    state.compareRoot = "";
    state.overview = null;
    state.runSummaries = null;
    state.runsError = "";
    state.runsSummaryPending = false;
    state.compareMode = false;
    hooks.resetRunFilters();
    state.runsLoading = null;
    state.overviewLoading = null;
    state.legacyOverview = false;
    state.detail = null;
    state.detailRequest = null;
    state.selected = null;
    state.comparePicked.clear();
    document.querySelectorAll("[data-page]").forEach((item) => {
      item.hidden = true;
    });
    $("detailBody").hidden = true;
    hooks.updateLabRows($("runList"), "");
    state.runsLoaded = false;
    $("overviewWarning").hidden = true;
    $("runsWarning").hidden = true;
    $("refreshBtn").ariaBusy = "false";
    $("runCount").textContent = "";
    hooks.renderCompareSelection();
    hooks.renderTicker();
  }
  state.root = root;
  labStorage.setItem("rsiLabRoot", root);
  try {
    if (startup) {
      $("startupStatus").textContent = "读取平台配置…";
    }
    const payload = await hooks.api(`/api/bootstrap?root=${encodeURIComponent(root)}&light=1`);
    if (state.root !== root) {
      return;
    }
    const resolvedRoot = payload.platform_root || root;
    state.root = resolvedRoot;
    $("rootInput").value = resolvedRoot;
    labStorage.setItem("rsiLabRoot", resolvedRoot);
    if (Array.isArray(payload.registered_workspaces) && window.rsiLabHost) {
      window.rsiLabHost.registeredWorkspaces = payload.registered_workspaces;
    }
    renderWorkspaceMenu(resolvedRoot, payload.registered_workspaces);
    if (changingRoot && payload.platform_root) {
      // A manual switch in the header must not reopen the old workspace or its thread on reload.
      const url = new URL(location.href);
      url.searchParams.set("root", resolvedRoot);
      const route = currentRoute();
      if (route.page === "agent") url.hash = "#/agent";
      if (route.page === "detail" || route.page === "compare") url.hash = "#/runs";
      safeReplaceState(url);
    }
    state.catalog = payload;
    if (payload.frontend_root) window.rsiLabHost.frontendRoot = payload.frontend_root;

    state.settings = payload.settings || {};
    state.modelConfig = payload.model_config;
    state.harnesses = payload.harnesses;
    if (payload.capabilities) {
      window.rsiLabHost.capabilities = payload.capabilities;
    }
    state.health = payload.health || {};
    const keepDraft = state.galleryDirty && currentRoute().gallery;
    if (!keepDraft) {
      hooks.renderAgentBackends(payload.agent_backends);
      hooks.syncSettingsToForm(payload);
      state.templateImage = null;
    }
    const refreshParam = startup ? "" : "&refresh=1";
    const catalogReady = hooks
      .api(`/api/bootstrap?root=${encodeURIComponent(resolvedRoot)}${refreshParam}`)
      .then(async (catalog) => {
        if (state.root !== resolvedRoot || state.catalogReady !== catalogReady) {
          return null;
        }
        state.catalog = catalog;
        state.health = catalog.health || {};
        await hooks.refreshTemplateHistory();
        if (state.root !== resolvedRoot || state.catalogReady !== catalogReady) {
          return null;
        }
        hooks.renderHealth(state.health, catalog);
        if (!keepDraft) {
          state.gallery = null;
          hooks.renderExperimentSelectors();
          hooks.defaultExperimentName();
        }
        return catalog;
      })
      .catch((error) => {
        if (state.root === resolvedRoot && state.catalogReady === catalogReady) {
          hooks.toast(error.message, "bad");
        }
        return null;
      });
    state.catalogReady = catalogReady;
    if (startup) {
      $("startupProgress").value = 1;
    }
    if (startup) {
      // The route already has its own loader. Leave navigation available while it fetches.
      void hooks.showRoute().catch((error) => hooks.toast(error.message, "bad"));
    } else {
      await hooks.showRoute();
    }
    if (startup) {
      $("startupProgress").value = 2;
    }
    $("workspaceMenu").open = false;
    hooks.startTimers();
    if (!startup && (await catalogReady)) {
      hooks.toast("已连接平台目录", "ok");
    }
  } catch (error) {
    if (state.root === root) {
      $("workspaceMenu").open = true;
      if (startup && !state.catalog) {
        hooks.showStartupError("无法连接工作区", error);
      }
    }
    if (state.root === root && currentRoute().gallery) {
      hooks.showGalleryNotice("连接 Lab 失败，请检查平台目录并重新连接。", "retry");
      $("experimentConfig").hidden = false;
    }
    hooks.toast(error.message, "bad");
  }
}

export function assistantEnabled() {
  const host = window.rsiLabHost;
  return Boolean(host && host.capabilities?.assistant === true);
}

export function assistantJobKey(root) {
  return `rsiLabExperimentAssistant:${root}`;
}

export function currentRoute() {
  const hash = location.hash;
  // Keep #/ (including old bookmarks) and the embedded plugin on the workbench.
  const agent = /^#\/agent(?:\/([a-f0-9]{32}))?$/.exec(hash);
  if (assistantEnabled() && (agent || !hash)) {
    return { page: "agent", jobId: agent?.[1] };
  }
  const settings = /^#\/settings(?:\/(harness|models|roles))?$/.exec(hash);
  if (settings) {
    return { page: "settings", tab: settings[1] || "models" };
  }
  if (hash === "#/new") {
    return { page: "new" };
  }
  if (hash.startsWith("#/new?")) {
    const query = new URLSearchParams(hash.slice("#/new?".length));
    const gallery = { caseId: query.get("case"), variant: query.get("variant") };
    return {
      page: "new",
      gallery: [...query].length === 2 && hooks.galleryPreset(gallery) ? gallery : { invalid: true },
    };
  }
  if (hash === "#/new/dataset") {
    return { page: "dataset" };
  }
  if (hash === "#/runs") {
    return { page: "runs" };
  }
  if (hash.startsWith("#/compare?")) {
    const names = [...new Set(new URLSearchParams(hash.slice("#/compare?".length)).getAll("run"))];
    return { page: "compare", names };
  }
  const discussion = hash.startsWith("#/agent/discuss/");
  const runAgent = assistantEnabled() && (discussion || hash.startsWith("#/agent/run/"));
  if (runAgent || hash.startsWith("#/runs/")) {
    try {
      const name = decodeURIComponent(
        hash.slice(discussion ? "#/agent/discuss/".length : runAgent ? "#/agent/run/".length : "#/runs/".length),
      );
      if (/^[a-z0-9][a-z0-9._-]*(?:\/[a-z0-9][a-z0-9._-]*)?$/i.test(name)) {
        return runAgent ? { page: "agent", runName: name, discussion } : { page: "detail", name };
      }
    } catch {
      return { page: "runs" };
    }
  }
  return { page: "runs" };
}

// Change the document root before resolving a project-local experiment name.
export function workspaceRoute(hash, root) {
  if (!root || root === state.root) return hash;
  const url = new URL(location.href);
  url.searchParams.set("root", root);
  url.hash = hash;
  return url.href;
}

export function runRoute(name) {
  return `#/runs/${encodeURIComponent(name)}`;
}

export function agentRouteForRun(name) {
  return name ? `#/agent/run/${encodeURIComponent(name)}` : "#/agent";
}

export function closeModelSettings(saved = false) {
  if (!state.modelEditor) {
    return true;
  }
  if (!saved && state.modelEditor.isDirty() && !window.confirm("放弃尚未保存的模型和角色设置？")) {
    return false;
  }
  state.modelEditor.destroy();
  state.modelEditor = null;
  return true;
}

export function openModelSettings() {
  if (state.modelEditor) {
    return;
  }
  const root = state.root;
  const back = state.lastRouteHash || (assistantEnabled() ? "#/agent" : "#/lab");
  const editor = window.rsiModelSettings?.mount($("modelSettingsPage"), {
    config: state.modelConfig,
    tab: currentRoute().tab,
    onTab(tab) {
      const hash = tab === "models" ? "#/settings" : `#/settings/${tab}`;
      if (location.hash !== hash) {
        safeReplaceState(hash);
      }
    },
    harnesses: state.harnesses,
    runtimes: window.rsiLabHost?.capabilities?.planners?.runtimes || [],
    async onHarness(change) {
      if (root !== state.root) {
        throw new Error("工作区已切换，请重新打开环境配置。");
      }
      const result = await hooks.post("/api/harnesses", { ...change, root });
      if (root !== state.root) {
        throw new Error("请重新打开环境配置。");
      }
      const before = state.harnesses;
      state.harnesses = result.harnesses;
      if (result.capabilities && window.rsiLabHost) {
        window.rsiLabHost.capabilities = result.capabilities;
      }
      const available = (h) => h.items.filter((row) => row.connected).map((row) => [row.id, row.ready]);
      if (JSON.stringify(available(before)) === JSON.stringify(available(result.harnesses))) {
        return result.harnesses;
      }
      const previous = $("agentBackend").value;
      hooks.renderAgentBackends(state.catalog.agent_backends);
      if (previous && hooks.harnessReady(previous, "worker")) {
        $("agentBackend").value = previous;
      }
      hooks.updateAgentHint();
      if (!state.catalog.catalog_pending) {
        hooks.renderExperimentSelectors();
      }
      if (state.page === "agent") {
        window.rsiAgent?.enter?.(root, currentRoute().jobId, true, currentRoute().runName);
      }
      return result.harnesses;
    },
    async onSave(config) {
      if (root !== state.root) {
        throw new Error("工作区已切换，请重新打开模型设置。");
      }
      const result = await hooks.post("/api/settings", { root, model_config: config });
      if (root !== state.root || state.modelEditor !== editor) {
        return;
      }
      state.modelConfig = result.model_config;
      state.settings = result.settings;
      state.catalog.model_env = result.model_env;
      hooks.renderModelEnv(result.model_env);
      hooks.renderHealth(state.health || {}, state.catalog);
      closeModelSettings(true);
      location.hash = back;
      hooks.toast("环境配置已保存", "ok");
    },
    onCancel() {
      if (closeModelSettings()) {
        location.hash = back;
      }
    },
  });
  state.modelEditor = editor;
}

export function runLabel(value) {
  return window.rsiAgent?.benchmarkLabel?.(value) || value || "";
}

// Both views belong to the same run. The switch never resolves via the last planning job.
export function updateRunContext(name, scenario) {
  $("experimentContext").hidden = !name;
  if (!name) {
    return;
  }
  const label = runLabel(scenario);
  $("contextTitle").textContent = label || name;
  $("contextId").textContent = label ? name : "";
  $("contextId").title = name;
  $("contextTitle").title = label || name;
  $("viewSwitch").hidden = !assistantEnabled();
  $("conversationLink").href = agentRouteForRun(name);
  $("agentLink").href = agentRouteForRun(name);
  $("experimentLink").href = runRoute(name);
  for (const [id, page] of [
    ["conversationLink", "agent"],
    ["experimentLink", "detail"],
  ]) {
    if (state.page === page) {
      $(id).setAttribute("aria-current", "page");
    } else {
      $(id).removeAttribute("aria-current");
    }
  }
}

export async function showRoute() {
  if (!window.rsiLabHost) {
    return;
  }
  if (state.catalog) {
    $("startupError").hidden = true;
  }
  const { page, name, names, jobId, gallery, runName } = currentRoute();
  if (page !== "settings") {
    if (!closeModelSettings()) {
      safeReplaceState("#/settings");
      return;
    }
    state.lastRouteHash = location.hash || (page === "agent" ? "#/agent" : "#/lab");
  }
  $("agentLink").hidden = !assistantEnabled();
  if (state.page === "agent") {
    state.lastViewedRun = window.rsiAgent?.activeRun?.(state.root);
  }
  if (page === "detail") {
    state.lastViewedRun = name;
  }
  $("agentLink").href = agentRouteForRun(page === "detail" ? name : page === "agent" ? runName : state.lastViewedRun);
  if (page !== "agent") {
    // Keep the shadow root and its stylesheet mounted until the workspace changes.
    window.rsiAgent?.leave(true);
  }
  const request = Symbol(page);
  state.routeRequest = request;
  state.page = page;
  $("workspaceMenu").open = false;
  $("listOptions").open = false;
  updateRunContext(page === "detail" ? name : page === "agent" ? runName : null);
  if ((page !== "new" || gallery) && $("yamlDialog").open) {
    $("yamlDialog").close();
  }
  const loader = $("routeLoading");
  const panel = document.querySelector(`[data-page="${page}"]`);
  document.querySelectorAll("[data-page]").forEach((item) => {
    item.hidden = true;
  });
  loader.hidden = !state.catalog;
  if (page === "runs" && state.runsLoaded) {
    hooks.renderRuns();
    panel.hidden = false;
    loader.hidden = true;
  }
  document.querySelectorAll("[data-nav]").forEach((link) => {
    const activeNav = page === "detail" || page === "compare" ? "runs" : page === "dataset" ? "new" : page;
    if (link.dataset.nav === activeNav) {
      link.setAttribute("aria-current", "page");
    } else {
      link.removeAttribute("aria-current");
    }
  });
  if (page !== "detail") {
    hooks.resetGameReplay();
    state.detailRequest = null;
    state.detailRefresh = false;
    state.selected = null;
    state.detail = null;
    state.logName = null;
  }
  window.scrollTo(0, 0);
  try {
    if (page === "agent") {
      try {
        if (!window.rsiAgent?.enter) {
          throw new Error("Agent 脚本未加载，请重新加载页面。");
        }
        window.rsiAgent.enter(state.root, jobId, Boolean(state.catalog), runName);
        $("startupError").hidden = true;
      } catch (error) {
        hooks.showStartupError("无法打开 Agent 对话", error);
      }
      return;
    }
    if (!state.catalog) {
      if (gallery) {
        hooks.showGalleryNotice("正在连接 Lab 并读取本机模板…", "loading");
      }
      return;
    }
    if (page === "settings") {
      return openModelSettings();
    }
    if ((page === "new" || page === "dataset") && state.catalogReady) {
      const catalog = await state.catalogReady;
      if (state.routeRequest !== request) {
        return;
      }
      if (!catalog) {
        if (gallery || state.galleryBlocked) {
          hooks.showGalleryNotice("无法读取实验模板，请检查平台目录并重新连接。", "retry");
        }
        return;
      }
    }
    if (page === "new") {
      hooks.applyGalleryRoute(gallery);
      if (state.galleryBlocked) {
        return;
      }
      hooks.updateYamlStatus();
      await hooks.loadImages();
    }
    if (page === "dataset") {
      await hooks.refreshDatasetJob();
    }
    if (page === "runs") {
      void hooks.loadOverview();
      await hooks.loadRuns();
    }
    if (page === "detail") {
      await hooks.selectRun(name);
    }
    if (page === "compare") {
      await hooks.loadComparison(names, request);
    }
  } finally {
    if (state.routeRequest === request) {
      state.routeRequest = null;
      loader.hidden = true;
      panel.hidden = false;
      hooks.animateRoute(panel);
    }
  }
}

registerHooks({
  connect,
  assistantEnabled,
  assistantJobKey,
  currentRoute,
  workspaceRoute,
  runRoute,
  agentRouteForRun,
  closeModelSettings,
  openModelSettings,
  runLabel,
  updateRunContext,
  showRoute,
});
