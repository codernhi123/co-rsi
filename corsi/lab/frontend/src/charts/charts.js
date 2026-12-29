// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// SVG sparklines, interactive score charts, evolution tree, and group series views.

import { registerHooks } from "../hooks.js";
import { COLORS, SPLIT_COLORS, state } from "../state/store.js";
import { $, escapeHtml } from "../ui/dom.js";
import { METRIC_NUMBER } from "../utils/format.js";

export function sparkline(values, width, height, color) {
  const clean = (values || []).filter((value) => typeof value === "number");
  if (clean.length < 2) {
    return "";
  }
  const min = Math.min(...clean);
  const max = Math.max(...clean);
  const span = max - min || 1;
  const step = width / (clean.length - 1);
  const points = clean.map((value, index) => {
    const x = (index * step).toFixed(1);
    const y = (height - ((value - min) / span) * (height - 4) - 2).toFixed(1);
    return `${x},${y}`;
  });
  return `<polyline points="${points.join(" ")}" fill="none" stroke="${color || COLORS.accent}" stroke-width="1.3"
    stroke-linejoin="round" stroke-linecap="round" opacity="0.9" />`;
}

export let selectedScoreSplit = null;
export let selectedGroupAgent = null;

export function getSelectedScoreSplit() {
  return selectedScoreSplit;
}

export function setSelectedScoreSplit(value) {
  selectedScoreSplit = value;
}

export function getSelectedGroupAgent() {
  return selectedGroupAgent;
}

export function setSelectedGroupAgent(value) {
  selectedGroupAgent = value;
}

// Keep the viewport separate from chart data so automatic refresh preserves the view.
export const scoreViewport = { scale: 1, x: 0, y: 0, width: 720, height: 340, owner: null, drag: null };

export function applyScoreViewport(svg) {
  const v = scoreViewport;
  const w = v.width / v.scale;
  const h = v.height / v.scale;
  v.x = w > v.width ? (v.width - w) / 2 : Math.max(0, Math.min(v.x, v.width - w));
  v.y = h > v.height ? (v.height - h) / 2 : Math.max(0, Math.min(v.y, v.height - h));
  svg.setAttribute("viewBox", `${v.x} ${v.y} ${w} ${h}`);
  $("chartZoomLevel").textContent = `${Math.round(v.scale * 100)}%`;
  $("chartZoomOut").disabled = v.scale <= 0.5;
  $("chartZoomIn").disabled = v.scale >= 8;
}

export function zoomScoreChart(svg, factor, anchorX = 0.5, anchorY = 0.5) {
  const v = scoreViewport;
  const next = Math.max(0.5, Math.min(8, v.scale * factor));
  v.x += v.width * (1 / v.scale - 1 / next) * anchorX;
  v.y += v.height * (1 / v.scale - 1 / next) * anchorY;
  v.scale = next;
  $("evolutionTooltip").hidden = true;
  applyScoreViewport(svg);
}

