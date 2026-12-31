// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Overview loading, ticker, scenario marks, recent summaries, multi-run selection and comparison.

import { hooks, registerHooks } from "../hooks.js";
import { state } from "../state/store.js";
import { $, escapeHtml } from "../ui/dom.js";
import {
  fmtMetrics,
  fmtTime,
  fmtTimeFull,
  fmtTokens,
  formatMetric,
  metricDefinitionForValue,
} from "../utils/format.js";

export function loadOverview() {
  if (!state.root) {
    return;
  }
  if (!state.overviewLoading) {
    const request = fetchOverview().finally(() => {
      if (state.overviewLoading === request) {
        state.overviewLoading = null;
      }
    });
    state.overviewLoading = request;
  }
  return state.overviewLoading;
}

export async function fetchOverview() {
  const root = state.root;
  const workspace = state.workspaceRequest;
  try {
    const payload = await hooks.api(
      `/api/overview?root=${encodeURIComponent(root)}&limit=${state.legacyOverview ? 200 : 5}`,
    );
    if (state.root !== root || state.workspaceRequest !== workspace) {
      return;
    }
    state.overview = payload;
    $("overviewWarning").hidden = true;
    if (state.runsLoaded || state.runs.length || state.runsError) {
      hooks.renderRuns();
    }
  } catch (error) {
    if (state.root !== root || state.workspaceRequest !== workspace) {
      return;
    }
    $("overviewWarning").hidden = false;
    $("overviewWarning").textContent =
      `近期成绩与趋势刷新失败${state.overview ? "，保留上次数据" : ""}。${error.message}`;
  }
}

export function overviewGroups(counts) {
  const groups = { running: 0, completed: 0, failed: 0, other: 0 };
  for (const [status, count] of Object.entries(counts)) {
    groups[hooks.runGroup(status)] += count;
  }
  return groups;
}

export function renderTicker(matches = hooks.searchedRuns()) {
  const loaded = state.runsLoaded || state.runs.length > 0;
  const groups = { running: 0, completed: 0, failed: 0, other: 0 };
  for (const row of matches) {
    groups[hooks.runGroup(row.status)] += 1;
  }
  $("tickTotal").textContent = loaded ? matches.length : "—";
  for (const [key, count] of Object.entries(groups)) {
    $(`tick${key[0].toUpperCase()}${key.slice(1)}`).textContent = loaded ? count : "—";
  }
  document.querySelectorAll("button[data-run-status]").forEach((button) => {
    button.setAttribute("aria-pressed", String(state.runStatus === button.dataset.runStatus));
  });
  const overview = state.runProjects?.length ? null : state.overview;
  const stats = overviewGroups(overview?.counts || {});
  const recent = (overview?.board || []).slice(0, 5);
  const evals = recent.reduce((sum, row) => sum + (row.evaluations ?? row.series?.length ?? 0), 0);
  const recentText = recent.length ? `最近 ${recent.length} 项共 ${evals} 次评测。` : "";
  $("workspaceStats").textContent = overview
    ? `工作区快照（最近 400 项以内，不额外扫描已结束容器）共 ${overview.total} 项，` +
      `运行中 ${stats.running}、已结束 ${stats.completed}、失败或中断 ${stats.failed}、其他 ${stats.other}。` +
      recentText
    : "";
  const stamp = overview?.generated_at ? `快照更新于 ${fmtTime(overview.generated_at)}` : "";
  $("overviewTime").textContent = overview?.overview_refreshing ? `${stamp} · 正在更新` : stamp;
}

export function emptyLab() {
  return '还没有实验记录 <a href="#/new?case=searchqa-harness&variant=baseline">快速体验 SearchQA →</a>';
}

export function scenarioMark(scenario) {
  const [kind, path] = /search|qa/i.test(scenario)
    ? ["search", "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6M7 9h6m-6 3h3"]
    : /paper|doc/i.test(scenario)
      ? ["paper", "M5 3h9l5 5v13H5zM14 3v6h5M9 12h6m-6 4h4"]
      : /arena|game/i.test(scenario)
        ? ["arena", "M8 6h8q3 0 4 4l2 8q-1 4-6-1H8q-5 5-6 1l2-8q1-4 4-4Zm-2 6h4m-2-2v4m7-3h.5M17 13h.5"]
        : ["general", "M3 7l9-5 9 5-9 5zM3 12l9 5 9-5M3 17l9 5 9-5"];
  return `<span class="scenario-mark ${kind}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg></span>`;
}

