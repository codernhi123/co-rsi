// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Application entry point: imports all feature modules, wires events, and boots the Lab UI.

import * as client from "./api/client.js";
import * as charts from "./charts/charts.js";
import { hooks, registerHooks } from "./hooks.js";
import * as analytics from "./pages/analytics.js";
import * as gallery from "./pages/gallery.js";
import * as newExperiment from "./pages/new-experiment.js";
import * as paper from "./pages/paper.js";
import * as recovery from "./pages/recovery.js";
import * as runDetail from "./pages/run-detail.js";
import * as runs from "./pages/runs.js";
import * as router from "./router/router.js";
import * as store from "./state/store.js";
import * as dom from "./ui/dom.js";
import * as format from "./utils/format.js";
import * as wiring from "./wiring.js";

const { $ } = dom;
const { labStorage, state } = store;

const TEST_HOOK_BRIDGES = [
  "animateRoute",
  "api",
  "applyMethod",
  "connect",
  "defaultExperimentName",
  "loadDetail",
  "post",
  "renderAgentBackends",
  "renderAttempts",
  "renderCalls",
  "renderDetailScore",
  "renderEvaluations",
  "renderExperimentSelectors",
  "renderHealth",
  "renderLogOptions",
  "renderRuns",
  "renderTicker",
  "renderTimeline",
  "showRoute",
  "startTimers",
  "syncSettingsToForm",
  "toast",
  "updateCard",
];

function showStartupError(title, error) {
  $("startupErrorTitle").textContent = title;
  $("startupErrorMessage").textContent = error?.message || "请检查 Lab 服务是否在运行。";
  $("startupError").hidden = false;
}

async function initialWorkspaceRoot() {
  if (!window.rsiLabHost) {
    // Retry the same host adapter. The embedded plugin must keep its own transport.
    const bridge = document.createElement("script");
    bridge.src = "./host-bridge.js?retry=1";
    await new Promise((resolve) => {
      bridge.onload = resolve;
      bridge.onerror = resolve;
      document.head.appendChild(bridge);
    });
    if (!window.rsiLabHost) {
      throw new Error("连接脚本加载失败，请检查 Lab 服务或浏览器是否拦截了 host-bridge.js。");
    }
  }
  const fromUrl = new URLSearchParams(location.search).get("root");
  if (fromUrl && (window.rsiLabHost.runtime === "standalone" || !hooks.currentRoute().gallery)) {
    // The Gateway publishes assistant capabilities only on its metadata channel.
    const host = window.rsiLabHost;
    if (host.runtime !== "standalone" && !host.capabilities) await host.defaultRoot();
    return fromUrl;
  }
  try {
    const configured = await window.rsiLabHost.defaultRoot();
    const frontend = window.rsiLabHost.frontendRoot;
    if (frontend && !fromUrl && !hooks.currentRoute().jobId) {
      const url = new URL(location.href);
      url.searchParams.set("root", frontend);
      router.safeReplaceState(url);
      return frontend;
    }
    return configured || fromUrl || labStorage.getItem("rsiLabRoot") || "";
  } catch (error) {
    const stored = labStorage.getItem("rsiLabRoot");
    if (stored) {
      return stored;
    }
    throw error;
  }
}

registerHooks({ showStartupError, initialWorkspaceRoot });

function installTestGlobals() {
  const overridable = new Set(TEST_HOOK_BRIDGES);
  for (const name of TEST_HOOK_BRIDGES) {
    Object.defineProperty(globalThis, name, {
      configurable: true,
      enumerable: true,
      get() {
        return hooks[name];
      },
      set(value) {
        hooks[name] = value;
      },
    });
  }

  for (const [name, getter, setter] of [
    ["selectedScoreSplit", charts.getSelectedScoreSplit, charts.setSelectedScoreSplit],
    ["selectedGroupAgent", charts.getSelectedGroupAgent, charts.setSelectedGroupAgent],
    ["checkpointSource", recovery.getCheckpointSource, recovery.setCheckpointSource],
    ["checkpointPlan", recovery.getCheckpointPlan, recovery.setCheckpointPlan],
  ]) {
    overridable.add(name);
    Object.defineProperty(globalThis, name, {
      configurable: true,
      enumerable: true,
      get: getter,
      set: setter,
    });
  }

  const modules = [
    store,
    dom,
    format,
    client,
    charts,
    gallery,
    router,
    newExperiment,
    runs,
    runDetail,
    recovery,
    analytics,
    paper,
    wiring,
  ];
  for (const mod of modules) {
    for (const [key, value] of Object.entries(mod)) {
      if (overridable.has(key) || key === "hooks") {
        continue;
      }
      if (!Object.hasOwn(globalThis, key)) {
        globalThis[key] = value;
      }
    }
  }
  globalThis.showStartupError = showStartupError;
  globalThis.initialWorkspaceRoot = initialWorkspaceRoot;
}