export function prepareScoreViewport(svg) {
  const owner = `${state.detail?.name || ""}:${state.detail?.optimization_flow || ""}`;
  if (scoreViewport.owner !== owner) {
    Object.assign(scoreViewport, { owner, scale: 1, x: 0, y: 0, drag: null });
    applyScoreViewport(svg);
    if (svg.parentElement) {
      svg.parentElement.scrollLeft = 0;
    }
  }
  if (svg.dataset.zoomReady) {
    return;
  }
  svg.dataset.zoomReady = "true";
  svg.setAttribute("tabindex", "0");
  $("chartZoomIn").onclick = () => zoomScoreChart(svg, 1.25);
  $("chartZoomOut").onclick = () => zoomScoreChart(svg, 0.8);
  $("chartZoomReset").onclick = () => {
    Object.assign(scoreViewport, { scale: 1, x: 0, y: 0 });
    applyScoreViewport(svg);
    if (svg.parentElement) {
      svg.parentElement.scrollLeft = 0;
    }
  };
  svg.addEventListener(
    "wheel",
    (e) => {
      if (!e.ctrlKey || !e.deltaY) {
        return;
      }
      e.preventDefault();
      const r = svg.getBoundingClientRect();
      zoomScoreChart(
        svg,
        e.deltaY < 0 ? 1.15 : 1 / 1.15,
        Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)),
        Math.max(0, Math.min(1, (e.clientY - r.top) / r.height)),
      );
    },
    { passive: false },
  );
  svg.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) {
      return;
    }
    scoreViewport.drag = {
      id: e.pointerId,
      px: e.clientX,
      py: e.clientY,
      x: scoreViewport.x,
      y: scoreViewport.y,
      scroll: svg.parentElement?.scrollLeft || 0,
    };
    svg.setPointerCapture(e.pointerId);
    svg.classList.add("chart-panning");
  });
  svg.addEventListener("pointermove", (e) => {
    const v = scoreViewport;
    const drag = v.drag;
    if (!drag || drag.id !== e.pointerId) {
      return;
    }
    const r = svg.getBoundingClientRect();
    v.x = drag.x - ((e.clientX - drag.px) * v.width) / v.scale / r.width;
    v.y = drag.y - ((e.clientY - drag.py) * v.height) / v.scale / r.height;
    if (v.scale <= 1 && svg.parentElement) {
      svg.parentElement.scrollLeft = drag.scroll - (e.clientX - drag.px);
    }
    $("evolutionTooltip").hidden = true;
    applyScoreViewport(svg);
  });
  const release = () => {
    scoreViewport.drag = null;
    svg.classList.remove("chart-panning");
  };
  svg.addEventListener("pointerup", release);
  svg.addEventListener("pointercancel", release);
  svg.addEventListener("lostpointercapture", release);
  svg.addEventListener("keydown", (e) => {
    if (e.target !== svg) {
      return;
    }
    if (["+", "=", "-", "0"].includes(e.key)) {
      e.preventDefault();
      if (e.key === "0") {
        $("chartZoomReset").onclick();
      } else {
        zoomScoreChart(svg, e.key === "-" ? 0.8 : 1.25);
      }
    }
  });
}

export function setScoreViewBox(svg, width, height) {
  prepareScoreViewport(svg);
  const v = scoreViewport;
  // Preserve the relative position when new rounds increase the chart width.
  v.x *= width / v.width;
  v.y *= height / v.height;
  v.width = width;
  v.height = height;
  applyScoreViewport(svg);
}

export function renderDetailScore(evaluations) {
  const chartScoreEl = $("chartScore");
  prepareScoreViewport(chartScoreEl);
  const treeMode = state.detail?.optimization_flow === "tree_exploration";
  $("scoreVal").hidden = !treeMode && Boolean(state.detail?.group_series?.length);
  $("scoreTrain").hidden = $("scoreVal").hidden;
  $("chartScoreTitle").textContent = treeMode ? "版本演化树" : "评测得分趋势";
  chartScoreEl.classList.toggle("evolution-tree", treeMode);
  if (treeMode) {
    renderEvolutionTree(chartScoreEl, state.detail.evolution_tree || { nodes: [] });
    return;
  }
  $("evolutionTooltip").hidden = true;
  if (chartScoreEl.style) {
    chartScoreEl.style.height = "";
    chartScoreEl.style.minWidth = "";
  }
  const groupChart = Boolean(state.detail?.group_series?.length);
  $("scoreVal").hidden = groupChart;
  $("scoreTrain").hidden = groupChart;
  if (groupChart) {
    renderGroupScoreChart(chartScoreEl, state.detail.group_series);
    return;
  }
  const usable = evaluations.filter((item) => item.complete !== false && !item.is_showcase);
  const split = selectedScoreSplit || (usable.some((item) => item.split === "val") ? "val" : "train");
  const series = usable.filter((item) => item.split === split);
  const metric = [
    state.detail?.config?.primary_metric,
    ...series.flatMap((item) => Object.keys(item.metrics || {})),
  ].find((key) => series.some((item) => Number.isFinite(item.metrics?.[key])));
  $("scoreVal").setAttribute("aria-pressed", String(split === "val"));
  $("scoreTrain").setAttribute("aria-pressed", String(split === "train"));
  renderScoreChart(chartScoreEl, series, split, metric);
}