export function recentConfig(row) {
  const config = row.config || {};
  const counts = config.counts || {};
  const hasCounts = ["train", "val", "test"].some((key) => counts[key] !== null && counts[key] !== undefined);
  const sampleText = hasCounts
    ? `样本 Train/Validation/Test ${["train", "val", "test"].map((key) => counts[key] ?? "—").join("/")}`
    : false;
  const parameters = [
    `场景 ${config.scenario_label || config.scenario || "未记录"}`,
    config.method && `方法 ${config.method.toUpperCase()}`,
    sampleText,
    config.max_attempts !== null && config.max_attempts !== undefined && `最大尝试 ${config.max_attempts}`,
    config.token_limit !== null && config.token_limit !== undefined && `Token 预算 ${fmtTokens(config.token_limit)}`,
  ].filter((value) => value);
  const stageLabels = {
    select: "选择",
    rollout: "采样",
    diagnose: "诊断",
    optimize: "变异",
    filter: "护栏",
    gate: "准入",
  };
  const operators = Object.entries(stageLabels)
    .filter(([stage]) => config.operators?.[stage])
    .map(([stage, label]) => `${label} ${config.operators[stage]}`);
  const test = fmtMetrics(row.test, config.metric_definitions);
  const measurement = recordMeasurement(row, "val");
  const score = row.score_pending
    ? "当前保留版本待测评"
    : row.selected_version && measurement
      ? `当前保留版本评分 ${measurement.text}`
      : "";
  const notes = [
    score,
    test !== "-" && `测试评估 ${test}`,
    row.image || config.image,
    row.updated_at && `更新 ${fmtTimeFull(row.updated_at)}`,
    row.error,
  ].filter(Boolean);
  return [...parameters, ...operators, ...notes].map((text) => `<span>${escapeHtml(text)}</span>`).join("");
}

export function recordMeasurement(row, split) {
  const metrics = row[split] || {};
  const keys = Object.keys(metrics).filter((key) => Number.isFinite(metrics[key]));
  const primary = row.config?.primary_metric;
  const key = primary || (keys.length === 1 ? keys[0] : null);
  if (key && Number.isFinite(metrics[key])) {
    const value = metrics[key];
    const def = metricDefinitionForValue(row.config?.metric_definitions, key, value);
    return { label: key === "correct" ? "正确率" : def.label || key, text: formatMetric(value, def) };
  }
  // Older summaries may contain only a scalar. Never infer its unit from a different metric.
  if (
    split === "val" &&
    (!primary || !keys.length) &&
    row.selected_version &&
    !row.score_pending &&
    Number.isFinite(row.score)
  ) {
    const def = metricDefinitionForValue(row.config?.metric_definitions, primary, row.score);
    return { label: def.label || primary || "评分", text: formatMetric(row.score, def) };
  }
  return null;
}

export function recentScore(row) {
  const test = recordMeasurement(row, "test");
  const measurement = test || recordMeasurement(row, "val");
  if (!measurement) {
    return `<span class="recent-score">${row.score_pending ? "待测评" : "—"}</span>`;
  }
  const label = `${test ? "Test" : "Val"} · ${measurement.label}`;
  return (
    `<span class="recent-score"><strong>${escapeHtml(measurement.text)}</strong>` +
    `<small title="${escapeHtml(label)}">${escapeHtml(label)}</small></span>`
  );
}

