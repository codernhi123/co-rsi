// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Polling timers, detail tab switching, and DOM event listener wiring.

import { withRoot } from "./api/client.js";
import { hooks, registerHooks } from "./hooks.js";
import { state } from "./state/store.js";
import { $ } from "./ui/dom.js";

export function startTimers() {
  state.timers.forEach((timer) => {
    clearInterval(timer);
  });
  state.timers = [];
  state.timers.push(
    setInterval(() => {
      if (state.page === "dataset" && state.datasetJob?.status === "running") {
        hooks.refreshDatasetJob();
      }
      if (!$("autoRefresh").checked || !state.root || state.routeRequest) {
        return;
      }
      if (state.page === "runs") {
        hooks.loadRuns({ fast: !$("showStopped").checked });
      }
      if (state.page === "detail" && state.selected) {
        hooks.loadDetail(false);
      }
    }, 3000),
  );
  state.timers.push(
    setInterval(() => {
      if (!$("autoRefresh").checked || !state.root || state.routeRequest) {
        return;
      }
      if (state.page === "runs") {
        hooks.loadOverview();
      }
    }, 12000),
  );
}

function markGalleryDraft(advanced) {
  state.galleryDirty = true;
  if (!state.gallery || state.galleryBlocked) {
    return;
  }
  $("confirmRun").checked = false;
  if (advanced) {
    state.galleryCustom = true;
    state.galleryAdvanced = true;
    hooks.renderGalleryMode();
  } else {
    hooks.updateGalleryRunButton();
    hooks.updateGalleryDependencies();
  }
}

export function showDetailTab(name) {
  document.querySelectorAll(".tab").forEach((item) => {
    item.classList.toggle("active", item.dataset.tab === name);
    item.setAttribute("aria-pressed", String(item.dataset.tab === name));
  });
  document.querySelectorAll(".tabpane").forEach((pane) => {
    pane.hidden = pane.id !== `tab-${name}`;
  });
  if (name === "trend" && state.detail) {
    hooks.renderDetailScore(state.detail.evaluations || []);
  }
  if (name === "versions") {
    requestAnimationFrame(hooks.revealReviewedAttempt);
  }
  if (name === "logs" && state.logName) {
    hooks.loadLog();
  }
  if (name === "game") {
    hooks.loadGameReplay();
  } else if (!$("gameReplayFrame").hidden) {
    hooks.resetGameReplay();
    $("tabBtnGame").hidden = !state.detail?.game_replay;
  }
  if (name === "paper") {
    hooks.loadPaper();
  }
}