export function positionEvolutionTooltip(tooltip, px, py, viewportWidth, viewportHeight) {
  const w = tooltip.offsetWidth || 300;
  const h = tooltip.offsetHeight || 230;
  const gap = 16;
  const pad = 12;
  let left = px + gap;
  let top = py + gap;
  if (left + w > viewportWidth - pad) {
    left = px - w - gap;
  }
  if (top + h > viewportHeight - pad) {
    top = py - h - gap;
  }
  tooltip.style.left = `${Math.max(pad, Math.min(left, viewportWidth - w - pad))}px`;
  tooltip.style.top = `${Math.max(pad, Math.min(top, viewportHeight - h - pad))}px`;
}

export function renderEvolutionTree(svg, tree) {
  const split = selectedScoreSplit || "val";
  const metric = tree.primary_metric || "score";
  $("scoreVal").setAttribute("aria-pressed", String(split === "val"));
  $("scoreTrain").setAttribute("aria-pressed", String(split === "train"));
  const nodes = (tree.nodes || []).map((n) => {
    const match = /(?:^attempt-|^round-)(\d+)/.exec(n.evolution_round || n.node_id);
    const round = n.node_id === "root" ? 0 : match ? Number(match[1]) + 1 : null;
    const reports = (n.evaluations || []).filter(
      (e) =>
        e.split === split &&
        e.complete !== false &&
        (!e.snapshot_id || e.snapshot_id === n.snapshot_id) &&
        Number.isFinite(e.metrics?.[metric]),
    );
    return { ...n, round, score: reports.length ? reports[reports.length - 1].metrics[metric] : null };
  });
  const signature = JSON.stringify([svg.clientWidth || 720, split, tree]);
  if (svg.dataset.signature === signature) {
    return;
  }
  svg.dataset.signature = signature;
  const tooltip = $("evolutionTooltip");
  tooltip.hidden = true;
  const maxRound = Math.max(1, ...nodes.map((n) => n.round || 0));
  const width = Math.max(svg.clientWidth || 720, 100 + maxRound * 95);
  const height = 360;
  const left = 72;
  const right = width - 28;
  const top = 32;
  const bottom = height - 55;
  setScoreViewBox(svg, width, height);
  if (svg.style) {
    svg.style.height = `${height}px`;
    svg.style.minWidth = `${width}px`;
  }
  const plotted = nodes.filter((n) => Number.isFinite(n.score) && Number.isFinite(n.round));
  const byId = new Map(plotted.map((n) => [n.node_id, n]));
  const allById = new Map(nodes.map((n) => [n.node_id, n]));
  const branches = nodes.filter(
    (n) => n.node_id !== "root" && (!n.parent_node_id || n.parent_node_id === "root" || !allById.has(n.parent_node_id)),
  );
  const lineage = (n) => {
    let current = n;
    const seen = new Set();
    while (allById.has(current.parent_node_id) && current.parent_node_id !== "root" && !seen.has(current.node_id)) {
      seen.add(current.node_id);
      current = allById.get(current.parent_node_id);
    }
    return current.node_id;
  };
  const color = (n) => {
    if (n.node_id === "root") {
      return "var(--ink-3, #64748b)";
    }
    const index = Math.max(
      0,
      branches.findIndex((b) => b.node_id === lineage(n)),
    );
    return index < 10 ? `var(--chart-${index + 1})` : `hsl(${(index * 137.508) % 360} 65% 46%)`;
  };

  let low = plotted.length ? Math.min(...plotted.map((n) => n.score)) : 0;
  let high = plotted.length ? Math.max(...plotted.map((n) => n.score)) : 1;
  const margin = high === low ? Math.max(1, Math.abs(high) * 0.05) : (high - low) * 0.12;
  low -= margin;
  high += margin;
  const x = (n) => left + (n.round / maxRound) * (right - left);
  const y = (n) => bottom - ((n.score - low) / (high - low)) * (bottom - top);
  const statusMap = {
    root: "初始父本",
    admitted: "已保留",
    promoted: "已晋升",
    evaluated: "已完成训练评估",
    failed: "失败",
    rejected_filter: "筛选未通过",
    rejected_gate: "未保留",
    no_change: "无改动",
    running: "进行中",
  };
  const statusName = (n) => statusMap[n.status] || n.status;
  const label = (n) =>
    n.node_id === "root"
      ? "初始父本"
      : n.node_id.replace(
          /^attempt-(\d+)-branch-(\d+)$/,
          (_, r, b) => `第 ${Number(r) + 1} 轮 · 分支 ${Number(b) + 1}`,
        );
  const score = (n) => (Number.isFinite(n.score) ? METRIC_NUMBER.format(n.score) : "待测评");
  const selected = (n) => Boolean(n.snapshot_id) && n.snapshot_id === tree.selected_version;
  const hoverDetails = (n) =>
    [
      label(n),
      `${split} ${metric}：${score(n)}`,
      `父代：${allById.has(n.parent_node_id) ? label(allById.get(n.parent_node_id)) : "无"}`,
      statusName(n) + (n.committed ? "" : " · 待提交"),
      `版本：${n.snapshot_id || "尚未交付"}`,
      n.reason,
    ]
      .filter(Boolean)
      .join("\n");

  const grid = [0, 0.25, 0.5, 0.75, 1]
    .map((t) => {
      const value = low + t * (high - low);
      const py = bottom - t * (bottom - top);
      return (
        `<line class="chart-grid" x1="${left}" x2="${right}" y1="${py}" y2="${py}"/>` +
        `<text class="chart-tick" x="${left - 10}" y="${py}" text-anchor="end" ` +
        `dominant-baseline="middle">${METRIC_NUMBER.format(value)}</text>`
      );
    })
    .join("");
  const ticks = Array.from({ length: maxRound + 1 }, (_, round) => {
    return `<text class="chart-tick" x="${x({ round })}" y="${bottom + 23}" text-anchor="middle">${round}</text>`;
  }).join("");
  const edges = plotted
    .map((n) => {
      const p = byId.get(n.parent_node_id);
      if (!(p && p !== n && p.round < n.round)) {
        return "";
      }
      return (
        `<line class="evolution-edge" style="stroke:${color(n)}" data-parent="${escapeHtml(p.node_id)}" ` +
        `data-child="${escapeHtml(n.node_id)}" x1="${x(p)}" y1="${y(p)}" x2="${x(n)}" y2="${y(n)}"/>`
      );
    })
    .join("");
  const nodeMarkup = plotted
    .map((n) => {
      const cls = `evolution-node${selected(n) ? " selected" : ""}${n.committed ? "" : " pending"}`;
      const fill = n.committed ? color(n) : "var(--surface, #fff)";
      const star = selected(n) ? `<text x="${x(n) + 10}" y="${y(n) - 10}">★</text>` : "";
      return (
        `<g class="${cls}" style="--lineage-color:${color(n)}" data-lineage="${escapeHtml(lineage(n))}" ` +
        `data-tree-node="${nodes.indexOf(n)}" tabindex="0" role="img" aria-label="${escapeHtml(hoverDetails(n))}">` +
        `<circle cx="${x(n)}" cy="${y(n)}" r="${selected(n) ? 7 : 5}" style="fill:${fill};stroke:${color(n)}"/>` +
        `${star}</g>`
      );
    })
    .join("");
  const emptyText = !plotted.length
    ? `<text class="chart-tick" x="${(left + right) / 2}" y="${(top + bottom) / 2}" ` +
      `text-anchor="middle">暂无 ${escapeHtml(split)} 成绩</text>`
    : "";
  svg.innerHTML =
    grid +
    `<path class="chart-axis" d="M${left},${top} V${bottom} H${right}" fill="none"/>` +
    ticks +
    `<text class="score-axis-label" x="${(left + right) / 2}" y="${height - 8}" ` +
    `text-anchor="middle">轮次（0 为初始父本）</text>` +
    `<text class="score-axis-label" transform="translate(17 ${(top + bottom) / 2}) rotate(-90)" ` +
    `text-anchor="middle">${escapeHtml(metric)}</text>` +
    edges +
    nodeMarkup +
    emptyText;
  const legend = $("chartScoreLegend");
  legend.textContent = "横轴轮次 · 纵轴成绩 · 同色为同一谱系 · 悬停节点查看详情 · ★ 当前选中版本";
  const hide = () => {
    tooltip.hidden = true;
  };
  const move = (event, el) => {
    const rect = el.getBoundingClientRect();
    positionEvolutionTooltip(
      tooltip,
      event?.clientX ?? rect.left + rect.width / 2,
      event?.clientY ?? rect.bottom,
      window.innerWidth || 720,
      window.innerHeight || 720,
    );
  };
  svg.querySelectorAll("[data-tree-node]").forEach((el) => {
    const n = nodes[Number(el.dataset.treeNode)];
    const parent = allById.get(n.parent_node_id);
    const show = (event) => {
      const delta = parent && Number.isFinite(parent.score) && Number.isFinite(n.score) ? n.score - parent.score : null;
      const precise = (value) => new Intl.NumberFormat("en-US", { maximumFractionDigits: 6 }).format(value);
      const deltaText = delta === null ? "—" : `${delta > 0 ? "+" : ""}${precise(delta)}`;
      const selectedBadge = selected(n) ? '<span class="node-tip-selected">SELECTED</span>' : "";
      const metricLabel = escapeHtml(`${split.toUpperCase()} / ${metric.toUpperCase()}`);
      const scoreText = Number.isFinite(n.score) ? escapeHtml(precise(n.score)) : "—";
      const parentText = escapeHtml(parent ? label(parent) : "ROOT / 无");
      const versionText = escapeHtml(n.snapshot_id ? n.snapshot_id.slice(0, 12) : "未交付");
      const reasonMarkup = n.reason ? `<p class="node-tip-note">${escapeHtml(n.reason)}</p>` : "";
      tooltip.style.setProperty("--node-color", color(n));
      tooltip.innerHTML =
        `<div class="node-tip-head"><span><i></i>EVOLUTION / NODE</span>` +
        `<span class="node-tip-status">${escapeHtml(statusName(n))}</span></div>` +
        `<div class="node-tip-name">${escapeHtml(label(n))}${selectedBadge}</div>` +
        `<div class="node-tip-metric"><div><span>${metricLabel}</span><strong>${scoreText}</strong></div>` +
        `<div class="node-tip-delta"><span>Δ PARENT</span><b>${escapeHtml(deltaText)}</b></div></div>` +
        `<dl><div><dt>PARENT</dt><dd>${parentText}</dd></div>` +
        `<div><dt>VERSION</dt><dd>${versionText}</dd></div>` +
        `<div><dt>COMMIT</dt><dd>${n.committed ? "已提交" : "待提交"}</dd></div></dl>` +
        reasonMarkup;
      tooltip.hidden = false;
      move(event, el);
    };
    el.setAttribute("aria-describedby", "evolutionTooltip");
    el.addEventListener("mouseenter", (event) => show(event));
    el.addEventListener("mousemove", (event) => move(event, el));
    el.addEventListener("mouseleave", hide);
    el.addEventListener("focus", () => show(null));
    el.addEventListener("blur", hide);
    el.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        hide();
      }
    });
  });
  svg.onmouseleave = hide;
  if (svg.parentElement) {
    svg.parentElement.onscroll = hide;
  }
}