export function recentTrend(row) {
  const trend = row.trend || {};
  const values = (trend.values || []).filter(Number.isFinite);
  if (!values.length) {
    return '<span class="recent-trend" aria-label="暂无趋势数据">—</span>';
  }
  const splits = { val: "验证集", train: "训练集", test: "测试集" };
  const label = [
    row.selected_version && "保留版本",
    splits[trend.split] || trend.split,
    trend.definition?.label || trend.metric,
  ]
    .filter(Boolean)
    .join(" · ");
  const plot =
    values.length > 1
      ? hooks.sparkline(values, 108, 26, "currentColor")
      : '<circle cx="54" cy="13" r="2.5" fill="currentColor"/>';
  const caption = [row.selected_version && "保留版本", splits[trend.split] || trend.split].filter(Boolean).join(" · ");
  return (
    `<span class="recent-trend" title="${escapeHtml(label)}">` +
    `<svg viewBox="-3 -3 114 32" role="img" aria-label="${escapeHtml(label)}">${plot}</svg>` +
    `<small>${escapeHtml(caption || label)}</small></span>`
  );
}

export function renderCompareSelection() {
  const count = state.comparePicked.size;
  $("compareToggle").setAttribute("aria-pressed", String(state.compareMode));
  $("compareToggle").textContent = state.compareMode ? "退出多选" : "对比实验";
  $("compareSelection").hidden = !state.compareMode;
  const project = state.runProjects?.find((item) => item.root === state.compareRoot);
  const summary = count ? `${project ? project.name + " · " : ""}已选 ${count} / 10` : "选择 2–10 项实验";
  if ($("compareCount").textContent !== summary) {
    $("compareCount").textContent = summary;
  }
  $("compareClear").disabled = !count;
  $("compareStart").disabled = count < 2 || count > 10;
  const html = Array.from(state.comparePicked, (name, index) => {
    const label = escapeHtml(name);
    return (
      `<button type="button" data-name="${label}" title="${label}" aria-label="移除 ${label}">` +
      `<b>${String.fromCharCode(65 + index)}</b><span>${label}</span>×</button>`
    );
  }).join("");
  hooks.updateLabRows($("comparePickedList"), html);
}

export function toggleCompareRun(row) {
  const name = row.dataset.name;
  const root = row.dataset.root || state.compareRoot || state.root;
  if (state.comparePicked.size && root !== (state.compareRoot || state.root)) {
    return hooks.toast("请选择同一项目的实验进行对比，切换项目前请清空已选实验。", "warn");
  }
  state.compareRoot = root;
  if (state.comparePicked.has(name)) {
    state.comparePicked.delete(name);
  } else if (state.comparePicked.size >= 10) {
    return hooks.toast("最多可选 10 个实验", "warn");
  } else {
    state.comparePicked.add(name);
  }
  hooks.renderRuns();
}

export function openComparison() {
  if (state.comparePicked.size < 2 || state.comparePicked.size > 10) {
    return;
  }
  const params = new URLSearchParams();
  state.comparePicked.forEach((name) => {
    params.append("run", name);
  });
  const href = hooks.workspaceRoute(`#/compare?${params}`, state.compareRoot);
  if (href.startsWith("#")) location.hash = href;
  else location.assign(href);
}

export const COMPARE_COLORS = Array.from({ length: 10 }, (_, index) => `var(--chart-${index + 1})`);

export function comparisonGroup(row) {
  return JSON.stringify(row.scenario && row.scoring ? [row.scenario, row.scoring] : [row.name]);
}

export function comparisonMetrics(records) {
  return [
    ...new Set(
      records.flatMap((metrics) =>
        Object.entries(metrics || {})
          .filter(([, value]) => Number.isFinite(value))
          .map(([key]) => key),
      ),
    ),
  ];
}

export function comparisonOptions(id, options, reset = false) {
  const control = $(id);
  const previous = control.value;
  control.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
  if (!reset && options.some(([value]) => value === previous)) {
    control.value = previous;
  }
  control.disabled = options.length < 2;
}

