// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Run detail view: game replay, status headline, version review, pipeline, calls, timeline, logs.

import { hooks, registerHooks } from "../hooks.js";
import { STAGES, STATUS, state } from "../state/store.js";
import { $, escapeHtml, statusChip } from "../ui/dom.js";
import {
  fmtMetrics,
  fmtTime,
  fmtTimeFull,
  fmtTokens,
  formatMetric,
  metricDefinitionForValue,
  shortPath,
  tokenSummary,
} from "../utils/format.js";

let gameReplayKey = null;
let gameReplayRequest = 0;
let gameReplayPort = null;
let gameReplayTimer = null;

export function resetGameReplay() {
  gameReplayKey = null;
  gameReplayRequest += 1;
  if (gameReplayPort) {
    gameReplayPort.close();
  }
  gameReplayPort = null;
  clearTimeout(gameReplayTimer);
  gameReplayTimer = null;
  $("gameReplayFrame").onload = null;
  $("gameReplayFrame").removeAttribute("src");
  $("gameReplayFrame").hidden = true;
  $("tabBtnGame").hidden = true;
}

export function renderGameReplay() {
  const replay = state.detail?.game_replay;
  $("tabBtnGame").hidden = !replay;
  if (!replay) {
    resetGameReplay();
    return;
  }
  const key = `${state.selected}:${replay.snapshot_id}:${replay.seed}:${replay.purpose}`;
  if (gameReplayKey && gameReplayKey !== key) {
    resetGameReplay();
  }
  $("tabBtnGame").hidden = false;
  const purposeLabel = replay.purpose === "showcase" ? "独立展示" : replay.split || "历史对局";
  $("gameReplaySummary").textContent = replay.ready
    ? `当前最佳版本 ${replay.snapshot_id.slice(0, 12)} · ${replay.game_id} · ${purposeLabel} · 种子 ${replay.seed}`
    : "当前最佳版本的对局正在生成，完成后可播放。";
  if (!$("tab-game").hidden && replay.ready && gameReplayKey !== key) {
    loadGameReplay();
  }
}

export async function loadGameReplay(force = false) {
  const replay = state.detail?.game_replay;
  if (!replay?.ready) {
    return;
  }
  const key = `${state.selected}:${replay.snapshot_id}:${replay.seed}:${replay.purpose}`;
  if (!force && gameReplayKey === key) {
    return;
  }
  const request = ++gameReplayRequest;
  gameReplayKey = key;
  const purposeLabel = replay.purpose === "showcase" ? "独立展示" : replay.split || "历史对局";
  const caption = `当前最佳版本 ${replay.snapshot_id.slice(0, 12)} · ${replay.game_id} · ${purposeLabel} · 种子 ${replay.seed}`;
  const current = () => {
    const activeReplay = state.detail?.game_replay;
    const activeKey = `${state.selected}:${activeReplay?.snapshot_id}:${activeReplay?.seed}:${activeReplay?.purpose}`;
    return request === gameReplayRequest && key === activeKey;
  };
  const fail = (message) => {
    if (!current()) {
      return;
    }
    clearTimeout(gameReplayTimer);
    if (gameReplayPort) {
      gameReplayPort.close();
    }
    gameReplayPort = null;
    gameReplayKey = null;
    $("gameReplaySummary").textContent = `${caption} · ${message}`;
  };
  if (gameReplayPort) {
    gameReplayPort.close();
  }
  clearTimeout(gameReplayTimer);
  $("gameReplayFrame").hidden = true;
  $("gameReplaySummary").textContent = `${caption} · 正在读取回放…`;
  try {
    const query = new URLSearchParams({ root: state.root, name: state.selected, snapshot: replay.snapshot_id });
    const result = await hooks.api(`/api/game-replay?${query}`);
    if (!current()) {
      return;
    }
    if (!/^[a-z][a-z0-9-]*$/.test(replay.game_id)) {
      throw new Error("无效的游戏类型");
    }
    // Parse data without executing the API's HTML. Executable assets are served
    // as a real component page, rather than an inherited about:srcdoc document.
    const parsedDoc = new DOMParser().parseFromString(result.html, "text/html");
    const dataNode = parsedDoc.getElementById("data");
    if (!dataNode) {
      throw new Error("回放缺少对局数据");
    }
    const payload = JSON.parse(dataNode.textContent);
    const frame = $("gameReplayFrame");
    frame.onload = () => {
      if (!current()) {
        return;
      }
      const channel = new MessageChannel();
      gameReplayPort = channel.port1;
      channel.port1.onmessage = ({ data }) => {
        if (!current()) {
          return;
        }
        if (data?.type === "connected") {
          $("gameReplaySummary").textContent = `${caption} · 正在绘制对局…`;
          channel.port1.postMessage({ type: "replay", game_id: replay.game_id, replay: payload });
        } else if (data?.type === "ready") {
          clearTimeout(gameReplayTimer);
          $("gameReplaySummary").textContent = `${caption} · 已加载，可在下方操作`;
        } else if (data?.type === "error") {
          fail(data.message || "播放器绘制失败");
        }
      };
      channel.port1.start();
      frame.contentWindow.postMessage({ type: "corsi-game-connect" }, "*", [channel.port2]);
    };
    gameReplayTimer = setTimeout(() => fail("播放器未能就绪，请点击“刷新对局”重试"), 15000);
    frame.src = `games/${replay.game_id}.html`;
    frame.hidden = false;
    $("gameReplaySummary").textContent = `${caption} · 正在加载播放器…`;
  } catch (error) {
    if (request !== gameReplayRequest) {
      return;
    }
    $("gameReplayFrame").hidden = true;
    fail(error.message);
  }
}

export async function selectRun(name) {
  if (!name) {
    return;
  }
  resetGameReplay();
  state.selected = name;
  if (state.detailViewRun !== name) {
    state.detailViewRun = name;
    state.reviewAttempt = null;
    state.detailTab = null;
    hooks.setSelectedScoreSplit?.(null);
    hooks.setSelectedGroupAgent?.(null);
  }
  state.logName = null;
  state.logOffset = 0;
  state.logTail = "";
  state.detail = null;
  $("runInfo").open = false;
  $("technicalEvents").checked = false;
  document.querySelector(".operator-call-details").open = false;
  $("artifactExportPath").hidden = true;
  hooks.resetPaper();
  $("tabBtnPaper").hidden = true;
  $("detailBody").hidden = true;
  $("detailEmpty").hidden = true;
  $("detailEmpty").textContent = "";
  hooks.showDetailTab("timeline");
  await hooks.loadDetail(true, true);
}

