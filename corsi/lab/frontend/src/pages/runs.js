// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Runs list loading, filtering, sorting, row rendering, and incremental DOM updates.

import { hooks, registerHooks } from "../hooks.js";
import { state } from "../state/store.js";
import { $, escapeHtml, statusChip } from "../ui/dom.js";
import { fmtTime, fmtTimeFull, fmtTokens } from "../utils/format.js";

function runKey(run) {
  return run.workspace_root ? JSON.stringify([run.workspace_root, run.name]) : run.name;
}

function updateProjects(projects = [], unavailable = []) {
  state.runProjects = projects;
  state.unavailableProjects = unavailable;
  const selector = $("runProject");
  selector.hidden = !projects.length;
  const markup = JSON.stringify(projects);
  if (!projects.length || selector.dataset.options === markup) return;
  const previous = selector.value;
  const names = projects.map((item) => item.name);
  const options = projects.map(({ root, name }) => {
    const label = names.indexOf(name) === names.lastIndexOf(name) ? name : root;
    const option = new Option(label, root);
    option.title = root;
    return option;
  });
  selector.replaceChildren(new Option("全部项目", ""), ...options);
  if (projects.some((item) => item.root === previous)) selector.value = previous;
  selector.dataset.options = markup;
}

export async function loadRuns(options = {}) {
  if (!state.root) {
    return;
  }
  const stopped = !options.fast && $("showStopped").checked ? "1" : "0";
  if (state.runsLoading && stopped === state.runsScope) {
    return state.runsLoading;
  }
  // A scope change supersedes both the initial list and its delayed summary.
  state.runsScope = stopped;
  const request = Symbol();
  state.runsRequest = request;
  $("refreshBtn").ariaBusy = "true";
  const pending = loadRunsInner(request, stopped, options.light ?? state.runs.length === 0);
  state.runsLoading = pending;
  try {
    await pending;
  } finally {
    if (state.runsLoading === pending) {
      state.runsLoading = null;
      $("refreshBtn").ariaBusy = "false";
    }
  }
}

export async function loadRunsInner(request, stopped, light) {
  const root = state.root;
  const workspace = state.workspaceRequest;
  const isCurrent = () => state.root === root && state.workspaceRequest === workspace && state.runsRequest === request;
  try {
    const scope =
      window.rsiLabHost?.runtime === "standalone" && window.rsiLabHost.frontendRoot ? "&scope=registered" : "";
    const payload = await hooks.api(
      `/api/runs?root=${encodeURIComponent(root)}&stopped=${stopped}${light ? "&light=1" : "&summary=1"}${scope}`,
    );
    if (!isCurrent()) {
      return;
    }
    updateProjects(payload.projects, payload.unavailable);
    state.runs = payload.runs || [];
    state.runsLoaded = true;
    state.runsError = "";
    state.runsSummaryPending = Boolean(payload.summary_pending);
    hooks.renderRuns();
    // An older running Gateway may serve new static files before its next restart.
    if (!light && state.runs.length > 5 && !state.runs.some((row) => row.summary) && !state.legacyOverview) {
      state.legacyOverview = true;
      await state.overviewLoading;
      if (isCurrent() && state.page === "runs") {
        void hooks.loadOverview();
      }
    }
    if (light && state.runsSummaryPending) {
      setTimeout(() => {
        if (isCurrent() && state.page === "runs") {
          void hooks.loadRuns({ fast: stopped === "0", light: false });
        }
      }, 0);
    }
  } catch (error) {
    if (!isCurrent()) {
      return;
    }
    state.runsError = error.message || "查询失败";
    state.runsSummaryPending = false;
    hooks.renderRuns();
  }
}

export function runGroup(status) {
  if (status === "running" || status === "completed") {
    return status;
  }
  return status === "failed" || status === "interrupted" ? "failed" : "other";
}

export function isArchiveCopy(run) {
  return run.status === "archived" || run.execution?.source === "archive_copy";
}

export function runSource(run) {
  if (isArchiveCopy(run)) {
    return "归档副本";
  }
  if (run.kind !== "container") {
    return "本地";
  }
  if (run.container_state === "volume") {
    return "历史卷";
  }
  if (run.container_state === "mirror") {
    return "容器归档";
  }
  return "Docker";
}

export function runTimestamp(run) {
  if (Number.isFinite(run.updated_ts)) {
    return run.updated_ts;
  }
  return typeof run.updated_at === "number" ? run.updated_at : Date.parse(run.updated_at) / 1000;
}