export async function loadComparison(names, request) {
  const message = $("compareMessage");
  const content = $("compareContent");
  content.hidden = true;
  message.hidden = true;
  const invalidName = (name) => !/^[a-z0-9][a-z0-9._-]*(?:\/[a-z0-9][a-z0-9._-]*)?$/.test(name);
  if (names.length < 2 || names.length > 10 || names.some(invalidName)) {
    message.textContent = "请在实验记录中选择 2–10 条有效记录。";
    message.hidden = false;
    return;
  }
  state.compareMode = true;
  state.compareRoot = state.root;
  state.comparePicked = new Set(names);
  try {
    const query = `/api/compare?root=${encodeURIComponent(state.root)}&names=${encodeURIComponent(names.join(","))}`;
    const payload = await hooks.api(query);
    if (state.routeRequest !== request) {
      return;
    }
    const rows = payload.runs || [];
    if (rows.some((row) => !Array.isArray(row.val_series))) {
      throw new Error("请重新启动 Lab 服务，以载入新版对比服务。");
    }
    const failures = (payload.errors || []).map(({ name, error }) => `${name}：${error}`);
    if (rows.length < names.length - failures.length) {
      throw new Error("请重新启动 Lab 服务，以加载完整的对比结果。");
    }
    message.textContent = failures.join("；") || (rows.length < 2 ? "可读取的实验少于两条。" : "");
    message.hidden = !message.textContent;
    if (rows.length < 2) {
      return;
    }
    state.compare = rows.map((row, index) => ({ ...row, color: COMPARE_COLORS[index], group: comparisonGroup(row) }));
    const groups = new Map(
      state.compare.map((row) => [row.group, row.scoring ? `${row.scenario} · ${row.scoring}` : row.name]),
    );
    comparisonOptions("compareScope", [...groups], true);
    $("compareScopeField").hidden = groups.size < 2;
    $("allMetrics").checked = false;
    renderComparisonCharts(true);
    content.hidden = false;
  } catch (error) {
    if (state.routeRequest !== request) {
      return;
    }
    message.textContent = error.message;
    message.hidden = false;
  }
}

export function compatibleMetric(a, b) {
  return ["format", "unit", "direction"].every((key) => (a?.[key] || "") === (b?.[key] || ""));
}

export function renderPairSummary(rows) {
  const panel = $("pairSummary");
  panel.hidden = true;
  if (rows.length !== 2) {
    return;
  }
  const [a, b] = rows;
  const key = $("compareTestMetric").value;
  const definition = a.metric_definitions?.[key];
  if (
    !a.scenario ||
    !a.scoring ||
    comparisonGroup(a) !== comparisonGroup(b) ||
    !compatibleMetric(definition, b.metric_definitions?.[key]) ||
    !rows.every((row) => Number.isFinite(row.test?.[key]))
  ) {
    return;
  }
  const direction = { minimize: "越低越好", maximize: "越高越好" }[definition?.direction];
  const delta = hooks.metricDifference(a.test[key], b.test[key], definition);
  const item = (row, label) =>
    `<div class="pair-run"><span>${label} · ${escapeHtml(row.name)}</span>` +
    `<strong>${escapeHtml(formatMetric(row.test[key], definition))}</strong></div>`;
  const directionSuffix = direction ? ` · ${direction}` : "";
  panel.innerHTML =
    `<div class="pair-values">${item(a, "A")}${item(b, "B")}` +
    `<div class="pair-delta"><span>${escapeHtml(definition?.label || key)} · B − A${directionSuffix}</span>` +
    `<strong>${escapeHtml(delta)}</strong></div></div>` +
    "<p>按选取顺序比较 Test。请核对模型、初始版本、测试集与评分协议是否一致。</p>";
  panel.hidden = false;
}