export async function loadDetail(resetLog, force) {
  const name = state.selected;
  if (!name || !state.root) {
    return;
  }
  if (state.detailRequest && !force) {
    return; // the poller must not pile up requests
  }
  const request = Symbol(name);
  state.detailRequest = request;
  try {
    const refresh = state.detailRefresh ? "&refresh=1" : "";
    state.detailRefresh = false;
    const detail = await hooks.api(
      `/api/run?root=${encodeURIComponent(state.root)}&name=${encodeURIComponent(name)}${refresh}`,
    );
    if (state.detailRequest !== request) {
      return;
    }
    detail.checked_at = new Date().toISOString();
    state.detail = detail;
    renderDetail();
    const names = (detail.logs || []).map((item) => item.name);
    if (!state.logName && names.length) {
      state.logName = names.includes("lab-run.log") ? "lab-run.log" : names[0];
      $("logSelect").value = state.logName;
      resetLog = true;
    }
    if (resetLog) {
      state.logOffset = 0;
      state.logTail = "";
      $("logView").textContent = "";
    }
    if (!$("tab-logs").hidden && state.logName && (resetLog || $("followLog").checked)) {
      await loadLog();
    }
  } catch (error) {
    if (state.detailRequest === request) {
      if (!state.detail) {
        $("detailEmpty").textContent = `状态待确认 · ${error.message}`;
        $("detailEmpty").hidden = false;
      }
      if (state.detail) {
        renderDetail();
        $("phaseLine").textContent += ` · 刷新失败，保留已有数据：${error.message}`;
      }
      hooks.toast(error.message, "bad");
    }
  } finally {
    if (state.detailRequest === request) {
      state.detailRequest = null;
    }
  }
}

export function completeReport(row) {
  return (
    row.complete === true &&
    (row.coverage === null || row.coverage === undefined || row.coverage === 1) &&
    !row.is_probe &&
    !row.is_showcase
  );
}

export function retainedSnapshot(detail) {
  return detail.selected_version || detail.result?.selected_version;
}

export function evaluationOnly(detail) {
  return (
    detail.job?.evaluate_only === true ||
    detail.config?.method === "evaluation" ||
    detail.optimization_flow === "evaluation" ||
    detail.result?.reason === "evaluation_only" ||
    (detail.phase?.max_attempts ?? detail.config?.max_attempts) === 0
  );
}

export function runHeadline(detail, hasTest) {
  const phase = detail.phase || {};
  if (detail.status === "running") {
    const task = phase.label?.replace(/^运行中(?: · )?/, "");
    return task || (evaluationOnly(detail) ? "正在评测初始版本" : "实验运行中");
  }
  if (detail.status === "failed") {
    return "运行失败";
  }
  if (detail.status === "archived") {
    return hasTest ? "已归档的测试结果" : "历史实验记录";
  }
  if (detail.status !== "completed") {
    return STATUS[detail.status]?.[0] || "状态待确认";
  }
  if (detail.experiment_status === "unfinished") {
    return "执行结束，结果尚未确认";
  }
  if (evaluationOnly(detail)) {
    return hasTest ? "初始版本评测完成" : "初始版本尚无完整测试成绩";
  }
  const selected = retainedSnapshot(detail);
  if (!selected) {
    return hasTest ? "最终测试已完成" : "实验已结束";
  }
  if (detail.evaluations?.some((row) => row.evaluation_id === "baseline" && row.snapshot_id === selected)) {
    return "保留了初始版本";
  }
  const attempts = detail.attempts || [];
  const matches = attempts.filter((row) => row.candidate_snapshot_id === selected);
  if (matches.length === 1 && !detail.group_series?.length && !detail.round_progress?.mode) {
    return `选中第 ${attempts.indexOf(matches[0]) + 1} 次尝试的版本`;
  }
  return "已选定最终版本";
}

export function renderRunFocus(detail, test, definitions, active, phaseNotes) {
  const selected = retainedSnapshot(detail);
  const config = detail.config || {};
  const archive = detail.execution?.source === "archive_copy" && detail.status !== "archived";
  const metricKeys = Object.keys(test || {}).filter((key) => Number.isFinite(test[key]));
  const primary = config.primary_metric;
  const keys = [primary, ...metricKeys.filter((key) => key !== primary && definitions[key]?.visibility !== "detail")]
    .filter((key) => key && Number.isFinite(test?.[key]))
    .slice(0, 2);
  if (!keys.length && metricKeys.length) {
    keys.push(metricKeys[0]);
  }
  const scenario = config.scenario_label || (config.scenario === "searchqa" ? "SearchQA" : config.scenario);
  $("runContext").textContent = [scenario || "RSI Lab", config.method, archive && "归档副本"]
    .filter(Boolean)
    .join("  /  ");
  $("runHeadline").textContent = runHeadline(detail, keys.length > 0);
  $("phaseLine").textContent = phaseNotes.filter(Boolean).join(" · ");
  $("retainedVersion").hidden = !selected;
  $("retainedVersion").textContent = selected ? `选中版本 ${selected.slice(0, 12)}` : "";
  $("compareFromDetail").hidden = detail.status === "running" || !keys.length;
  $("tabBtnAttempt").hidden = !detail.attempts?.length;

  const spot = $("runSpotlight");
  if (active.length) {
    const row = active[0];
    const hasProgress =
      row.question_count > 0 &&
      Number.isSafeInteger(row.question_count) &&
      Number.isSafeInteger(row.evaluated_questions) &&
      row.evaluated_questions >= 0 &&
      row.evaluated_questions <= row.question_count;
    const bar = hasProgress
      ? `<progress value="${row.evaluated_questions}" max="${row.question_count}" aria-label="已评题目"></progress>`
      : "";
    const extra =
      active.length > 1
        ? `<small>${escapeHtml(
            active
              .slice(1)
              .map((item) => item.quantity)
              .join(" · "),
          )}</small>`
        : "";
    spot.innerHTML = `<span>当前评测</span><strong>${escapeHtml(row.quantity)}</strong>${bar}${extra}`;
  } else if (keys.length) {
    const scoresHtml = keys
      .map((key) => {
        const definition = metricDefinitionForValue(definitions, key, test[key]);
        return (
          `<div><strong>${escapeHtml(formatMetric(test[key], definition))}</strong>` +
          `<span>${escapeHtml(definition.label || key)}</span></div>`
        );
      })
      .join("");
    spot.innerHTML = `<span>最终测试 · TEST</span><div class="run-scores">${scoresHtml}</div>`;
  } else {
    const running = detail.status === "running";
    spot.innerHTML = `<span>最终测试 · TEST</span><p>${running ? "等待完整评测" : "暂无完整测试成绩"}</p>`;
  }
}