if (globalThis.__RSI_LAB_TEST__ === true) {
  installTestGlobals();
}

window.__rsiLab = state; // debugging handle (read-only by convention)
window.rsiLabApp = {
  $,
  get state() {
    return state;
  },
  get labStorage() {
    return labStorage;
  },
  api: (...args) => hooks.api(...args),
  post: (...args) => hooks.post(...args),
  toast: (...args) => hooks.toast(...args),
  connect: (...args) => hooks.connect(...args),
  currentRoute: (...args) => hooks.currentRoute(...args),
  assistantEnabled: (...args) => hooks.assistantEnabled(...args),
  applyAssistantPlan: newExperiment.applyAssistantPlan,
  assistantJobKey: (...args) => hooks.assistantJobKey(...args),
  runRoute: (...args) => hooks.runRoute(...args),
  updateRunContext: (...args) => hooks.updateRunContext(...args),
  guideRecovery: (...args) => hooks.guideRecovery(...args),
  needsRecoveryGuide: (...args) => hooks.needsRecoveryGuide(...args),
  showRoute: (...args) => hooks.showRoute(...args),
  EVENT_NAMES: runDetail.EVENT_NAMES,
  eventSummary: runDetail.eventSummary,
  finalEvaluation: runDetail.finalEvaluation,
  completeReport: runDetail.completeReport,
  hasQuestionProgress: runDetail.hasQuestionProgress,
  STAGES: store.STAGES,
  STAGE_NAMES: runDetail.STAGE_NAMES,
  STATUS: store.STATUS,
  activeEvaluations: runDetail.activeEvaluations,
  attemptOutcome: runDetail.attemptOutcome,
  currentRound: runDetail.currentRound,
  evaluationLabel: runDetail.evaluationLabel,
  evaluationOnly: runDetail.evaluationOnly,
  evaluationQuantity: runDetail.evaluationQuantity,
  fmtMetrics: format.fmtMetrics,
  fmtTime: format.fmtTime,
  fmtTimeFull: format.fmtTimeFull,
  fmtTokens: format.fmtTokens,
  formatMetric: format.formatMetric,
  metricDefinitionForValue: format.metricDefinitionForValue,
  pipelineStages: runDetail.pipelineStages,
  retainedSnapshot: runDetail.retainedSnapshot,
  tokenSummary: format.tokenSummary,
  versionScores: runDetail.versionScores,
};

wiring.initWiring();

$("startupRetry").addEventListener("click", () => location.reload());
$("gameReplayReload").addEventListener("click", () => hooks.loadGameReplay(true));

(async function boot() {
  try {
    const root = await initialWorkspaceRoot();
    router.renderWorkspaceMenu(root, window.rsiLabHost?.registeredWorkspaces);
    if (hooks.assistantEnabled() && !labStorage.getItem("rsiLabTheme")) {
      document.documentElement.dataset.theme = "light";
    }
    window.dispatchEvent?.(new Event("rsi-lab-ready"));
    $("rootInput").value = root;
    await hooks.showRoute();
    if (!root) {
      $("workspaceMenu").open = true;
    }
    if (root) {
      await hooks.connect({ startup: true });
    } else if (hooks.currentRoute().gallery) {
      hooks.showGalleryNotice("请先在顶部填写 CO-RSI 项目目录，再连接 Lab。", "retry");
    }
  } catch (error) {
    if (window.rsiLabHost && hooks.currentRoute().gallery) {
      hooks.showGalleryNotice("无法读取工作区，请在顶部填写项目目录并重新连接。", "retry");
      $("experimentConfig").hidden = false;
    } else {
      showStartupError("无法打开工作区", error);
    }
  } finally {
    document.body.classList.remove("booting");
    hooks.animateRoute(document.querySelector("[data-page]:not([hidden])"));
  }
})();