export function renderComparisonTable(rows) {
  const keys = comparisonMetrics(rows.map((row) => row.test));
  const secondary = (key) =>
    rows.every((row) => !Number.isFinite(row.test?.[key]) || row.metric_definitions?.[key]?.visibility === "detail");
  const selected = $("compareTestMetric").value;
  $("allMetricsLabel").hidden = !keys.some(secondary);
  const metrics = keys.filter((key) => key === selected || $("allMetrics").checked || !secondary(key));
  const header = metrics
    .map((metric) => {
      const label = rows.find((row) => row.metric_definitions?.[metric])?.metric_definitions[metric].label;
      return `<th scope="col">${escapeHtml(label || metric)}</th>`;
    })
    .join("");
  const body = rows
    .map((row) => {
      const peers = rows.filter((other) => other.group === row.group);
      const scores = metrics
        .map((metric) => {
          const score = row.test?.[metric];
          const values = peers.map((peer) => peer.test?.[metric]).filter(Number.isFinite);
          const definition = row.metric_definitions?.[metric];
          const preferred = definition?.direction === "minimize" ? Math.min : Math.max;
          const best =
            values.length > 1 &&
            score === preferred(...values) &&
            peers.every((peer) => compatibleMetric(definition, peer.metric_definitions?.[metric]));
          const formatted = escapeHtml(formatMetric(score, definition));
          return `<td>${best ? `<strong class="comparison-best">${formatted}</strong>` : formatted}</td>`;
        })
        .join("");
      const budget = Number.isFinite(row.token_limit) ? fmtTokens(row.token_limit) : row.scoring ? "不限" : "—";
      const tokens = Number.isFinite(row.tokens)
        ? fmtTokens(row.tokens) + (row.usage_incomplete ? "（部分）" : "")
        : "—";
      const settings = [row.scenario_label || row.scenario, row.scoring, row.method?.toUpperCase()]
        .filter(Boolean)
        .join(" · ");
      return (
        `<tr><th scope="row"><a href="${escapeHtml(hooks.runRoute(row.name))}">${escapeHtml(row.name)}</a>` +
        `<span>${escapeHtml(settings)}</span></th>${scores}<td>${tokens}</td><td>${budget}</td></tr>`
      );
    })
    .join("");
  const emptyNote = metrics.length ? "" : '<p class="meta">所选实验暂无完整 Test 成绩。</p>';
  $("compareTable").innerHTML =
    `<table><thead><tr><th scope="col">实验</th>${header}` +
    `<th scope="col">实际 Token</th><th scope="col">Token 预算</th></tr></thead>` +
    `<tbody>${body}</tbody></table>${emptyNote}`;
  hooks.labelResultCells($("compareTable"));
}

export function renderComparisonCharts(reset = false) {
  const all = state.compare || [];
  const rows = all.filter((row) => row.group === $("compareScope").value);
  const options = (records) =>
    comparisonMetrics(records)
      .sort((a, b) => Number(b === rows[0]?.primary_metric) - Number(a === rows[0]?.primary_metric))
      .map((key) => [key, rows[0]?.metric_definitions?.[key]?.label || key]);
  comparisonOptions("compareTestMetric", options(rows.map((row) => row.test)), reset);
  comparisonOptions(
    "compareValMetric",
    options(rows.flatMap((row) => row.val_series.map((item) => item.metrics))),
    reset,
  );
  const testKey = $("compareTestMetric").value;
  renderPairSummary(all);
  renderComparisonTable(all);
  $("compareCaution").hidden = all.length !== 2 || !$("pairSummary").hidden;
  $("compareCaution").textContent = "两条记录需具备相同场景、评分协议与指标单位，并都有完整 Test 成绩，才显示差值。";
  const valKey = $("compareValMetric").value;
  const points = rows
    .filter((row) => Number.isFinite(row.tokens) && Number.isFinite(row.test?.[testKey]))
    .map((row) => ({
      row,
      points: [
        {
          x: row.tokens,
          y: row.test[testKey],
          label: `${fmtTokens(row.tokens)} Token${row.usage_incomplete ? "（部分）" : ""}`,
        },
      ],
    }));
  const val = rows.map((row) => ({
    row,
    points: row.val_series.map((item, index) => ({
      x: index + 1,
      y: item.metrics[valKey],
      label: item.id || `第 ${index + 1} 次 Validation`,
    })),
  }));
  const rounds = Math.max(1, ...rows.map((row) => row.val_series.length));
  const maxTokens = Math.max(1, ...points.map((item) => item.points[0].x));
  renderComparisonPlot("compareScatter", points, testKey, "实际 Token", 0, maxTokens, false);
  renderComparisonPlot("compareVal", val, valKey, "Validation 轮次", 1, rounds, true);
}