export function filteredRuns(rows = searchedRuns()) {
  const status = state.runStatus || "all";
  const order = $("runOrder").value;
  return rows
    .filter((run) => {
      if (status === "archive") {
        return isArchiveCopy(run);
      }
      return status === "all" || status === runGroup(run.status);
    })
    .sort(compare);

  function compare(a, b) {
    if (order === "name") {
      return a.name.localeCompare(b.name, "zh-CN", { numeric: true });
    }
    const left = order === "tokens" ? a.tokens : runTimestamp(a);
    const right = order === "tokens" ? b.tokens : runTimestamp(b);
    if (!Number.isFinite(left) || !Number.isFinite(right)) {
      return Number(Number.isFinite(right)) - Number(Number.isFinite(left));
    }
    return order === "oldest" ? left - right : right - left;
  }
}

export function searchedRuns() {
  const filter = $("runFilter").value.trim().toLowerCase();
  const project = state.runProjects?.length && $("runProject").value;
  return state.runs.filter((run) => {
    if (project && run.workspace_root !== project) return false;
    if ($("archiveOnly").checked && !isArchiveCopy(run)) {
      return false;
    }
    if (!filter) {
      return true;
    }
    const config = state.runSummaries?.get(runKey(run))?.config;
    return [
      run.name,
      run.workspace_name,
      config?.scenario,
      hooks.runLabel(config?.scenario_label || config?.scenario),
      config?.method,
    ].some((value) => value?.toLowerCase().includes(filter));
  });
}

export function resetRunFilters(status = "all") {
  $("runProject").value = "";
  $("runFilter").value = "";
  state.runStatus = status;
  $("archiveOnly").checked = false;
  $("runOrder").value = "recent";
}

export function runTime(run) {
  const value = run.updated_at || run.updated_ts;
  return (
    `<span class="run-time" title="${escapeHtml(fmtTimeFull(value))}">` +
    `${escapeHtml(fmtTime(value, { short: true }))}</span>`
  );
}

// Polling should leave unchanged buttons, keyboard focus and open disclosures alone.
export function updateLabRows(node, html) {
  if (node.labMarkup === html) {
    return;
  }
  const focused = document.activeElement;
  const key = (item) => item?.dataset.key || item?.dataset.name;
  const focusKey = key(focused?.closest?.("[data-name]"));
  const restore = focusKey && node.contains(focused);
  const expanded = new Set(Array.from(node.querySelectorAll("details[open]"), key));
  node.innerHTML = html;
  node.labMarkup = html;
  if (expanded.size) {
    node.querySelectorAll("details").forEach((item) => {
      item.open = expanded.has(key(item));
    });
  }
  if (restore) {
    const match = Array.from(node.querySelectorAll("[data-name]")).find(
      (item) => key(item) === focusKey && (item.tagName === "DETAILS") === (focused.tagName === "SUMMARY"),
    );
    (match?.querySelector("summary") || match)?.focus({ preventScroll: true });
  }
}