export const ATTEMPT_OUTCOMES = {
  promoted: "已晋升",
  admitted: "已入选",
  updated: "已更新",
  evaluated: "已评测",
  search_decided: "已完成搜索决策",
  rejected_filter: "未通过筛选",
  rejected_gate: "未通过门控",
  no_change: "无改动",
  failed: "失败",
};

export function attemptOutcome(attempt, running) {
  if (Object.hasOwn(ATTEMPT_OUTCOMES, attempt.status)) {
    return ATTEMPT_OUTCOMES[attempt.status];
  }
  if (!attempt.finished_at) {
    return running ? "进行中" : "无结束记录";
  }
  return attempt.status || "已结束";
}

export function metricDifference(a, b, definition) {
  const percent = definition?.format === "percent";
  const delta = (b - a) * (percent ? 100 : 1);
  const value = Number(delta.toPrecision(10));
  const unit = percent ? " 个百分点" : definition?.unit ? ` ${definition.unit}` : "";
  return `${value > 0 ? "+" : ""}${value}${unit}`;
}

// Only compare validation reports for the two actual snapshots. Never use Test
// or a training probe as the reference score for an evolution attempt.
export function versionScores(detail, attempt, plainText = false) {
  const key = detail.config?.primary_metric;
  if (!key || !attempt.parent_snapshot_id || !attempt.candidate_snapshot_id || detail.group_series?.length) {
    return "";
  }
  const reports = (detail.evaluations || []).filter(
    (row) => row.split === "val" && completeReport(row) && Number.isFinite(row.metrics?.[key]),
  );
  const find = (id) => {
    const matches = reports.filter((row) => row.snapshot_id === id);
    return matches.length === 1 ? matches[0] : matches.findLast((row) => row.attempt_id === attempt.attempt_id);
  };
  const parent = find(attempt.parent_snapshot_id);
  const candidate = find(attempt.candidate_snapshot_id);
  if (!parent || !candidate) {
    return "";
  }
  const definition = (row) => row.conditions?.metrics?.[key] || detail.config.metric_definitions?.[key];
  const def = definition(parent);
  if (
    !hooks.compatibleMetric(def, definition(candidate)) ||
    attempt.candidate_snapshot_id === attempt.parent_snapshot_id
  ) {
    return "";
  }
  const a = parent.metrics[key];
  const b = candidate.metrics[key];
  if (plainText) {
    return `${formatMetric(a, def)} → ${formatMetric(b, def)} (${metricDifference(a, b, def)})`;
  }
  return (
    `<div class="review-score"><span>验证集 · ${escapeHtml(def?.label || key)}</span>` +
    `<strong>${escapeHtml(formatMetric(a, def))} → ${escapeHtml(formatMetric(b, def))}</strong>` +
    `<span>${escapeHtml(metricDifference(a, b, def))}</span></div>`
  );
}

export function revealReviewedAttempt() {
  const list = $("versionList");
  const button = list.querySelector?.('[aria-pressed="true"]');
  if (
    button &&
    (button.offsetTop < list.scrollTop || button.offsetTop + button.offsetHeight > list.scrollTop + list.clientHeight)
  ) {
    list.scrollTop = button.offsetTop;
  }
}

export function renderVersionReview(detail) {
  const attempts = detail.attempts || [];
  $("tabBtnVersions").hidden = !attempts.length;
  if (!attempts.length) {
    return;
  }
  const selected = retainedSnapshot(detail);
  const retained = (attempt) => selected && selected === attempt.candidate_snapshot_id;
  const final = detail.status === "completed" && detail.experiment_status !== "unfinished";
  const running = detail.status === "running";
  const current =
    attempts.find((row) => row.attempt_id === state.reviewAttempt) ||
    (final && attempts.findLast(retained)) ||
    attempts.at(-1);
  const list = $("versionList");
  const buttons = attempts
    .map((attempt, index) => {
      const chosen = retained(attempt) ? `<small>${final ? "最终选中" : "当前选中"}</small>` : "";
      return (
        `<button type="button" data-attempt="${escapeHtml(attempt.attempt_id)}" aria-pressed="${attempt === current}">` +
        `<span class="review-index">${String(index + 1).padStart(2, "0")}</span>` +
        `<span>${escapeHtml(attemptOutcome(attempt, running))}</span>${chosen}</button>`
      );
    })
    .join("");
  if (list.dataset.content !== buttons) {
    const focused = list.contains?.(document.activeElement);
    list.innerHTML = buttons;
    list.dataset.content = buttons;
    if (focused) {
      list.querySelector('[aria-pressed="true"]')?.focus({ preventScroll: true });
    }
    revealReviewedAttempt();
  }
  const snapshot = (label, id) =>
    `<div><span>${label}</span><code title="${escapeHtml(id || "")}">${id ? escapeHtml(id.slice(0, 12)) : "未记录"}</code></div>`;
  const reasons = {
    validation_improved: "验证成绩提高",
    candidate_not_better: "候选版本未优于父版本",
    worker_timeout: "Worker 响应超时",
    no_change: "候选版本没有产生改动",
  };
  const reasonText = Object.hasOwn(reasons, current.reason) ? reasons[current.reason] : current.reason;
  const reason = reasonText
    ? `<p class="review-reason" title="${escapeHtml(current.reason)}">${escapeHtml(reasonText)}</p>`
    : "";
  const versions =
    current.parent_snapshot_id || current.candidate_snapshot_id
      ? `<div class="review-snapshots">${snapshot("父版本", current.parent_snapshot_id)}` +
        `<span aria-hidden="true">→</span>${snapshot("候选版本", current.candidate_snapshot_id)}</div>`
      : "";
  const html =
    `<div class="review-heading"><h3>${escapeHtml(attemptOutcome(current, running))}</h3>` +
    `<code title="${escapeHtml(current.attempt_id)}">第 ${attempts.indexOf(current) + 1} 次尝试</code></div>` +
    `${reason}${versions}${versionScores(detail, current)}`;
  const evidence = $("versionEvidence");
  if (evidence.dataset.content !== html) {
    evidence.dataset.content = html;
    evidence.innerHTML = html;
  }
}