export function renderComparisonPlot(id, series, metric, xLabel, minimumX, maximumX, line) {
  const node = $(id);
  const values = series.flatMap(({ points }) => points.map(({ y }) => y).filter(Number.isFinite));
  if (!values.length) {
    node.innerHTML = '<p class="empty">暂无可绘制的数据</p>';
    return;
  }
  let low = Math.min(...values);
  let high = Math.max(...values);
  const margin = Math.max((high - low) * 0.08, Math.abs(high) * 0.01, 0.001);
  low -= margin;
  high += margin;
  const compact = window.matchMedia?.("(max-width: 650px)").matches;
  const width = compact ? 390 : 890;
  const left = 82;
  const right = width - 42;
  const top = 20;
  const bottom = 266;
  const x = (value) =>
    minimumX === maximumX ? (left + right) / 2 : left + ((value - minimumX) / (maximumX - minimumX)) * (right - left);
  const y = (value) => bottom - ((value - low) / (high - low)) * (bottom - top);
  const ticksY = Array.from({ length: 5 }, (_, i) => low + (i / 4) * (high - low));
  const intervals = compact ? 2 : 5;
  const ticksX = [
    ...new Set(
      Array.from({ length: intervals + 1 }, (_, i) => Math.round(minimumX + (i / intervals) * (maximumX - minimumX))),
    ),
  ];
  const tick = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 4 });
  const definition = series[0]?.row.metric_definitions?.[metric];
  const tickY =
    definition?.format === "percent"
      ? new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 2 })
      : tick;
  const axis =
    ticksY
      .map(
        (v) =>
          `<line x1="${left}" x2="${right}" y1="${y(v)}" y2="${y(v)}" class="chart-grid"/>` +
          `<text x="${left - 10}" y="${y(v)}" text-anchor="end" dominant-baseline="central">${tickY.format(v)}</text>`,
      )
      .join("") +
    ticksX.map((v) => `<text x="${x(v)}" y="${bottom + 24}" text-anchor="middle">${tick.format(v)}</text>`).join("");
  const visible = series.filter(({ points }) => points.some(({ y: score }) => Number.isFinite(score)));
  const drawing = visible
    .map(({ row, points }) => {
      const actual = points.filter(({ y: score }) => Number.isFinite(score));
      const last = actual.at(-1);
      const path = points
        .map((p, i) =>
          !Number.isFinite(p.y) ? "" : `${Number.isFinite(points[i - 1]?.y) ? "L" : "M"}${x(p.x)},${y(p.y)}`,
        )
        .join(" ");
      const padding =
        last.x < maximumX
          ? `<path d="M${x(last.x)},${y(last.y)} H${x(maximumX)}" stroke="${row.color}" class="comparison-line comparison-padding" />`
          : "";
      const trend = line ? `<path d="${path}" stroke="${row.color}" class="comparison-line" />${padding}` : "";
      const dots = actual
        .map((p) => {
          const title = escapeHtml(`${row.name} · ${p.label} · ${p.y}`);
          return `<circle cx="${x(p.x)}" cy="${y(p.y)}" r="${line ? 4 : 7}" fill="${row.color}" tabindex="0" aria-label="${title}"><title>${title}</title></circle>`;
        })
        .join("");
      return trend + dots;
    })
    .join("");
  const legend = visible
    .map(
      ({ row }) =>
        `<span><i style="background:${row.color}"></i>${escapeHtml([row.method?.toUpperCase(), row.name].filter(Boolean).join(" · "))}</span>`,
    )
    .join("");
  node.innerHTML =
    `<div class="comparison-plot"><svg viewBox="0 0 ${width} 330" role="img" aria-label="${escapeHtml(`${xLabel}与 ${metric}`)}">` +
    `${axis}<path class="chart-axis" d="M${left},${top} V${bottom} H${right}" fill="none" />` +
    `<text x="${(left + right) / 2}" y="317" text-anchor="middle">${xLabel}</text>` +
    `<text x="14" y="${(top + bottom) / 2}" text-anchor="middle" transform="rotate(-90 14 ${(top + bottom) / 2})">${escapeHtml(definition?.label || metric)}</text>` +
    `${drawing}</svg></div><div class="comparison-legend">${legend}</div>`;
}

registerHooks({
  loadOverview,
  fetchOverview,
  overviewGroups,
  renderTicker,
  emptyLab,
  scenarioMark,
  recentConfig,
  recordMeasurement,
  recentScore,
  recentTrend,
  renderCompareSelection,
  toggleCompareRun,
  openComparison,
  comparisonGroup,
  comparisonMetrics,
  comparisonOptions,
  loadComparison,
  compatibleMetric,
  renderPairSummary,
  renderComparisonTable,
  renderComparisonCharts,
  renderComparisonPlot,
});