export function renderGroupScoreChart(svg, series) {
  svg.dataset.signature = "";
  $("evolutionTooltip").hidden = true;
  const width = svg.clientWidth || 720;
  const height = svg.clientHeight || 340;
  const left = 64;
  const right = width - 24;
  const top = 22;
  const bottom = height - 48;
  const scores = series.flatMap((row) => row.points.map((p) => p.score)).filter(Number.isFinite);
  if (!scores.length) {
    svg.innerHTML = "";
    return;
  }
  const count = Math.max(1, ...series.flatMap((row) => row.points.map((p) => p.round)));
  let low = Math.min(...scores);
  let high = Math.max(...scores);
  if (low === high) {
    low -= 1;
    high += 1;
  }
  const x = (value) => left + (value / count) * (right - left);
  const y = (value) => bottom - ((value - low) / (high - low)) * (bottom - top);
  const colors = series.map((_, i) => `var(--chart-${(i % 10) + 1})`);
  const opacity = selectedGroupAgent === null ? 0.55 : 1;
  if (!series.some((row) => row.id === selectedGroupAgent)) {
    selectedGroupAgent = null;
  }
  setScoreViewBox(svg, width, height);
  const grid = [0, 0.25, 0.5, 0.75, 1]
    .map((t) => {
      const value = low + t * (high - low);
      return (
        `<line class="chart-grid" x1="${left}" x2="${right}" y1="${y(value)}" y2="${y(value)}"/>` +
        `<text class="chart-tick" x="${left - 9}" y="${y(value)}" text-anchor="end">` +
        `${METRIC_NUMBER.format(value)}</text>`
      );
    })
    .join("");
  const lines = series
    .map((row, i) => {
      if (selectedGroupAgent !== null && row.id !== selectedGroupAgent) {
        return "";
      }
      let open = false;
      const path = row.points
        .map((p) => {
          if (!Number.isFinite(p.score)) {
            open = false;
            return "";
          }
          const part = `${open ? "L" : "M"}${x(p.round)},${y(p.score)}`;
          open = true;
          return part;
        })
        .join(" ");
      const dots = row.points
        .filter((p) => Number.isFinite(p.score))
        .map((p) => {
          const note = p.status === "baseline" ? "基线" : p.status === "promoted" ? "晋升" : "保留父本";
          const candPart = Number.isFinite(p.candidate_score) ? ` · 候选 ${p.candidate_score}` : "";
          const reasonPart = p.reason ? ` · ${p.reason}` : "";
          const label = `${row.label} · 第 ${p.round} 轮 · ${note} · ${p.score}${candPart}${reasonPart}`;
          return (
            `<circle cx="${x(p.round)}" cy="${y(p.score)}" r="4" fill="${colors[i]}" fill-opacity="${opacity}">` +
            `<title>${escapeHtml(label)}</title></circle>`
          );
        })
        .join("");
      return (
        `<path class="group-score-line" data-agent="${escapeHtml(row.id)}" d="${path}" ` +
        `stroke="${colors[i]}" stroke-opacity="${opacity}" fill="none" stroke-width="2"/>${dots}`
      );
    })
    .join("");
  const ticks = [...new Set(series.flatMap((row) => row.points.map((p) => p.round)))]
    .map((round) => `<text class="chart-tick" x="${x(round)}" y="${bottom + 22}" text-anchor="middle">${round}</text>`)
    .join("");
  svg.innerHTML =
    `${grid}${lines}${ticks}` +
    `<text class="score-axis-label" x="${(left + right) / 2}" y="${height - 6}" ` +
    `text-anchor="middle">轮次 · 最终保留版本的独立配对成绩</text>`;
  const legend = $("chartScoreLegend");
  legend.innerHTML =
    series
      .map((row, i) => {
        const pressed = selectedGroupAgent === row.id;
        return (
          `<button type="button" class="group-score-toggle" data-group-agent="${escapeHtml(row.id)}" ` +
          `aria-pressed="${pressed}" title="点击单独查看，再次点击恢复全部">` +
          `<svg width="24" height="10" aria-hidden="true">` +
          `<line x1="0" x2="24" y1="5" y2="5" stroke="${colors[i]}" stroke-width="2"/></svg>` +
          `${escapeHtml(row.label)} · ${escapeHtml(row.metric)}</button>`
        );
      })
      .join("") + "<span>成绩相同的曲线会重合；点击图例单独查看，再次点击恢复全部。</span>";
  legend.querySelectorAll("[data-group-agent]").forEach((button) => {
    button.addEventListener("click", () => {
      selectedGroupAgent = selectedGroupAgent === button.dataset.groupAgent ? null : button.dataset.groupAgent;
      renderGroupScoreChart(svg, series);
    });
  });
}