export function renderDetail() {
  renderGameReplay();
  const detail = state.detail;
  if (!detail) {
    return;
  }
  $("detailEmpty").hidden = true;
  $("detailBody").hidden = false;
  hooks.updateRunContext(detail.name, detail.config?.scenario_label || detail.config?.scenario);
  $("detailName").textContent = "运行概况";
  $("detailPath").textContent = shortPath(detail.run_root);
  $("detailPath").title = detail.run_root;
  if (detail.kind === "container" && detail.container) {
    $("detailPath").textContent = `${detail.container.container}:/work/runs/${detail.name}`;
    $("detailPath").title = `${detail.container.volume || detail.container.work_source || ""} → ${detail.run_root}`;
  }
  const jobStatus = detail.status;
  const badge = $("detailStatus");
  const badgeEntry = STATUS[jobStatus] || [jobStatus || "未知", "idle"];
  badge.textContent = badgeEntry[0];
  badge.className = `chip ${badgeEntry[1]}`;
  $("stopBtn").hidden = !(detail.status === "running" || detail.stop_requested);
  $("stopBtn").disabled = Boolean(detail.stop_requested) || detail.execution?.can_stop === false;
  $("stopBtn").title = detail.execution?.can_stop === false ? "无法确认当前执行身份，请稍后刷新" : "";
  $("stopBtn").textContent = detail.stop_requested ? "停止中…" : "停止";
  $("resumeBtn").hidden = !detail.resume_available && !hooks.needsRecoveryGuide(detail);
  $("resumeBtn").textContent = hooks.needsRecoveryGuide(detail) ? "查看恢复方案" : "恢复";
  $("resumeBtn").title = detail.recovery?.message || "由框架检查恢复条件，未完成的调用可能重新执行";
  $("checkpointBtn").hidden = !detail.checkpoint_available;
  const deleteBtn = $("deleteBtn");
  if (deleteBtn) {
    const live = detail.status === "running" || detail.stop_requested;
    deleteBtn.disabled = live;
    deleteBtn.title = live ? "实验仍在运行，请先停止再删除" : "删除实验及其容器/卷";
  }

  const phase = detail.phase || {};
  const activeQuantities = [];
  if (jobStatus === "running" && detail.execution?.status === "running") {
    for (const row of activeEvaluations(detail)) {
      const quantity = evaluationQuantity(row);
      if (quantity) {
        activeQuantities.push({ ...row, quantity: `${evaluationLabel(row)} ${quantity}` });
      }
    }
  }
  const artifact = detail.job?.kind === "artifact";
  const modelJob = detail.job?.kind === "model";
  const selected = retainedSnapshot(detail);
  const canResumeArtifact =
    artifact &&
    (detail.job.runner === "cannbench-product"
      ? detail.cannbench_resume
      : ["failed", "stopped"].includes(detail.job.status));
  $("artifactResume").hidden = !(canResumeArtifact || (modelJob && detail.model_resume));
  $("artifactExport").hidden = !artifact || !selected;
  const reasons = {
    attempt_limit: "达到尝试次数上限",
    budget_exhausted: "达到用量预算",
    evaluation_only: "评测完成",
    evaluation_incomplete: "评测未完成",
    epoch_limit: "达到轮次上限",
    metric_budget: "达到评测预算",
    stream_finished: "训练任务流已结束",
    max_steps: "达到算法步数上限",
    target_score: "达到目标分数",
    cancelled: "已取消",
    deadline: "运行期限已到",
    candidate_failures: "所有候选调用均失败",
  };
  const reason = jobStatus === "completed" && detail.result?.reason;
  const description =
    reason && phase.round_summary
      ? phase.round_summary
      : reason
        ? reasons[reason] || reason
        : jobStatus === "failed"
          ? detail.status_detail || "执行异常退出"
          : jobStatus === "stopped"
            ? "已确认执行退出"
            : "";
  const warnings = [
    detail.recovery?.message,
    detail.sync?.sync_error && `刷新失败，保留已有数据：${detail.sync.sync_error}`,
    detail.archive_error && `正式记录不完整：${detail.archive_error}`,
    detail.observation_status?.warnings?.length && "部分过程事件不可用",
    detail.usage?.errors?.length && "部分正式用量引用不可读",
    jobStatus !== "failed" && detail.status_detail,
  ].filter(Boolean);
  const progress = detail.round_progress || phase.round_progress;
  const attempts = phase.attempts_started;
  const limit = hooks.displayRoundLimit(detail.config, attempts, phase.max_attempts ?? detail.config?.max_attempts);
  const unit = progress?.rounds?.length || progress?.mode ? "轮" : "次尝试";
  const tries = evaluationOnly(detail)
    ? "仅评测，不执行演进"
    : attempts === null || attempts === undefined
      ? ""
      : `已启动 ${attempts}${limit === null ? "" : ` / ${limit}`} ${unit}`;
  const notes = [tries, reason === "evaluation_only" ? "" : description];
  $("summaryWarnings").textContent = warnings.join(" · ");
  $("summaryWarnings").hidden = !warnings.length;
  const concurrency = phase.concurrency;
  const selectedHtml = selected
    ? `<code>${escapeHtml(selected.slice(0, 12))}</code> ` +
      '<button id="copySelectedVersion" class="btn ghost small" type="button">复制完整哈希</button>'
    : "—";
  const concurrencyText = concurrency
    ? `算子 ${escapeHtml(concurrency.max_operator_calls ?? "—")}，Worker ${escapeHtml(concurrency.max_active_workers ?? "—")}`
    : "—";
  const fields = [
    ["选中版本", selectedHtml],
    ["运行 ID", escapeHtml(detail.run_id || "—")],
    ["容器镜像", escapeHtml(detail.container?.image || detail.job?.image || detail.config?.image || "—")],
    ["并发上限", concurrencyText],
    ["实验更新时间", detail.updated_at ? escapeHtml(fmtTimeFull(detail.updated_at)) : "—"],
    ["最近检查", detail.checked_at ? escapeHtml(fmtTimeFull(detail.checked_at)) : "—"],
    ["归档同步", detail.sync?.refreshed_at ? escapeHtml(fmtTimeFull(detail.sync.refreshed_at)) : "—"],
  ];
  $("runSummaryFields").innerHTML = fields.map(([label, value]) => `<dt>${label}</dt><dd>${value}</dd>`).join("");
  if (selected) {
    $("copySelectedVersion").addEventListener("click", async (event) => {
      const button = event.currentTarget;
      try {
        await navigator.clipboard.writeText(selected);
        button.textContent = "已复制";
      } catch {
        window.prompt("复制完整哈希", selected);
      }
    });
  }

  const metrics = detail.metrics || {};
  const evaluations = detail.evaluations || [];
  const definitions = (item) => item?.conditions?.metrics || detail.config?.metric_definitions || {};
  const scoreEvaluations = evaluations.filter((item) => !selected || item.snapshot_id === selected);
  const report = (split) => scoreEvaluations.findLast((item) => item.split === split && completeReport(item));
  const latestTrain = report("train");
  const selectedVal = report("val");
  const latestTest = report("test");
  // Aggregate-only legacy runs do not carry snapshot-linked evaluation rows.
  const fallback = (split) => (!selected && !evaluations.some((item) => item.split === split) ? metrics[split] : null);
  hooks.updateCard("metricTrain", latestTrain?.metrics, definitions(latestTrain));
  hooks.updateCard("metricVal", selectedVal?.metrics || fallback("val"), definitions(selectedVal));
  const testMetrics = latestTest?.metrics || fallback("test");
  renderRunFocus(detail, testMetrics, definitions(latestTest), activeQuantities, notes);
  renderVersionReview(detail);
  $("testCard").hidden = false;
  hooks.updateCard("metricTest", testMetrics, definitions(latestTest));
  if (!testMetrics || !Object.values(testMetrics).some(Number.isFinite)) {
    $("metricTest").innerHTML = '<div class="metric-row"><dt>尚未完成最终测试</dt><dd>—</dd></div>';
    delete $("metricTest").dataset.metrics;
  }
  const tokenNode = $("metricTokens");
  const native = detail.usage?.native;
  const usageSummary = tokenSummary(detail.usage || {});
  const tokens = Number.isFinite(usageSummary.tokens)
    ? `${fmtTokens(usageSummary.tokens)}${usageSummary.complete ? "" : "（部分）"}`
    : "—";
  tokenNode.textContent = tokens;
  tokenNode.title =
    `已知调用 ${detail.usage?.calls ?? 0} 次 · 调用数未知记录 ${detail.usage?.unknown_call_counts ?? 0}` +
    ` · 用量不完整 ${detail.usage?.incomplete_usage ?? 0} · 未计量 ${detail.usage?.unmetered ?? 0}`;
  if (native) {
    tokenNode.title =
      `框架已记录 ${detail.usage.known_tokens || 0} Token；Agent 原生记录 · 输入 ${native.input_tokens}` +
      ` · 输出 ${native.output_tokens} · ${native.calls} 次调用 · ${native.sessions} 个会话；` +
      "未计量用量仍未知，不等同于费用账单";
  }

  renderPipeline(detail);
  hooks.renderCalls(detail);
  if (!$("tab-trend").hidden) {
    hooks.renderDetailScore(evaluations);
  }
  hooks.renderTimeline(detail.events || []);
  hooks.renderEvaluations(detail.evaluations || []);
  hooks.renderAttempts(detail.attempts || []);
  hooks.renderLogOptions(detail.logs || []);
  $("tabBtnPaper").hidden = !hooks.hasPaperView(detail);
  if (state.detailTab && !document.querySelector(`.tab[data-tab="${state.detailTab}"]`)?.hidden) {
    if ($(`tab-${state.detailTab}`).hidden) {
      hooks.showDetailTab(state.detailTab);
    }
  } else {
    state.detailTab = null;
    const initial =
      jobStatus === "running"
        ? "timeline"
        : detail.attempts?.length
          ? "versions"
          : evaluations.length
            ? "evaluations"
            : "timeline";
    if ($(`tab-${initial}`).hidden && document.querySelector(`.tab[data-tab="${initial}"]`)) {
      hooks.showDetailTab(initial);
    }
  }
}