export function initWiring() {
  hooks.initRecoveryListeners();

  for (const id of ["workspaceMenu", "listOptions"]) {
    const menu = $(id);
    document.addEventListener("click", (event) => {
      if (menu.open && !menu.contains(event.target)) {
        menu.open = false;
      }
    });
    menu.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        menu.open = false;
        menu.querySelector("summary").focus();
      }
    });
  }
  window.addEventListener("hashchange", () => hooks.showRoute());
  $("homeButton").addEventListener("click", () => {
    if (!hooks.assistantEnabled()) {
      location.hash = "#/runs";
    } else if (hooks.closeModelSettings()) {
      window.rsiAgent.goHome(state.root);
    }
  });
  $("rootBtn").addEventListener("click", () => hooks.connect());
  $("workspaceList")?.addEventListener("click", (event) => {
    const option = event.target.closest("[data-workspace-root]");
    if (!option) return;
    $("rootInput").value = option.dataset.workspaceRoot;
    void hooks.connect();
  });
  $("rootInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      hooks.connect();
    }
  });
  $("artifactResume").addEventListener("click", async () => {
    const detail = state.detail;
    if (!detail?.job || !window.confirm("恢复运行会继续调用已配置的模型。确认恢复？")) {
      return;
    }
    try {
      if (detail.job.runner === "cannbench-product") {
        await hooks.post("/api/resume", withRoot({ name: detail.name, dry_run: false, confirm: true }));
      } else if (detail.job.kind === "model") {
        await hooks.post(
          "/api/start",
          withRoot({
            run_name: detail.name,
            experiment: detail.job.experiment,
            dry_run: false,
            confirm: true,
            resume: true,
          }),
        );
      } else {
        await hooks.post(
          "/api/start",
          withRoot({ run_name: detail.name, experiment: detail.job.experiment, dry_run: false, confirm: true }),
        );
      }
      await hooks.loadDetail(true, true);
    } catch (error) {
      hooks.toast(error.message, "bad");
    }
  });
  $("artifactExport").addEventListener("click", async () => {
    const detail = state.detail;
    if (!detail) {
      return;
    }
    try {
      const exported = await hooks.post("/api/artifact/export", withRoot({ name: detail.name }));
      $("artifactExportPath").textContent = exported.path;
      $("artifactExportPath").hidden = false;
      hooks.toast("已导出产物 ZIP", "ok");
    } catch (error) {
      hooks.toast(error.message, "bad");
    }
  });

  for (const event of ["input", "change"]) {
    $("configFields").addEventListener(event, ({ target }) => {
      if (target.closest("#apiBox")) {
        if (state.gallery) {
          $("confirmRun").checked = false;
          hooks.updateGalleryRunButton();
        }
        return;
      }
      if (state.yamlSource?.assistant && target.id !== "expName") {
        const source = state.yamlSource;
        if (source.scopeIdentity !== hooks.scopeIdentity()) {
          state.yamlSource = null;
        } else {
          // Keep reviewed overrides until the user edits the corresponding control.
          delete source.content;
          if (target.closest("#operatorFields") && target.dataset.stage) {
            if (target.value) source.operators[target.dataset.stage] = target.value;
            else delete source.operators[target.dataset.stage];
          }
          if (target.closest("#scopePaths")) delete source.editablePaths;
        }
        hooks.updateYamlStatus();
      }
      markGalleryDraft(Boolean(target.closest(".advanced-only, #cannParallelFields")));
    });
  }
  $("galleryVariant").addEventListener("change", () => {
    location.hash = `#/new?case=${state.gallery.caseId}&variant=${$("galleryVariant").value}`;
  });
  $("galleryAdvanced").addEventListener("click", () => {
    if (state.galleryCustom) {
      return hooks.showGalleryNotice("恢复快速预设将替换当前实验的自定义配置。", "replace");
    }
    state.galleryAdvanced = !state.galleryAdvanced;
    hooks.renderGalleryMode();
  });
  $("galleryRetry").addEventListener("click", () => hooks.connect());
  $("galleryReplace").addEventListener("click", () => {
    hooks.applyGalleryRoute(hooks.currentRoute().gallery, true);
    if (!state.galleryBlocked) {
      void hooks.loadImages();
    }
  });
  $("confirmRun").addEventListener("change", () => hooks.updateGalleryRunButton());
  $("benchmarkSelect").addEventListener("change", () => {
    const scenario = $("benchmarkSelect").value;
    const options = (state.catalog.experiments || []).filter((row) => row.benchmark === scenario && !row.error);
    if (
      options.length &&
      !options.some((row) => (row.optimization_objects || ["harness"]).includes($("optimizationObject").value))
    ) {
      $("optimizationObject").value = (options[0].optimization_objects || ["harness"])[0];
    }
    hooks.renderBaseOptions();
  });
  $("baseSelect").addEventListener("change", () => hooks.applyBaseDefaults(hooks.currentBase()));
  $("harnessBase").addEventListener("change", () => hooks.renderBaseOptions());
  $("optimizationObject").addEventListener("change", () => {
    const object = $("optimizationObject").value;
    const scenario = $("benchmarkSelect");
    const matches = (state.catalog.experiments || []).some(
      (row) => row.benchmark === scenario.value && (row.optimization_objects || ["harness"]).includes(object),
    );
    if (!matches) {
      scenario.value = "";
    }
    hooks.renderBaseOptions();
  });
  $("scopePaths").addEventListener("change", () => hooks.updateYamlStatus());
  $("methodSelect").addEventListener("change", () => hooks.applyMethod());
  $("templateImport").addEventListener("click", () => $("templateFile").click());
  $("templateFile").addEventListener("change", () => hooks.importTemplate($("templateFile").files[0]));
  $("createBtn").addEventListener("click", () => hooks.createOnly());
  $("yamlOpen").addEventListener("click", () => hooks.openYamlEditor());
  $("yamlClose").addEventListener("click", () => $("yamlDialog").close());
  $("yamlValidate").addEventListener("click", () => hooks.validateEditedYaml(false));
  $("yamlApply").addEventListener("click", () => hooks.validateEditedYaml(true));
  $("yamlRestore").addEventListener("click", () => {
    state.yamlSource = null;
    hooks.updateYamlStatus();
    $("yamlDialog").close();
  });
  $("yamlDialog").addEventListener("close", () => {
    state.yamlRequest = null;
    ["yamlValidate", "yamlApply", "yamlRestore"].forEach((id) => {
      $(id).disabled = false;
    });
  });
  $("yamlText").addEventListener("input", () => {
    $("yamlStatus").textContent = "";
  });
  $("runBtn").addEventListener("click", () => hooks.createAndRun());
  $("datasetStart").addEventListener("click", () => hooks.startDatasetJob());
  $("datasetInspect").addEventListener("click", () => hooks.inspectDatasetSource());
  $("datasetCancel").addEventListener("click", () => hooks.cancelDatasetJob());
  $("datasetApply").addEventListener("click", () => hooks.applyDatasetJob());
  $("apiSave").addEventListener("click", () => hooks.saveApiSettings());
  $("configHint").addEventListener("click", (event) => {
    const recheck = event.target.closest("[data-recheck-preflight]");
    if (recheck) {
      void hooks.connect();
      return;
    }
    const trigger = event.target.closest("[data-open-api]");
    if (!trigger) {
      return;
    }
    location.hash = "#/settings";
  });
  $("imageRefresh").addEventListener("click", () => hooks.loadImages(true));
  $("imageInput").addEventListener("input", () => hooks.refreshImageHealth());
  $("imageList").addEventListener("change", () => {
    const picker = $("imageList");
    const input = $("imageInput");
    input.hidden = picker.value !== "__custom__";
    if (input.hidden) {
      input.value = picker.value;
    } else {
      input.focus();
    }
    hooks.refreshImageHealth();
  });
  $("refreshBtn").addEventListener("click", () => {
    void hooks.loadOverview();
    void hooks.loadRuns();
  });
  $("runProject").addEventListener("change", () => hooks.renderRuns());
  $("runFilter").addEventListener("input", () => hooks.renderRuns());
  $("archiveOnly").addEventListener("change", () => hooks.renderRuns());
  $("runOrder").addEventListener("change", () => hooks.renderRuns());
  $("runReset").addEventListener("click", () => {
    hooks.resetRunFilters();
    hooks.renderRuns();
    $("runFilter").focus();
  });
  $("runList").addEventListener("click", (event) => {
    const row = event.target.closest(".run-row");
    if (!row) {
      return;
    }
    if (state.compareMode) {
      hooks.toggleCompareRun(row);
    } else {
      const href = hooks.workspaceRoute(hooks.runRoute(row.dataset.name), row.dataset.root);
      if (href.startsWith("#")) location.hash = href;
      else location.assign(href);
    }
  });
  $("comparePickedList").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-name]");
    if (!button) {
      return;
    }
    const next = button.nextElementSibling || button.previousElementSibling;
    hooks.toggleCompareRun(button);
    const remaining = Array.from($("comparePickedList").querySelectorAll("button"));
    (remaining.find((item) => item.dataset.name === next?.dataset.name) || $("runFilter")).focus({
      preventScroll: true,
    });
  });
  document.querySelectorAll("button[data-run-status]").forEach((button) => {
    button.addEventListener("click", () => {
      state.runStatus = state.runStatus === button.dataset.runStatus ? "all" : button.dataset.runStatus;
      hooks.renderRuns();
    });
  });
  $("showStopped").addEventListener("change", () => hooks.loadRuns({ fast: false }));
  $("stopBtn").addEventListener("click", () => hooks.stopSelected());
  $("checkpointBtn").addEventListener("click", (event) => hooks.openCheckpointDialog(event));
  $("checkpointClose").addEventListener("click", () => $("checkpointDialog").close());
  $("checkpointDialog").addEventListener("close", () => {
    hooks.clearCheckpointSource();
    hooks.resetCheckpointPreview();
  });
  $("checkpointPlan").addEventListener("click", () => hooks.previewCheckpoint());
  $("checkpointCreate").addEventListener("click", () => hooks.createCheckpointBranch());
  for (const id of ["checkpointPoint", "checkpointName", "checkpointOverrides"]) {
    $(id).addEventListener("input", () => hooks.resetCheckpointPreview());
  }
  $("resumeBtn").addEventListener("click", () => hooks.resumeSelected());
  $("deleteBtn").addEventListener("click", () => hooks.openDeleteModal());
  $("confirmCancel").addEventListener("click", () => hooks.closeDeleteModal());
  $("confirmOk").addEventListener("click", () => hooks.confirmDelete());
  $("confirmModal").addEventListener("click", (event) => {
    if (event.target === $("confirmModal")) {
      hooks.closeDeleteModal();
    }
  });
  $("reloadBtn").addEventListener("click", () => {
    if (!state.selected) {
      return;
    }
    state.detailRefresh = true;
    hooks.toast("正在重新读取容器产物…", "warn");
    hooks.loadDetail(true, true);
  });
  $("reloadLogBtn").addEventListener("click", () => {
    state.logOffset = 0;
    state.logTail = "";
    hooks.loadLog();
  });
  $("logSelect").addEventListener("change", () => {
    state.logName = $("logSelect").value;
    state.logOffset = 0;
    state.logTail = "";
    hooks.loadLog();
  });
  $("logLevel").addEventListener("change", () => hooks.renderLog());
  $("logSearch").addEventListener("input", () => hooks.renderLog());
  $("compareToggle").addEventListener("click", () => {
    state.compareMode = !state.compareMode;
    hooks.renderRuns();
  });
  $("compareClear").addEventListener("click", () => {
    state.comparePicked.clear();
    hooks.renderRuns();
  });
  $("compareStart").addEventListener("click", () => hooks.openComparison());
  $("allMetrics").addEventListener("change", () => hooks.renderComparisonTable(state.compare));
  window.matchMedia?.("(max-width: 650px)").addEventListener("change", () => {
    if (state.page === "compare" && !$("compareContent").hidden) {
      hooks.renderComparisonCharts();
    }
  });
  $("compareScope").addEventListener("change", () => hooks.renderComparisonCharts(true));
  $("compareTestMetric").addEventListener("change", () => hooks.renderComparisonCharts());
  $("compareValMetric").addEventListener("change", () => hooks.renderComparisonCharts());

  $("compareFromDetail").addEventListener("click", () => {
    if (!state.selected) {
      return;
    }
    state.compareRoot = state.root;
    state.comparePicked = new Set([state.selected]);
    state.compareMode = true;
    hooks.resetRunFilters();
    location.hash = "#/runs";
  });

  $("versionList").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-attempt]");
    if (!button || !state.detail) {
      return;
    }
    state.reviewAttempt = button.dataset.attempt;
    hooks.renderVersionReview(state.detail);
  });

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      state.detailTab = tab.dataset.tab;
      showDetailTab(state.detailTab);
    });
  });

  $("paperSnapshot").addEventListener("change", () => hooks.selectPaperSnapshot());
  $("paperReloadBtn").addEventListener("click", () => hooks.loadPaper(true));
  $("paperFiles").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-path]");
    if (button && !button.disabled) {
      hooks.selectPaperFile(button.dataset.path);
    }
  });
  document.querySelectorAll('input[name="paperMode"]').forEach((input) => {
    input.addEventListener("change", () => hooks.renderPaperText());
  });
  $("paperCompileBtn").addEventListener("click", () => hooks.loadPaperPdf(true));
  $("paperDownloadBtn").addEventListener("click", () => hooks.downloadPaperPdf());

  for (const [button, split] of [
    ["scoreVal", "val"],
    ["scoreTrain", "train"],
  ]) {
    $(button).addEventListener("click", () => {
      hooks.setSelectedScoreSplit?.(split);
      if (state.detail) {
        hooks.renderDetailScore(state.detail.evaluations || []);
      }
    });
  }

  if (typeof ResizeObserver === "function") {
    const chartScore = $("chartScore");
    if (chartScore) {
      let chartWidth = 0;
      new ResizeObserver(() => {
        const width = chartScore.clientWidth;
        if (width === chartWidth) {
          return;
        }
        chartWidth = width;
        if (!width) {
          return;
        }
        // The SVG itself changes size when redrawn. Wait until layout has settled.
        requestAnimationFrame(() => {
          if (state.page === "detail" && state.detail && chartScore.clientWidth === width) {
            hooks.renderDetailScore(state.detail.evaluations || []);
          }
        });
      }).observe(chartScore);
    }
  }
}

registerHooks({
  startTimers,
  markGalleryDraft,
  showDetailTab,
  initWiring,
});