export function renderScoreChart(svg, evaluations, split, metric) {
  const width = svg.clientWidth || 720;
  const height = svg.clientHeight || 340;
  const padL = width < 420 ? 58 : 74;
  const padR = 22;
  const padT = 20;
  const padB = 55;
  const points = (evaluations || [])
    .map((item, index) => ({ index, id: item.evaluation_id, score: item.metrics?.[metric] }))
    .filter((item) => Number.isFinite(item.score));
  const definition =
    evaluations.findLast((item) => item.conditions?.metrics?.[metric])?.conditions.metrics[metric] ||
    state.detail?.config?.metric_definitions?.[metric];
  const signature = JSON.stringify([width, height, split, metric, points, definition]);
  if (svg.dataset.signature === signature) {
    return;
  }
  svg.dataset.signature = signature;
  setScoreViewBox(svg, width, height);
  if (!points.length) {
    const splitLabel = split === "val" ? " Validation " : " Train ";
    svg.innerHTML =
      `<text class="chart-tick" x="${width / 2}" y="${height / 2}" ` +
      `text-anchor="middle">暂无${splitLabel}评测数据</text>`;
    $("chartScoreLegend").textContent = "";
    return;
  }
  const scores = points.map((item) => item.score);
  const dataMin = Math.min(...scores);
  const dataMax = Math.max(...scores);
  const percent = definition?.format === "percent";
  const fraction = percent && dataMin >= 0 && dataMax <= 1;
  let min = fraction ? 0 : dataMin;
  let max = fraction ? 1 : dataMax;
  if (max - min < 1e-9) {
    min -= 1;
    max += 1;
  }
  const span = max - min;
  const innerW = Math.max(1, width - padL - padR);
  const innerH = height - padT - padB;
  const plotBottom = padT + innerH;
  const decimals = Math.min(8, Math.max(2, Math.ceil(-Math.log10(span / 4))));
  const formatTick = new Intl.NumberFormat("zh-CN", {
    style: percent ? "percent" : "decimal",
    maximumFractionDigits: percent ? 1 : decimals,
  });
  const xOf = (index) => padL + (points.length === 1 ? innerW / 2 : (index / (points.length - 1)) * innerW);
  const yOf = (score) => padT + innerH - ((score - min) / span) * innerH;

  const gridLines = [0, 0.25, 0.5, 0.75, 1]
    .map((ratio) => {
      const value = min + span * ratio;
      const y = yOf(value).toFixed(1);
      const tick = formatTick.format(value);
      return `<line class="chart-grid" x1="${padL}" y1="${y}" x2="${width - padR}" y2="${y}" />
        <text class="chart-tick" x="${padL - 9}" y="${y}" text-anchor="end"
          dominant-baseline="middle">${tick}</text>`;
    })
    .join("");

  const tickCount = Math.min(points.length, Math.max(2, Math.floor(innerW / 72) + 1));
  const xTicks = Array.from({ length: tickCount }, (_, tick) => {
    const index = tickCount === 1 ? 0 : Math.round((tick * (points.length - 1)) / (tickCount - 1));
    const x = xOf(index).toFixed(1);
    return `<line class="chart-axis" x1="${x}" y1="${plotBottom}" x2="${x}" y2="${plotBottom + 5}" />
      <text class="chart-tick" x="${x}" y="${plotBottom + 22}" text-anchor="middle">${points[index].index + 1}</text>`;
  }).join("");

  const path = points
    .map((item, index) => `${index === 0 ? "M" : "L"}${xOf(index).toFixed(1)},${yOf(item.score).toFixed(1)}`)
    .join(" ");
  const areaPath =
    `${path} L${xOf(points.length - 1).toFixed(1)},${(padT + innerH).toFixed(1)} ` +
    `L${xOf(0).toFixed(1)},${(padT + innerH).toFixed(1)} Z`;

  const color = SPLIT_COLORS[split];
  const dots = points
    .map((item, index) => {
      const latest = index === points.length - 1 ? " latest" : "";
      const radius = index === points.length - 1 ? 5 : 3.5;
      const title = `评测 ${item.index + 1} · ${escapeHtml(item.id || split)} · ${formatTick.format(item.score)}`;
      return (
        `<circle class="chart-dot${latest}" cx="${xOf(index).toFixed(1)}" cy="${yOf(item.score).toFixed(1)}" ` +
        `r="${radius}" style="stroke:${color}"><title>${title}</title></circle>`
      );
    })
    .join("");

  // best-so-far: a dashed step line that says whether the loop is actually improving.
  const bestSoFar = [];
  points.forEach((item, index) => {
    bestSoFar.push(index === 0 ? item.score : Math.max(bestSoFar[index - 1], item.score));
  });
  let bestPath = "";
  bestSoFar.forEach((value, index) => {
    const x = xOf(index).toFixed(1);
    const y = yOf(value).toFixed(1);
    if (index === 0) {
      bestPath = `M${x},${y}`;
      return;
    }
    bestPath += ` L${xOf(index - 1).toFixed(1)},${y} L${x},${y}`;
  });
  const bestValue = bestSoFar[bestSoFar.length - 1];
  const latestValue = scores[scores.length - 1];
  const bestIndex = scores.lastIndexOf(bestValue);

  svg.innerHTML = `
    <defs>
      <linearGradient id="areaGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${color}" stop-opacity="0.28" />
        <stop offset="100%" stop-color="${color}" stop-opacity="0" />
      </linearGradient>
    </defs>
    ${gridLines}
    <line class="chart-axis" x1="${padL}" y1="${plotBottom}" x2="${width - padR}" y2="${plotBottom}" />
    ${xTicks}
    <text class="score-axis-label" x="${padL + innerW / 2}" y="${height - 7}" text-anchor="middle">评测序号</text>
    <path class="chart-area" d="${areaPath}" />
    <path class="chart-best" d="${bestPath}" />
    <path class="chart-line" style="stroke:${color}" d="${path}" />
    ${dots}
  `;
  const bestTag = ` · #${points[bestIndex].index + 1}`;
  $("chartScoreLegend").innerHTML = [
    `<span><i style="background:${color}"></i>${escapeHtml(metric)} · ${points.length} 个评测点</span>`,
    `<span><i style="background:#7bd1ff"></i>历史最高 ${formatTick.format(bestValue)}${bestTag}</span>`,
    `<span>最新 ${formatTick.format(latestValue)}</span>`,
  ].join("");
}

registerHooks({
  sparkline,
  getSelectedScoreSplit,
  setSelectedScoreSplit,
  getSelectedGroupAgent,
  setSelectedGroupAgent,
  applyScoreViewport,
  zoomScoreChart,
  prepareScoreViewport,
  setScoreViewBox,
  renderDetailScore,
  positionEvolutionTooltip,
  renderEvolutionTree,
  renderGroupScoreChart,
  renderScoreChart,
});