export function updateCard(id, metrics, definitions = {}) {
  const node = $(id);
  const values = metrics && typeof metrics === "object" ? metrics : {};
  const keys = Object.keys(values).filter((key) => Number.isFinite(values[key]));
  const team = keys.filter((key) => key.startsWith("team."));
  const rows = (team.length ? team : keys).map((key) => {
    const value = values[key];
    const definition =
      key === "correct"
        ? metricDefinitionForValue(definitions, key, value)
        : definitions[key] || {
            label: { "team.score": "得分", "team.completion": "完成率", "team.faults": "故障数" }[key],
            format: key === "team.completion" ? "percent" : "number",
          };
    return `<div class="metric-row"><dt>${escapeHtml(definition?.label || key)}</dt><dd>${escapeHtml(formatMetric(value, definition))}</dd></div>`;
  });
  const html = rows.length ? rows.join("") : '<div class="metric-row"><dt>暂无完整评测</dt><dd>—</dd></div>';
  if (node.dataset.metrics === html) {
    return;
  }
  node.dataset.metrics = html;
  node.innerHTML = html;
}

export const STAGE_NAMES = {
  select: "选择",
  rollout: "采样",
  diagnose: "诊断",
  optimize: "优化",
  filter: "筛选",
  gate: "门控",
};

export function evaluationLabel(row) {
  const labels = {
    train: "训练",
    val: "验证",
    test: "最终评测",
    probe: "训练探针",
    initial_validation: "初始验证",
    parent_validation: "父本验证",
    candidate_validation: "候选验证",
  };
  return labels[row.role] || labels[row.split] || "评测";
}

export function currentRound(detail, round = (detail.round_progress || detail.phase?.round_progress)?.rounds?.at(-1)) {
  const ids = new Set(
    [...(round?.attempt_ids || []), ...(round?.branches || []).map((b) => b.attempt_id)].filter(Boolean),
  );
  return { round, inRound: (row) => !ids.size || ids.has(row.attempt_id) };
}

export function activeEvaluations(detail) {
  if (detail.status !== "running" || (detail.execution?.status && detail.execution.status !== "running")) {
    return [];
  }
  const { inRound } = currentRound(detail);
  const finished = new Set((detail.attempts || []).filter((row) => row.finished_at).map((row) => row.attempt_id));
  return (detail.evaluation_progress || []).filter(
    (row) =>
      !row.reported &&
      !row.complete &&
      (row.attempt_id
        ? inRound(row) && !finished.has(row.attempt_id)
        : row.evaluation_id !== "baseline" || !detail.phase?.attempts_started),
  );
}

export function finalEvaluation(detail) {
  const selected = retainedSnapshot(detail);
  const isTest = (row) => row.split === "test" && !row.attempt_id && !row.is_showcase && !row.is_probe;
  const progress = detail.evaluation_progress?.findLast(
    (row) => isTest(row) && (!selected || !row.snapshot_id || row.snapshot_id === selected),
  );
  // Older archives may have a final report without per-question progress.
  return progress || detail.evaluations?.findLast((row) => isTest(row) && (!selected || row.snapshot_id === selected));
}