export function runRow(run) {
  const row = state.runSummaries?.get(runKey(run));
  const config = row?.config || {};
  const root = run.workspace_root || state.root;
  const picked = (state.compareRoot || state.root) === root && state.comparePicked.has(run.name);
  const identity = run.workspace_root ? ` data-root="${escapeHtml(root)}" data-key="${escapeHtml(runKey(run))}"` : "";
  const project = run.workspace_name ? `${escapeHtml(run.workspace_name)} · ` : "";
  const name = escapeHtml(run.name);
  const label = hooks.runLabel(config.scenario_label || config.scenario);
  const method = config.method && config.method[0].toUpperCase() + config.method.slice(1);
  const count = row?.rounds_started ?? row?.attempts;
  const progress =
    count === null || count === undefined
      ? "—"
      : [count, displayRoundLimit(config, count)].filter((n) => n !== null && n !== undefined).join(" / ");
  const deferred = run.kind === "container" && run.data_loaded === false && !isArchiveCopy(run);
  const hint = run.sync_error || run.status_detail || (deferred ? "进入详情载入容器记录" : "");
  const status = run.status === "archived" ? '<span class="chip idle">已归档</span>' : statusChip(run.status);
  const check = state.compareMode ? `<span class="compare-check" aria-hidden="true">${picked ? "✓" : ""}</span>` : "";
  const tokens = Number.isFinite(run.tokens) ? fmtTokens(run.tokens) : "—";
  const source = escapeHtml(runSource(run));
  const archive = row ? hooks.recentConfig(row) : "";
  const trend = row?.trend?.values?.filter(Number.isFinite).length > 1 ? hooks.recentTrend(row) : "";
  const roundTitle = row?.rounds_started !== null && row?.rounds_started !== undefined ? "轮次" : "尝试次数";
  const pressedAttr = state.compareMode ? `aria-pressed="${picked}"` : "";
  const agentLink = hooks.assistantEnabled()
    ? `<a href="${escapeHtml(hooks.workspaceRoute(hooks.agentRouteForRun(run.name), root))}">Agent 对话</a>`
    : "";
  return `<article class="record-item">
    <button class="run-row" data-name="${name}"${identity} ${pressedAttr}
      title="${escapeHtml(run.container || run.run_root || run.name)}">
      <span class="run-identity">${check}${hooks.scenarioMark(label)}
        <span class="record-title"><strong class="run-name">${escapeHtml(label) || name}</strong>
        <small>${project}${label ? name : source}</small></span>
      </span>
      <span class="record-method">${escapeHtml(method) || "—"}</span>
      <span class="run-state">${status}</span>
      <span class="record-round" title="${roundTitle}">${escapeHtml(progress)}</span>
      ${row ? hooks.recentScore(row) : '<span class="recent-score">—</span>'}
      <span class="run-tokens">${tokens}</span>
      ${runTime(run)}
    </button>
    <details class="run-insights" data-name="${name}"${identity}>
      <summary title="配置与评测" aria-label="展开 ${name} 的配置与评测"></summary>
      <div class="recent-config">
        <span>来源 ${source}</span>${hint ? `<span class="record-hint">${escapeHtml(hint)}</span>` : ""}
        ${archive || "<span>暂无评测摘要，请进入实验详情查看。</span>"}${trend}
        ${agentLink}
        <a href="${escapeHtml(hooks.workspaceRoute(hooks.runRoute(run.name), root))}">实验详情</a>
      </div>
    </details>
  </article>`;
}

export function displayRoundLimit(config, count, fallback = config?.max_attempts) {
  const limit = config?.round_limit === undefined ? fallback : config.round_limit;
  return limit > 0 && count <= limit ? limit : null;
}

export function renderRuns() {
  hooks.renderCompareSelection();
  const current = state.runProjects?.length ? state.root : null;
  state.runSummaries = new Map(
    (state.overview?.board || []).map((row) => [runKey({ name: row.name, workspace_root: current }), row]),
  );
  for (const run of state.runs) {
    if (run.summary) {
      state.runSummaries.set(runKey(run), {
        ...run.summary,
        image: run.job?.image,
        error: run.sync_error || run.status_detail || run.job?.error,
        updated_at: run.updated_at,
      });
    }
  }
  const matches = searchedRuns();
  hooks.renderTicker(matches);
  const visible = filteredRuns(matches);
  const count = visible.length === state.runs.length ? `${visible.length}` : `${visible.length} / ${state.runs.length}`;
  const scope = state.runs.length === 200 ? "最近 " : "";
  const summary =
    !state.runs.length && !state.runsLoaded
      ? ""
      : `${scope}${count} 项${state.runsSummaryPending ? " · 用量加载中" : ""}`;
  if ($("runCount").textContent !== summary) {
    $("runCount").textContent = summary;
  }
  const missing = state.unavailableProjects || [];
  $("runsWarning").textContent =
    state.runsError && state.runs.length
      ? `刷新失败，保留上次记录。${state.runsError}`
      : missing.length
        ? `部分项目暂时无法读取（${missing.join("、")}）`
        : "";
  $("runsWarning").hidden = !$("runsWarning").textContent;
  $("runReset").disabled =
    !$("runProject").value &&
    !$("archiveOnly").checked &&
    !$("runFilter").value &&
    state.runStatus === "all" &&
    $("runOrder").value === "recent";
  let html = visible.map(runRow).join("");
  if (!visible.length) {
    const message = state.runs.length
      ? "没有匹配的实验，请调整筛选条件"
      : state.runsError
        ? `状态待确认 · ${escapeHtml(state.runsError)}`
        : hooks.emptyLab();
    html = `<div class="lab-empty">${message}</div>`;
  }
  updateLabRows($("runList"), html);
}

registerHooks({
  loadRuns,
  loadRunsInner,
  runGroup,
  isArchiveCopy,
  runSource,
  runTimestamp,
  filteredRuns,
  searchedRuns,
  resetRunFilters,
  runTime,
  updateLabRows,
  runRow,
  displayRoundLimit,
  renderRuns,
});