function evaluationStages(detail) {
  const audit = finalEvaluation(detail);
  const kinds = new Set((detail.events || []).map((event) => event.kind));
  const step = detail.job?.current_step;
  const prepared = detail.phase?.has_preparation || kinds.has("snapshot_recorded") || step === "run";
  const active =
    ["running", "preparing", "initializing"].includes(detail.status) &&
    !detail.stop_requested &&
    (!detail.execution?.status || detail.execution.status === "running");
  const evaluating = audit || kinds.has("evaluation_started") || kinds.has("evaluation_call_completed");
  const initialized = evaluating || kinds.has("snapshot_recorded");
  const preparing = step === "prepare" || detail.status === "preparing";
  const complete = audit && completeReport(audit);
  const failed = audit?.complete && audit.coverage === 0;
  const initializing =
    step === "init" || detail.status === "initializing" || step === "run" || kinds.has("initialization_entered");
  const current = evaluating ? "evaluate" : preparing ? "prepare" : initializing ? "init" : "";
  const inProgress = active && (!audit || activeEvaluations(detail).includes(audit));
  return [
    ["prepare", "数据准备", (prepared && !preparing) || initialized],
    ["init", "版本初始化", initialized],
    ["evaluate", "最终评测", complete],
  ].map(([stage, label, done]) => {
    const here = stage === current;
    const error = here && (detail.status === "failed" || failed);
    const running = here && inProgress;
    const tone = done ? "done" : error ? "failed" : running ? "active" : "";
    const caption =
      { done: "已完成", failed: "失败", active: "执行中" }[tone] ||
      (here ? "未完成" : inProgress ? "等待中" : "暂无记录");
    const quantity = stage === "evaluate" && audit ? evaluationQuantity(audit) : "";
    return { stage, label, tone, caption, status: [caption, quantity].filter(Boolean).join(" · ") };
  });
}

export function pipelineStages(detail, selection = currentRound(detail)) {
  if (evaluationOnly(detail)) return evaluationStages(detail);
  const { round: current, inRound } = selection;
  const calls = (detail.calls || []).filter(inRound);
  const operators = detail.config?.operators || {};
  const fixed = detail.config?.fixed_operator_stages || [];
  const active = activeEvaluations(detail).filter(inRound);
  const observed = new Set([...calls.map((call) => call.stage), ...Object.keys(current?.stages || {})]);
  const stages = STAGES.filter(([stage]) => Object.hasOwn(operators, stage) || observed.has(stage));
  return stages.map(([stage, label]) => {
    const grouped = calls.filter((call) => call.stage === stage);
    let counts = current?.stages?.[stage] || {
      total: grouped.length,
      running: grouped.filter((call) => ["running", "processing"].includes(call.status) && !call.finished_at).length,
      completed: grouped.filter((call) => call.finished_at).length,
      failed: grouped.filter(
        (call) => call.finished_at && ["failed", "error", "timeout", "cancelled"].includes(call.status),
      ).length,
    };
    if ((detail.status && detail.status !== "running") || current?.committed) {
      counts = { ...counts, running: 0 };
    }
    const status = counts.total
      ? `${counts.running} 运行 · ${counts.completed}/${counts.total} 已结束${counts.failed ? ` · ${counts.failed} 失败` : ""}`
      : fixed.includes(stage)
        ? "由编排处理"
        : "暂无本轮调用";
    const evaluating = active.filter(
      (row) =>
        row.attempt_id && ((stage === "gate" && row.split === "val") || (stage === "rollout" && row.split === "train")),
    );
    const activity = [...new Set(evaluating.map(evaluationLabel))].join(" / ");
    return {
      stage,
      label: label + (fixed.includes(stage) ? "（固定）" : ""),
      operator: typeof operators[stage] === "string" ? operators[stage] : "",
      tone: counts.running || activity ? "active" : counts.failed ? "failed" : counts.completed ? "done" : "",
      activity,
      counts,
      status: activity ? [activity + "中", counts.total && status].filter(Boolean).join(" · ") : status,
    };
  });
}

export function renderPipeline(detail) {
  const stageCards = pipelineStages(detail)
    .map(({ label, operator, tone, status }) => {
      const binding = operator
        ? `<code class="stage-operator" title="${escapeHtml(operator)}">${escapeHtml(operator.split(".").at(-1))}</code>`
        : "";
      return `<div class="stage ${tone}"><span class="stage-label">${label}</span>${binding}<span class="stage-state">${status}</span></div>`;
    })
    .join("");
  $("pipeline").innerHTML = stageCards;
}

export const callRecordPages = new Map();
export const callRecordRequests = new Map();
export const callRecordSelections = new Map();

export function callRecordKey(callId, part, offset = 0) {
  return JSON.stringify([state.root, state.selected, callId, part, offset]);
}

export async function loadCallRecord(node, callId, part = "input", offset = 0) {
  const target = node.querySelector(".call-record-content");
  const key = callRecordKey(callId, part, offset);
  const root = state.root;
  const name = state.selected;
  callRecordSelections.set(callRecordKey(callId, "selection"), { part, offset });
  if (callRecordSelections.size > 64) {
    callRecordSelections.delete(callRecordSelections.keys().next().value);
  }
  target.textContent = "读取调用记录…";
  try {
    let value = callRecordPages.get(key);
    if (!value) {
      let pending = callRecordRequests.get(key);
      if (!pending) {
        const query = new URLSearchParams({ root, name, call_id: callId, part, offset: String(offset) });
        pending = hooks.api(`/api/call-record?${query}`);
        callRecordRequests.set(key, pending);
      }
      try {
        value = await pending;
      } finally {
        callRecordRequests.delete(key);
      }
      if (value.size !== undefined) {
        callRecordPages.set(key, value);
        if (callRecordPages.size > 64) {
          callRecordPages.delete(callRecordPages.keys().next().value);
        }
      }
    }
    if (state.root !== root || state.selected !== name) {
      return;
    }
    node.dataset.recordPart = part;
    target.textContent = value.text;
    const next = node.querySelector(".call-record-next");
    next.hidden = !value.has_more;
    next.onclick = () => loadCallRecord(node, callId, part, value.next_offset);
  } catch (error) {
    target.textContent = error.message;
  }
}

export function renderCalls(detail) {
  const container = $("callList");
  const expanded = new Set([...container.querySelectorAll("details[open]")].map((node) => node.dataset.callId));
  const items = (detail.calls || []).map((call) => {
    const workerRows = (call.workers || [])
      .map((worker) => {
        const reason = worker.reason ? ` · ${escapeHtml(String(worker.reason))}` : "";
        return `<li><code>${escapeHtml(worker.execution_id)}</code> · ${escapeHtml(STATUS[worker.status]?.[0] || worker.status)}${reason}</li>`;
      })
      .join("");
    const eventRows = (call.events || [])
      .map((event) => {
        const message = event.message ? ` · ${escapeHtml(event.message)}` : "";
        return `<li>${escapeHtml(fmtTime(event.at))} · ${escapeHtml(event.kind || "")} · ${escapeHtml(event.execution_id || "")}${message}</li>`;
      })
      .join("");
    const resultBlock =
      call.result !== undefined ? `<pre>${escapeHtml(JSON.stringify(call.result, null, 2).slice(0, 16000))}</pre>` : "";
    const eventHint = (call.events || []).length >= 100 ? '<p class="hint">展示最近 100 条关联事件</p>' : "";
    return (
      `<details data-call-id="${escapeHtml(call.call_id)}" ${expanded.has(call.call_id) ? "open" : ""}>` +
      `<summary><code>${escapeHtml(call.call_id)}</code> · ${escapeHtml(call.stage || "阶段未知")} · ${statusChip(call.status)}</summary>` +
      `<p>尝试 ${escapeHtml(call.attempt_id || "—")}${call.reason ? ` · ${escapeHtml(String(call.reason))}` : ""}</p>` +
      `${resultBlock}<ul>${workerRows || "<li>暂无 Worker 记录</li>"}</ul>` +
      `<ul>${eventRows || "<li>暂无过程事件；正式结果以调用记录为准</li>"}</ul>${eventHint}` +
      '<div class="call-record-actions">' +
      '<button type="button" class="btn ghost small" data-record-part="input">输入归档</button>' +
      '<button type="button" class="btn ghost small" data-record-part="result">结果归档</button>' +
      '<button type="button" class="btn ghost small" data-record-part="logs">Agent 日志</button>' +
      "</div>" +
      '<pre class="call-record-content">展开后按需读取；大记录每次显示最多 64 KiB</pre>' +
      '<button type="button" class="btn ghost small call-record-next" hidden>下一段</button></details>'
    );
  });
  container.innerHTML = items.join("") || '<p class="hint">暂无调用记录</p>';
  container.querySelectorAll("details[data-call-id]").forEach((node) => {
    const id = node.dataset.callId;
    const restore = () => {
      const selected = callRecordSelections.get(callRecordKey(id, "selection")) || { part: "input", offset: 0 };
      return loadCallRecord(node, id, selected.part, selected.offset);
    };
    node.addEventListener("toggle", () => {
      if (node.open) {
        restore();
      }
    });
    node.querySelectorAll("[data-record-part]").forEach((button) => {
      button.addEventListener("click", () => loadCallRecord(node, id, button.dataset.recordPart));
    });
    if (node.open) {
      restore();
    }
  });
}

export const EVENT_NAMES = {
  run_entered: "进入运行环境",
  run_left: "退出运行环境",
  operation_entered: "开始执行任务",
  operation_completed: "任务执行完成",
  initialization_entered: "开始初始化",
  preparation_committed: "保存准备结果",
  preparation_reused: "复用准备结果",
  execution_queued: "执行任务排队",
  execution_dispatch: "派发执行任务",
  execution_observed: "更新执行状态",
  execution_finished: "执行任务结束",
  runtime_recorded: "记录运行环境",
  snapshot_recorded: "保存版本快照",
  evaluation_call_completed: "评测调用完成",
  usage_recorded: "记录用量",
  evaluation_recorded: "保存评测结果",
  agent_tool_started: "Agent 调用工具",
  agent_tool_completed: "Agent 工具执行完成",
  agent_tool_failed: "Agent 工具执行失败",
  attempt_started: "开始尝试",
  attempt_finished: "尝试结束",
  evaluation_completed: "评测完成",
  evaluation_started: "开始评测",
  version_promoted: "版本晋升",
  call_started: "调用算子",
  call_result: "算子返回",
  stage_result: "阶段结束",
  run_started: "运行开始",
  run_finished: "运行结束",
};

export function eventSummary(event) {
  const kind = Object.hasOwn(EVENT_NAMES, event.kind) ? EVENT_NAMES[event.kind] : event.kind;
  const category = {
    read: "读取",
    edit: "编辑",
    delete: "删除",
    move: "移动",
    search: "搜索",
    execute: "执行",
    think: "分析",
    fetch: "获取数据",
  };
  const parts = [
    Object.hasOwn(category, event.tool_kind) && category[event.tool_kind],
    STAGE_NAMES[event.stage] || { execute: "作答", grade: "评分" }[event.stage] || event.stage,
    event.split,
    event.attempt_id,
  ];
  if (event.status && event.status !== "completed") {
    parts.push(STATUS[event.status]?.[0] || ATTEMPT_OUTCOMES[event.status] || event.status);
  }
  return { kind, description: parts.filter(Boolean).join(" · ") };
}

export function renderTimeline(events) {
  const list = $("timeline");
  const sliced = events.slice(-200).reverse();
  if (!sliced.length) {
    list.innerHTML = '<li><span class="t">—</span><span class="k">暂无事件</span></li>';
    return;
  }
  list.innerHTML = sliced
    .map((event) => {
      const { kind, description } = eventSummary(event);
      const refs = [event.kind, event.stage, event.status, event.call_id, event.execution_id].filter(Boolean);
      return (
        `<li><span class="t">${escapeHtml(fmtTime(event.at))}</span>` +
        `<span class="k"><b>${escapeHtml(kind)}</b> ${escapeHtml(description)}` +
        `<code class="technical">${escapeHtml(refs.join(" · "))}</code></span></li>`
      );
    })
    .join("");
}

function validCount(count, total) {
  return Number.isSafeInteger(count) && Number.isSafeInteger(total) && count >= 0 && count <= total;
}

export function hasQuestionProgress(row) {
  return validCount(row?.evaluated_questions, row?.question_count);
}

export function evaluationQuantity(row) {
  const parts = [];
  if (hasQuestionProgress(row)) {
    parts.push(`已评 ${row.evaluated_questions}/${row.question_count} 题`);
  }
  if (row?.repetitions > 1 && validCount(row.valid_samples, row.planned)) {
    parts.push(`有效采样 ${row.valid_samples}/${row.planned}`);
  }
  if (Number.isSafeInteger(row?.failed_samples) && row.failed_samples > 0) {
    parts.push(`失败 ${row.failed_samples}`);
  }
  return parts.join(" · ");
}

// Use the actual column names when tables stack vertically on small screens.
export function labelResultCells(container) {
  const table = container.closest?.("table") || container.querySelector?.("table");
  if (!table?.tHead) {
    return;
  }
  const labels = [...table.tHead.rows[0].cells].map((cell) => cell.textContent);
  for (const row of table.tBodies[0].rows) {
    for (const cell of row.cells) {
      if (cell.colSpan === 1) {
        cell.dataset.label = labels[cell.cellIndex];
      }
    }
  }
}

export function renderEvaluations(evaluations) {
  const total = (evaluations || []).length;
  const limit = 200;
  const rows = (evaluations || []).slice(-limit).reverse();
  const evalTab = $("tabBtnEval");
  if (evalTab) {
    evalTab.textContent = total > limit ? `评测 ${total} · 最近 ${limit}` : `评测 ${total}`;
  }
  $("evalRows").innerHTML = rows.length
    ? rows
        .map((item) => {
          const quantity = evaluationQuantity(item.progress);
          const completeMark =
            item.complete === true && (item.coverage === null || item.coverage === undefined || item.coverage === 1)
              ? "✓"
              : '<span class="chip warn small">不完整或未知</span>';
          return `<tr>
            <td title="${escapeHtml(item.evaluation_id || "")}">${escapeHtml((item.evaluation_id || "").slice(0, 16))}</td>
            <td>${escapeHtml(item.is_probe ? "Train 子集探针" : item.split || "-")}</td>
            <td>${escapeHtml(fmtMetrics(item.metrics, item.conditions?.metrics))}</td>
            <td>${completeMark}${quantity ? ` · ${quantity}` : ""}</td>
            <td>${escapeHtml(fmtTime(item.at))}</td>
          </tr>`;
        })
        .join("")
    : '<tr><td colspan="5" class="muted">暂无评测</td></tr>';
  labelResultCells($("evalRows"));
}

export function renderAttempts(attempts) {
  const total = (attempts || []).length;
  const limit = 200;
  const list = (attempts || []).slice(-limit).reverse();
  const attemptTab = $("tabBtnAttempt");
  if (attemptTab) {
    attemptTab.textContent = total > limit ? `尝试 ${total} · 最近 ${limit}` : `尝试 ${total}`;
  }
  $("attemptRows").innerHTML = list.length
    ? list
        .map((attempt) => {
          const stages = Object.entries(attempt.stages || {})
            .map(([stage, status]) => `${stage}:${status}`)
            .join(" · ");
          const status = attemptOutcome(attempt, state.detail?.status === "running");
          const candidate = attempt.candidate_snapshot_id
            ? `<div class="a-stages">候选快照 ${escapeHtml(attempt.candidate_snapshot_id)}</div>`
            : "";
          const reason = attempt.reason ? `<div class="a-stages">${escapeHtml(attempt.reason)}</div>` : "";
          const startText = escapeHtml(fmtTime(attempt.started_at, { short: true }));
          const endText = escapeHtml(attempt.finished_at ? fmtTime(attempt.finished_at, { short: true }) : "…");
          return `<div class="attempt">
            <div><div class="a-id">${escapeHtml(attempt.attempt_id || "-")} <span class="chip small">${escapeHtml(status)}</span></div>
            <div class="a-stages">${escapeHtml(stages || "无阶段记录")}</div>
            ${reason}${candidate}</div>
            <div class="a-time" title="${escapeHtml(fmtTimeFull(attempt.started_at))}"><span>${startText}</span><br /><span>${endText}</span></div>
          </div>`;
        })
        .join("")
    : '<div class="empty">暂无尝试记录</div>';
}

export function renderLogOptions(logs) {
  const names = (logs || []).map((item) => item.name);
  $("logSelect").innerHTML = names.length
    ? names
        .map((name) => {
          const size = logs.find((item) => item.name === name)?.size || 0;
          return `<option value="${escapeHtml(name)}">${escapeHtml(name)} · ${(size / 1024).toFixed(1)}KB</option>`;
        })
        .join("")
    : '<option value="">无日志</option>';
  if (state.logName && names.includes(state.logName)) {
    $("logSelect").value = state.logName;
  }
}

export async function loadLog() {
  const name = state.selected;
  const file = state.logName;
  const offset = state.logOffset;
  if (!name || !file) {
    return;
  }
  try {
    const query =
      `/api/log?root=${encodeURIComponent(state.root)}&name=${encodeURIComponent(name)}` +
      `&file=${encodeURIComponent(file)}&offset=${offset}`;
    const payload = await hooks.api(query);
    if (state.selected !== name || state.logName !== file || state.logOffset !== offset) {
      return;
    }
    if (payload.content) {
      state.logTail += payload.content;
    }
    state.logOffset = payload.next_offset || state.logOffset;
    renderLog();
  } catch (error) {
    if (state.selected !== name) {
      return;
    }
    $("logView").textContent = `读取日志失败：${error.message}`;
  }
}

export function renderLog() {
  const view = $("logView");
  const level = $("logLevel").value;
  const needle = ($("logSearch").value || "").trim();
  const ansiPattern = new RegExp(`${String.fromCharCode(0x1b)}\\[[0-9;]*m`, "g");
  const lines = state.logTail.replace(ansiPattern, "").split("\n");
  view.innerHTML = lines
    .map((line) => {
      if (level && !new RegExp(`"level": ?"${level}"|\\b${level}\\b`).test(line)) {
        return "";
      }
      let html = escapeHtml(line);
      if (needle) {
        html = html.replaceAll(escapeHtml(needle), `<span class="ln-hit">${escapeHtml(needle)}</span>`);
      }
      const klass = /"level": ?"E"|\[error\]|\bERROR\b|Traceback/.test(line)
        ? "ln-error"
        : /"level": ?"W"|\[warn\]|\bWARN/.test(line)
          ? "ln-warn"
          : "";
      return `<div class="${klass}">${html || "&nbsp;"}</div>`;
    })
    .join("");
  if ($("followLog").checked) {
    view.scrollTop = view.scrollHeight;
  }
}

registerHooks({
  resetGameReplay,
  renderGameReplay,
  loadGameReplay,
  selectRun,
  loadDetail,
  completeReport,
  retainedSnapshot,
  evaluationOnly,
  runHeadline,
  renderRunFocus,
  attemptOutcome,
  metricDifference,
  versionScores,
  revealReviewedAttempt,
  renderVersionReview,
  renderDetail,
  updateCard,
  evaluationLabel,
  currentRound,
  activeEvaluations,
  pipelineStages,
  renderPipeline,
  callRecordKey,
  loadCallRecord,
  renderCalls,
  renderTimeline,
  evaluationQuantity,
  labelResultCells,
  renderEvaluations,
  renderAttempts,
  renderLogOptions,
  loadLog,
  renderLog,
});
