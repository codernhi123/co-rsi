// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
/* CO-RSI workbench — terminal-grade console for the CO-RSI platform.
 *
 * Talks to the host through `host-bridge.js`, which shims `fetch` onto
 * `plugin.rsi_lab.http` RPC. Every number rendered here comes from the
 * platform's own files; nothing is estimated.
 */

const $ = (id) => document.getElementById(id);

const labStorage = (() => {
  const memory = new Map();
  return {
    getItem(key) {
      if (memory.has(key)) return memory.get(key);
      try { return localStorage.getItem(key); } catch { return null; }
    },
    setItem(key, value) {
      memory.set(key, String(value));
      try { localStorage.setItem(key, String(value)); } catch { /* Sandboxed host: keep page state in memory. */ }
    },
    removeItem(key) {
      memory.set(key, null);
      try { localStorage.removeItem(key); } catch { /* Sandboxed host: the in-memory removal still applies. */ }
    },
  };
})();

const STATUS = {
  running: ["运行中", "busy"],
  completed: ["已结束", "ok"],
  archived: ["归档副本", "idle"],
  failed: ["失败", "bad"],
  stopped: ["已停止", "warn"],
  stopping: ["停止中", "warn"],
  interrupted: ["执行已中断", "warn"],
  exited: ["执行已退出", "idle"],
  waiting: ["等待", "idle"],
  processing: ["结果处理中", "idle"],
  preparing: ["准备中", "idle"],
  initializing: ["初始化", "idle"],
  no_log: ["无日志", "idle"],
  unknown: ["待确认", "idle"],
};

const STAGES = [
  ["select", "SELECT"],
  ["rollout", "ROLLOUT"],
  ["diagnose", "DIAGNOSE"],
  ["optimize", "OPTIMIZE"],
  ["filter", "FILTER"],
  ["gate", "GATE"],
];

const COLORS = {
  accent: "var(--accent)",
  blue: "var(--blue)",
  warn: "var(--warn)",
  bad: "var(--bad)",
  violet: "var(--violet)",
  ink3: "var(--ink-3)",
  grid: "var(--grid)",
  border: "var(--border-hot)",
};

const CONTAINER_STATES = {
  volume: "容器卷",
  mirror: "镜像副本",
  running: "运行中",
  exited: "已退出",
  created: "已创建",
  dead: "已失效",
};

const SPLIT_COLORS = { train: COLORS.accent, val: COLORS.blue, test: COLORS.violet };
const STATUS_COLORS = {
  running: COLORS.blue,
  completed: COLORS.accent,
  failed: COLORS.bad,
  stopped: COLORS.warn,
  preparing: "var(--status-preparing)",
  no_log: "var(--status-empty)",
  unknown: COLORS.ink3,
};

const state = {
  root: "",
  page: "overview",
  catalog: null,
  settings: null,
  runs: [],
  selected: null,
  detail: null,
  overview: null,
  lastBoard: {},
  logName: null,
  logOffset: 0,
  logTail: "",
  timers: [],
  compare: null,
  compareMode: false,
  comparePicked: new Set(),
  yamlSource: null,
  templateImage: null,
  scopeRequest: null,
  scopeSelection: null,
};

/* --------------------------------------------------------------- utilities */

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function pad2(value) {
  return String(value).padStart(2, "0");
}

// 时间一律按浏览器本地时区渲染，并带上日期：同年 `MM-DD`，跨年 `YYYY-MM-DD`。
function fmtTime(value, options) {
  if (!value) return "-";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return "-";
  const short = Boolean(options && options.short);
  const sameYear = date.getFullYear() === new Date().getFullYear();
  const datePart = sameYear
    ? `${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`
    : `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
  const timePart = short
    ? `${pad2(date.getHours())}:${pad2(date.getMinutes())}`
    : `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;
  return `${datePart} ${timePart}`;
}

function fmtTimeFull(value) {
  // 详情头部与悬停提示用完整日期，避免跨年误读
  if (!value) return "-";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return "-";
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(
    date.getHours(),
  )}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;
}

function fmtNumber(value) {
  if (value === null || value === undefined) return "-";
  if (typeof value !== "number") return String(value);
  if (Number.isInteger(value)) return String(value);
  return Math.abs(value) >= 100 ? value.toFixed(1) : value.toFixed(2);
}

function fmtMetrics(metrics, definitions = {}) {
  if (!metrics || typeof metrics !== "object") return "-";
  const parts = Object.entries(metrics)
    .filter(([, value]) => value !== null && value !== undefined)
    .map(([key, value]) => `${definitions[key]?.label || key} ${formatMetric(value, definitions[key])}`);
  return parts.length ? parts.join(" · ") : "-";
}

function fmtTokens(value) {
  if (!value) return "0";
  return Number(value).toLocaleString("en-US");
}

function scoreOf(metrics) {
  if (!metrics || typeof metrics !== "object") return null;
  for (const key of ["score", "f1", "correct", "l1_composite"]) {
    const value = metrics[key];
    if (typeof value === "number") return value;
  }
  return null;
}

function statusChip(status) {
  const entry = STATUS[status] || [status || "未知", "idle"];
  return `<span class="chip ${entry[1]}">${escapeHtml(entry[0])}</span>`;
}

function shortPath(path) {
  if (!path) return "";
  return path.length > 66 ? `…${path.slice(-65)}` : path;
}

let toastTimer = null;
function toast(message, kind) {
  const node = $("toast");
  node.textContent = message;
  node.className = `toast ${kind || ""}`;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    node.hidden = true;
  }, 4200);
}

function withRoot(params) {
  return { root: state.root, ...params };
}

async function api(path, options) {
  const response = await fetch(path, options);
  let payload;
  try {
    payload = await response.json();
  } catch (cause) {
    const message = response.ok ? "无法解析 API 响应" : `HTTP ${response.status}`;
    throw new Error(message, { cause });
  }
  if (!response.ok || payload.success === false) {
    const error = new Error(payload.error || `HTTP ${response.status}`);
    error.code = payload.code;
    throw error;
  }
  return payload;
}

function post(path, body) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/* ------------------------------------------------------------------ charts */

function sparkline(values, width, height, color) {
  const clean = (values || []).filter((value) => typeof value === "number");
  if (clean.length < 2) return "";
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

let selectedScoreSplit = null;
let selectedGroupAgent = null;

// Keep the viewport separate from chart data so automatic refresh preserves the view.
const scoreViewport = {scale:1, x:0, y:0, width:720, height:340, owner:null, drag:null};

function applyScoreViewport(svg) {
  const v = scoreViewport, w = v.width / v.scale, h = v.height / v.scale;
  v.x = w > v.width ? (v.width-w)/2 : Math.max(0, Math.min(v.x, v.width-w));
  v.y = h > v.height ? (v.height-h)/2 : Math.max(0, Math.min(v.y, v.height-h));
  svg.setAttribute("viewBox", `${v.x} ${v.y} ${w} ${h}`);
  $("chartZoomLevel").textContent = `${Math.round(v.scale*100)}%`;
  $("chartZoomOut").disabled = v.scale <= 0.5;
  $("chartZoomIn").disabled = v.scale >= 8;
}

function zoomScoreChart(svg, factor, anchorX=0.5, anchorY=0.5) {
  const v = scoreViewport, next = Math.max(0.5, Math.min(8, v.scale*factor));
  v.x += v.width * (1/v.scale - 1/next) * anchorX;
  v.y += v.height * (1/v.scale - 1/next) * anchorY;
  v.scale = next;
  $("evolutionTooltip").hidden = true;
  applyScoreViewport(svg);
}

function prepareScoreViewport(svg) {
  const owner = `${state.detail?.name || ""}:${state.detail?.optimization_flow || ""}`;
  if (scoreViewport.owner !== owner) {
    Object.assign(scoreViewport, {owner, scale:1, x:0, y:0, drag:null});
    applyScoreViewport(svg);
    if (svg.parentElement) svg.parentElement.scrollLeft = 0;
  }
  if (svg.dataset.zoomReady) return;
  svg.dataset.zoomReady = "true";
  svg.setAttribute("tabindex", "0");
  $("chartZoomIn").onclick = () => zoomScoreChart(svg, 1.25);
  $("chartZoomOut").onclick = () => zoomScoreChart(svg, 0.8);
  $("chartZoomReset").onclick = () => {
    Object.assign(scoreViewport, {scale:1, x:0, y:0});
    applyScoreViewport(svg);
    if (svg.parentElement) svg.parentElement.scrollLeft = 0;
  };
  svg.addEventListener("wheel", e => {
    if (!e.ctrlKey || !e.deltaY) return;
    e.preventDefault();
    const r = svg.getBoundingClientRect();
    zoomScoreChart(svg, e.deltaY < 0 ? 1.15 : 1/1.15,
      Math.max(0, Math.min(1, (e.clientX-r.left)/r.width)),
      Math.max(0, Math.min(1, (e.clientY-r.top)/r.height)));
  }, {passive:false});
  svg.addEventListener("pointerdown", e => {
    if (e.button !== 0) return;
    scoreViewport.drag = {id:e.pointerId, px:e.clientX, py:e.clientY,
      x:scoreViewport.x, y:scoreViewport.y, scroll:svg.parentElement?.scrollLeft || 0};
    svg.setPointerCapture(e.pointerId);
    svg.classList.add("chart-panning");
  });
  svg.addEventListener("pointermove", e => {
    const v = scoreViewport, drag = v.drag;
    if (!drag || drag.id !== e.pointerId) return;
    const r = svg.getBoundingClientRect();
    v.x = drag.x - (e.clientX-drag.px)*v.width/v.scale/r.width;
    v.y = drag.y - (e.clientY-drag.py)*v.height/v.scale/r.height;
    if (v.scale <= 1 && svg.parentElement) svg.parentElement.scrollLeft = drag.scroll-(e.clientX-drag.px);
    $("evolutionTooltip").hidden = true;
    applyScoreViewport(svg);
  });
  const release = () => { scoreViewport.drag = null; svg.classList.remove("chart-panning"); };
  svg.addEventListener("pointerup", release);
  svg.addEventListener("pointercancel", release);
  svg.addEventListener("lostpointercapture", release);
  svg.addEventListener("keydown", e => {
    if (e.target !== svg) return;
    if (["+", "=", "-", "0"].includes(e.key)) {
      e.preventDefault();
      if (e.key === "0") $("chartZoomReset").onclick();
      else zoomScoreChart(svg, e.key === "-" ? 0.8 : 1.25);
    }
  });
}

function setScoreViewBox(svg, width, height) {
  prepareScoreViewport(svg);
  const v = scoreViewport;
  // Preserve the relative position when new rounds increase the chart width.
  v.x *= width/v.width; v.y *= height/v.height;
  v.width = width; v.height = height;
  applyScoreViewport(svg);
}

function renderDetailScore(evaluations) {
  prepareScoreViewport($("chartScore"));
  const treeMode = state.detail?.optimization_flow === "tree_exploration";
  $("scoreVal").hidden = !treeMode && !!state.detail?.group_series?.length;
  $("scoreTrain").hidden = $("scoreVal").hidden;
  $("chartScoreTitle").textContent = treeMode ? "版本演化树" : "评测得分趋势";
  $("chartScore").classList.toggle("evolution-tree", treeMode);
  if (treeMode) {
    renderEvolutionTree($("chartScore"), state.detail.evolution_tree || {nodes:[]});
    return;
  }
  $("evolutionTooltip").hidden = true;
  $("chartScore").style && ($("chartScore").style.height = "", $("chartScore").style.minWidth = "");
  const groupChart = !!state.detail?.group_series?.length;
  $("scoreVal").hidden = groupChart;
  $("scoreTrain").hidden = groupChart;
  if (groupChart) {
    renderGroupScoreChart($("chartScore"), state.detail.group_series);
    return;
  }
  const usable = evaluations.filter((item) => item.complete !== false && !item.is_showcase);
  const split = selectedScoreSplit || (usable.some((item) => item.split === "val") ? "val" : "train");
  const series = usable.filter((item) => item.split === split);
  const metric = [state.detail?.config?.primary_metric, ...series.flatMap((item) => Object.keys(item.metrics || {}))]
    .find((key) => series.some((item) => Number.isFinite(item.metrics?.[key])));
  $("scoreVal").setAttribute("aria-pressed", String(split === "val"));
  $("scoreTrain").setAttribute("aria-pressed", String(split === "train"));
  renderScoreChart($("chartScore"), series, split, metric);
}

function positionEvolutionTooltip(tooltip, px, py, viewportWidth, viewportHeight) {
  const w = tooltip.offsetWidth || 300, h = tooltip.offsetHeight || 230, gap = 16, pad = 12;
  let left = px + gap, top = py + gap;
  if (left + w > viewportWidth - pad) left = px - w - gap;
  if (top + h > viewportHeight - pad) top = py - h - gap;
  tooltip.style.left = `${Math.max(pad, Math.min(left, viewportWidth-w-pad))}px`;
  tooltip.style.top = `${Math.max(pad, Math.min(top, viewportHeight-h-pad))}px`;
}

function renderEvolutionTree(svg, tree) {
  const split = selectedScoreSplit || "val", metric = tree.primary_metric || "score";
  $("scoreVal").setAttribute("aria-pressed", String(split === "val"));
  $("scoreTrain").setAttribute("aria-pressed", String(split === "train"));
  const nodes = (tree.nodes || []).map(n => {
    const match = /(?:^attempt-|^round-)(\d+)/.exec(n.evolution_round || n.node_id);
    const round = n.node_id === "root" ? 0 : match ? Number(match[1]) + 1 : null;
    const reports = (n.evaluations || []).filter(e => e.split === split && e.complete !== false
      && (!e.snapshot_id || e.snapshot_id === n.snapshot_id) && Number.isFinite(e.metrics?.[metric]));
    return {...n, round, score: reports.length ? reports[reports.length-1].metrics[metric] : null};
  });
  const signature = JSON.stringify([svg.clientWidth || 720, split, tree]);
  if (svg.dataset.signature === signature) return;
  svg.dataset.signature = signature;
  const tooltip = $("evolutionTooltip");
  tooltip.hidden = true;
  const maxRound = Math.max(1, ...nodes.map(n => n.round || 0));
  const width = Math.max(svg.clientWidth || 720, 100 + maxRound * 95), height = 360;
  const left = 72, right = width - 28, top = 32, bottom = height - 55;
  setScoreViewBox(svg, width, height);
  if (svg.style) { svg.style.height = `${height}px`; svg.style.minWidth = `${width}px`; }
  const plotted = nodes.filter(n => Number.isFinite(n.score) && Number.isFinite(n.round));
  const byId = new Map(plotted.map(n => [n.node_id, n]));
  const allById = new Map(nodes.map(n => [n.node_id,n]));
  const branches = nodes.filter(n => n.node_id !== "root" && (!n.parent_node_id || n.parent_node_id === "root" || !allById.has(n.parent_node_id)));
  const lineage = n => {
    let current=n; const seen=new Set();
    while (allById.has(current.parent_node_id) && current.parent_node_id !== "root" && !seen.has(current.node_id)) {
      seen.add(current.node_id); current=allById.get(current.parent_node_id);
    }
    return current.node_id;
  };
  const color = n => {
    if (n.node_id === "root") return "var(--ink-3, #64748b)";
    const index = Math.max(0,branches.findIndex(b=>b.node_id===lineage(n)));
    return index < 10 ? `var(--chart-${index+1})` : `hsl(${(index*137.508)%360} 65% 46%)`;
  };

  let low = plotted.length ? Math.min(...plotted.map(n=>n.score)) : 0;
  let high = plotted.length ? Math.max(...plotted.map(n=>n.score)) : 1;
  const margin = high === low ? Math.max(1, Math.abs(high)*0.05) : (high-low)*0.12;
  low -= margin; high += margin;
  const x = n => left + n.round / maxRound * (right-left);
  const y = n => bottom - (n.score-low)/(high-low)*(bottom-top);
  const statusName = n => ({root:"初始父本",admitted:"已保留",promoted:"已晋升",evaluated:"已完成训练评估",failed:"失败",rejected_filter:"筛选未通过",rejected_gate:"未保留",no_change:"无改动",running:"进行中"}[n.status] || n.status);
  const label = n => n.node_id === "root" ? "初始父本" : n.node_id.replace(/^attempt-(\d+)-branch-(\d+)$/, (_,r,b) => `第 ${Number(r)+1} 轮 · 分支 ${Number(b)+1}`);
  const score = n => Number.isFinite(n.score) ? METRIC_NUMBER.format(n.score) : "待测评";
  const selected = n => !!n.snapshot_id && n.snapshot_id === tree.selected_version;
  const hoverDetails = n => [label(n),`${split} ${metric}：${score(n)}`,`父代：${allById.has(n.parent_node_id)?label(allById.get(n.parent_node_id)):"无"}`,statusName(n)+(n.committed?"":" · 待提交"),`版本：${n.snapshot_id || "尚未交付"}`,n.reason].filter(Boolean).join("\n");

  const grid = [0,.25,.5,.75,1].map(t => {
    const value=low+t*(high-low), py=bottom-t*(bottom-top);
    return `<line class="chart-grid" x1="${left}" x2="${right}" y1="${py}" y2="${py}"/><text class="chart-tick" x="${left-10}" y="${py}" text-anchor="end" dominant-baseline="middle">${METRIC_NUMBER.format(value)}</text>`;
  }).join("");
  const ticks = Array.from({length:maxRound+1},(_,round) => `<text class="chart-tick" x="${x({round})}" y="${bottom+23}" text-anchor="middle">${round}</text>`).join("");
  const edges = plotted.map(n => {
    const p=byId.get(n.parent_node_id);
    return p && p !== n && p.round < n.round ? `<line class="evolution-edge" style="stroke:${color(n)}" data-parent="${escapeHtml(p.node_id)}" data-child="${escapeHtml(n.node_id)}" x1="${x(p)}" y1="${y(p)}" x2="${x(n)}" y2="${y(n)}"/>` : "";
  }).join("");
  svg.innerHTML = grid + `<path class="chart-axis" d="M${left},${top} V${bottom} H${right}" fill="none"/>` + ticks
    + `<text class="score-axis-label" x="${(left+right)/2}" y="${height-8}" text-anchor="middle">轮次（0 为初始父本）</text><text class="score-axis-label" transform="translate(17 ${(top+bottom)/2}) rotate(-90)" text-anchor="middle">${escapeHtml(metric)}</text>` + edges
    + plotted.map(n => `<g class="evolution-node${selected(n)?" selected":""}${n.committed?"":" pending"}" style="--lineage-color:${color(n)}" data-lineage="${escapeHtml(lineage(n))}" data-tree-node="${nodes.indexOf(n)}" tabindex="0" role="img" aria-label="${escapeHtml(hoverDetails(n))}">
      <circle cx="${x(n)}" cy="${y(n)}" r="${selected(n)?7:5}" style="fill:${n.committed?color(n):'var(--surface, #fff)'};stroke:${color(n)}"/>
      ${selected(n)?`<text x="${x(n)+10}" y="${y(n)-10}">★</text>`:""}</g>`).join("")
    + (!plotted.length ? `<text class="chart-tick" x="${(left+right)/2}" y="${(top+bottom)/2}" text-anchor="middle">暂无 ${escapeHtml(split)} 成绩</text>` : "");
  const legend = $("chartScoreLegend");
  legend.textContent = "横轴轮次 · 纵轴成绩 · 同色为同一谱系 · 悬停节点查看详情 · ★ 当前选中版本";
  const hide = () => { tooltip.hidden = true; };
  const move = (event, el) => {
    const rect = el.getBoundingClientRect();
    positionEvolutionTooltip(tooltip, event?.clientX ?? (rect.left+rect.width/2),
      event?.clientY ?? rect.bottom, window.innerWidth || 720, window.innerHeight || 720);
  };
  svg.querySelectorAll("[data-tree-node]").forEach(el => {
    const n = nodes[Number(el.dataset.treeNode)], parent = allById.get(n.parent_node_id);
    const show = event => {
      const delta = parent && Number.isFinite(parent.score) && Number.isFinite(n.score) ? n.score-parent.score : null;
      const precise = value => new Intl.NumberFormat("en-US",{maximumFractionDigits:6}).format(value);
      const deltaText = delta === null ? "—" : `${delta>0?"+":""}${precise(delta)}`;
      tooltip.style.setProperty("--node-color",color(n));
      tooltip.innerHTML = `<div class="node-tip-head"><span><i></i>EVOLUTION / NODE</span><span class="node-tip-status">${escapeHtml(statusName(n))}</span></div>
        <div class="node-tip-name">${escapeHtml(label(n))}${selected(n)?'<span class="node-tip-selected">SELECTED</span>':""}</div>
        <div class="node-tip-metric"><div><span>${escapeHtml(split.toUpperCase()+" / "+metric.toUpperCase())}</span><strong>${Number.isFinite(n.score)?escapeHtml(precise(n.score)):"—"}</strong></div><div class="node-tip-delta"><span>Δ PARENT</span><b>${escapeHtml(deltaText)}</b></div></div>
        <dl><div><dt>PARENT</dt><dd>${escapeHtml(parent?label(parent):"ROOT / 无")}</dd></div><div><dt>VERSION</dt><dd>${escapeHtml(n.snapshot_id?n.snapshot_id.slice(0,12):"未交付")}</dd></div><div><dt>COMMIT</dt><dd>${n.committed?"已提交":"待提交"}</dd></div></dl>
        ${n.reason?`<p class="node-tip-note">${escapeHtml(n.reason)}</p>`:""}`;
      tooltip.hidden = false;
      move(event,el);
    };
    el.setAttribute("aria-describedby","evolutionTooltip");
    el.addEventListener("mouseenter",event=>show(event));
    el.addEventListener("mousemove",event=>move(event,el));
    el.addEventListener("mouseleave",hide);
    el.addEventListener("focus",()=>show(null));
    el.addEventListener("blur",hide);
    el.addEventListener("keydown",event=>{if(event.key === "Escape") hide();});
  });
  svg.onmouseleave = hide;
  if (svg.parentElement) svg.parentElement.onscroll = hide;


}

function renderGroupScoreChart(svg, series) {
  svg.dataset.signature = "";
  $("evolutionTooltip").hidden = true;
  const width = svg.clientWidth || 720, height = svg.clientHeight || 340;
  const left = 64, right = width - 24, top = 22, bottom = height - 48;
  const scores = series.flatMap(row => row.points.map(p => p.score)).filter(Number.isFinite);
  if (!scores.length) { svg.innerHTML = ''; return; }
  const count = Math.max(1, ...series.flatMap(row => row.points.map(p => p.round)));
  let low = Math.min(...scores), high = Math.max(...scores);
  if (low === high) { low -= 1; high += 1; }
  const x = value => left + value / count * (right - left);
  const y = value => bottom - (value - low) / (high - low) * (bottom - top);
  const colors = series.map((_, i) => `var(--chart-${i % 10 + 1})`);
  const opacity = selectedGroupAgent === null ? 0.55 : 1;
  if (!series.some(row => row.id === selectedGroupAgent)) selectedGroupAgent = null;
  setScoreViewBox(svg, width, height);
  const grid = [0, .25, .5, .75, 1].map(t => {
    const value = low + t * (high - low);
    return `<line class="chart-grid" x1="${left}" x2="${right}" y1="${y(value)}" y2="${y(value)}"/><text class="chart-tick" x="${left-9}" y="${y(value)}" text-anchor="end">${METRIC_NUMBER.format(value)}</text>`;
  }).join('');
  const lines = series.map((row, i) => {
    if (selectedGroupAgent !== null && row.id !== selectedGroupAgent) return '';
    let open = false;
    const path = row.points.map(p => {
      if (!Number.isFinite(p.score)) { open = false; return ''; }
      const part = `${open ? 'L' : 'M'}${x(p.round)},${y(p.score)}`; open = true; return part;
    }).join(' ');
    const dots = row.points.filter(p => Number.isFinite(p.score)).map(p => {
      const note = p.status === 'baseline' ? '基线' : p.status === 'promoted' ? '晋升' : '保留父本';
      const label = `${row.label} · 第 ${p.round} 轮 · ${note} · ${p.score}${Number.isFinite(p.candidate_score) ? ` · 候选 ${p.candidate_score}` : ''}${p.reason ? ` · ${p.reason}` : ''}`;
      return `<circle cx="${x(p.round)}" cy="${y(p.score)}" r="4" fill="${colors[i]}" fill-opacity="${opacity}"><title>${escapeHtml(label)}</title></circle>`;
    }).join('');
    return `<path class="group-score-line" data-agent="${escapeHtml(row.id)}" d="${path}" stroke="${colors[i]}" stroke-opacity="${opacity}" fill="none" stroke-width="2"/>${dots}`;
  }).join('');
  const ticks = [...new Set(series.flatMap(row => row.points.map(p => p.round)))].map(round =>
    `<text class="chart-tick" x="${x(round)}" y="${bottom+22}" text-anchor="middle">${round}</text>`).join('');
  svg.innerHTML = `${grid}${lines}${ticks}<text class="score-axis-label" x="${(left+right)/2}" y="${height-6}" text-anchor="middle">轮次 · 最终保留版本的独立配对成绩</text>`;
  const legend = $("chartScoreLegend");
  legend.innerHTML = series.map((row, i) => `<button type="button" class="group-score-toggle" data-group-agent="${escapeHtml(row.id)}" aria-pressed="${selectedGroupAgent === row.id}" title="点击单独查看，再次点击恢复全部"><svg width="24" height="10" aria-hidden="true"><line x1="0" x2="24" y1="5" y2="5" stroke="${colors[i]}" stroke-width="2"/></svg>${escapeHtml(row.label)} · ${escapeHtml(row.metric)}</button>`).join('') + '<span>成绩相同的曲线会重合；点击图例单独查看，再次点击恢复全部。</span>';
  legend.querySelectorAll('[data-group-agent]').forEach(button => {
    button.addEventListener('click', () => {
      selectedGroupAgent = selectedGroupAgent === button.dataset.groupAgent ? null : button.dataset.groupAgent;
      renderGroupScoreChart(svg, series);
    });
  });
}

function renderScoreChart(svg, evaluations, split, metric) {
  const width = svg.clientWidth || 720;
  const height = svg.clientHeight || 340;
  const padL = width < 420 ? 58 : 74;
  const padR = 22;
  const padT = 20;
  const padB = 55;
  const points = (evaluations || [])
    .map((item, index) => ({ index, id: item.evaluation_id, score: item.metrics?.[metric] }))
    .filter((item) => Number.isFinite(item.score));
  const definition = evaluations.findLast((item) => item.conditions?.metrics?.[metric])
    ?.conditions.metrics[metric] || state.detail?.config?.metric_definitions?.[metric];
  const signature = JSON.stringify([width, height, split, metric, points, definition]);
  if (svg.dataset.signature === signature) return;
  svg.dataset.signature = signature;
  setScoreViewBox(svg, width, height);
  if (!points.length) {
    svg.innerHTML = `<text class="chart-tick" x="${width / 2}" y="${height / 2}" text-anchor="middle">暂无${split === "val" ? " Validation " : " Train "}评测数据</text>`;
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
  const formatTick = new Intl.NumberFormat("zh-CN", { style: percent ? "percent" : "decimal", maximumFractionDigits: percent ? 1 : decimals });
  const xOf = (index) => padL + (points.length === 1 ? innerW / 2 : (index / (points.length - 1)) * innerW);
  const yOf = (score) => padT + innerH - ((score - min) / span) * innerH;

  const gridLines = [0, 0.25, 0.5, 0.75, 1]
    .map((ratio) => {
      const value = min + span * ratio;
      const y = yOf(value).toFixed(1);
      return `<line class="chart-grid" x1="${padL}" y1="${y}" x2="${width - padR}" y2="${y}" />
        <text class="chart-tick" x="${padL - 9}" y="${y}" text-anchor="end" dominant-baseline="middle">${formatTick.format(value)}</text>`;
    })
    .join("");

  const tickCount = Math.min(points.length, Math.max(2, Math.floor(innerW / 72) + 1));
  const xTicks = Array.from({ length: tickCount }, (_, tick) => {
    const index = tickCount === 1 ? 0 : Math.round(tick * (points.length - 1) / (tickCount - 1));
    const x = xOf(index).toFixed(1);
    return `<line class="chart-axis" x1="${x}" y1="${plotBottom}" x2="${x}" y2="${plotBottom + 5}" />
      <text class="chart-tick" x="${x}" y="${plotBottom + 22}" text-anchor="middle">${points[index].index + 1}</text>`;
  }).join("");

  const path = points.map((item, index) => `${index === 0 ? "M" : "L"}${xOf(index).toFixed(1)},${yOf(item.score).toFixed(1)}`).join(" ");
  const areaPath = `${path} L${xOf(points.length - 1).toFixed(1)},${(padT + innerH).toFixed(1)} L${xOf(0).toFixed(1)},${(
    padT + innerH
  ).toFixed(1)} Z`;

  const color = SPLIT_COLORS[split];
  const dots = points
    .map((item, index) => {
      const latest = index === points.length - 1 ? " latest" : "";
      return `<circle class="chart-dot${latest}" cx="${xOf(index).toFixed(1)}" cy="${yOf(item.score).toFixed(1)}" r="${
        index === points.length - 1 ? 5 : 3.5
      }" style="stroke:${color}"><title>评测 ${item.index + 1} · ${escapeHtml(item.id || split)} · ${formatTick.format(item.score)}</title></circle>`;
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

function donut(svg, items, centerLabel) {
  const total = items.reduce((sum, item) => sum + item.value, 0);
  const cx = 70;
  const cy = 70;
  const radius = 52;
  const thickness = 16;
  if (!total) {
    svg.innerHTML = `<text x="110" y="72" text-anchor="middle" fill="${COLORS.ink3}" font-size="10">无数据</text>`;
    return;
  }
  let angle = -Math.PI / 2;
  const slices = items
    .filter((item) => item.value > 0)
    .map((item, index) => {
      const portion = item.value / total;
      const end = angle + portion * Math.PI * 2;
      const large = portion > 0.5 ? 1 : 0;
      const x1 = cx + Math.cos(angle) * radius;
      const y1 = cy + Math.sin(angle) * radius;
      const x2 = cx + Math.cos(end) * radius;
      const y2 = cy + Math.sin(end) * radius;
      const xi = cx + Math.cos(end) * (radius - thickness);
      const yi = cy + Math.sin(end) * (radius - thickness);
      const xo = cx + Math.cos(angle) * (radius - thickness);
      const yo = cy + Math.sin(angle) * (radius - thickness);
      const path = `M${x1.toFixed(1)},${y1.toFixed(1)} A${radius},${radius} 0 ${large} 1 ${x2.toFixed(1)},${y2.toFixed(1)}
        L${xi.toFixed(1)},${yi.toFixed(1)} A${radius - thickness},${radius - thickness} 0 ${large} 0 ${xo.toFixed(1)},${yo.toFixed(1)} Z`;
      angle = end;
      return `<path class="donut-slice" d="${path}" fill="${item.color}" style="animation-delay:${index * 70}ms">
        <title>${escapeHtml(item.label)}: ${item.value}</title></path>`;
    })
    .join("");
  svg.innerHTML = `${slices}
    <text class="donut-center" x="${cx}" y="${cy - 2}" text-anchor="middle" font-size="15">${total}</text>
    <text x="${cx}" y="${cy + 12}" text-anchor="middle" fill="${COLORS.ink3}" font-size="8.5">${escapeHtml(
      centerLabel || "TOTAL",
    )}</text>`;
}

function animateNumber(node, target, suffix) {
  if (!node) return;
  const from = Number(String(node.dataset.value || "").replace(/[^0-9.-]/g, "")) || 0;
  const to = Number(target) || 0;
  if (from === to) {
    node.textContent = `${fmtNumber(to)}${suffix || ""}`;
    node.dataset.value = String(to);
    return;
  }
  node.dataset.value = String(to);
  const workspace = state.workspaceRequest;
  const start = performance.now();
  const duration = 520;
  const tick = (now) => {
    if (state.workspaceRequest !== workspace) return;
    const ratio = Math.min(1, (now - start) / duration);
    const eased = 1 - Math.pow(1 - ratio, 3);
    const value = from + (to - from) * eased;
    node.textContent = `${fmtNumber(to >= 100 || Number.isInteger(to) ? Math.round(value) : value)}${suffix || ""}`;
    if (ratio < 1) requestAnimationFrame(tick);
    else node.textContent = `${fmtNumber(to)}${suffix || ""}`;
  };
  requestAnimationFrame(tick);
}

/* --------------------------------------------------------------- bootstrap */

async function connect({ startup = false } = {}) {
  const root = $("rootInput").value.trim();
  if (!root) {
    toast("请填写 CO-RSI 项目根目录", "bad");
    return;
  }
  if (state.root && state.root !== root) {
    if (!closeModelSettings()) return;
    state.modelConfig = null;
    state.harnesses = null;
    state.lastRouteHash = "";
    window.rsiAgent?.leave();
    state.workspaceRequest = Symbol(root);
    state.routeRequest = null;
    state.catalog = null;
    state.runs = [];
    state.overview = null;
    state.lastBoard = {};
    state.runsLoading = null;
    state.overviewLoading = null;
    state.detail = null;
    state.detailRequest = null;
    state.selected = null;
    state.comparePicked.clear();
    document.querySelectorAll("[data-page]").forEach((item) => { item.hidden = true; });
    $("detailBody").hidden = true;
    $("runList").innerHTML = "";
    $("recentRuns").innerHTML = "";
    renderTicker();
    renderStatusMix({});
  }
  state.root = root;
  labStorage.setItem("rsiLabRoot", root);
  try {
    if (startup) $("startupStatus").textContent = "读取平台配置…";
    const payload = await api(`/api/bootstrap?root=${encodeURIComponent(root)}&light=1`);
    if (state.root !== root) return;
    state.catalog = payload;
    state.settings = payload.settings || {};
    state.modelConfig = payload.model_config;
    state.harnesses = payload.harnesses;
    if (payload.capabilities) window.rsiLabHost.capabilities = payload.capabilities;
    state.health = payload.health || {};
    renderAgentBackends(payload.agent_backends);
    syncSettingsToForm(payload);
    state.templateImage = null;
    const catalogReady = api(`/api/bootstrap?root=${encodeURIComponent(root)}${startup ? "" : "&refresh=1"}`).then(async (catalog) => {
      if (state.root !== root || state.catalogReady !== catalogReady) return null;
      state.catalog = catalog;
      state.health = catalog.health || {};
      await refreshTemplateHistory();
      if (state.root !== root || state.catalogReady !== catalogReady) return null;
      renderHealth(state.health, catalog);
      renderExperimentSelectors();
      defaultExperimentName();
      return catalog;
    }).catch((error) => {
      if (state.root === root && state.catalogReady === catalogReady) toast(error.message, "bad");
      return null;
    });
    state.catalogReady = catalogReady;
    if (startup) {
      $("startupProgress").value = 1;
    }
    if (startup) {
      // The route already has its own loader. Leave navigation available while it fetches.
      void showRoute().catch((error) => toast(error.message, "bad"));
    } else {
      await showRoute();
    }
    if (startup) $("startupProgress").value = 2;
    startTimers();
    if (!startup) toast("已连接平台目录", "ok");
  } catch (error) {
    toast(error.message, "bad");
  }
}

function assistantEnabled() {
  const host = window.rsiLabHost;
  return host.runtime !== "standalone" || host.capabilities?.assistant === true;
}

function assistantJobKey(root) {
  return "rsiLabExperimentAssistant:" + root;
}

function currentRoute() {
  const hash = location.hash;
  // Keep #/ (including old bookmarks) and the embedded plugin on the workbench.
  const agent = /^#\/agent(?:\/([a-f0-9]{32}))?$/.exec(hash);
  if (assistantEnabled() && (agent || (!hash && window.rsiLabHost.runtime === "standalone"))) {
    return { page: "agent", jobId: agent?.[1] };
  }
  const settings = /^#\/settings(?:\/(harness|models|roles))?$/.exec(hash);
  if (settings) return { page: "settings", tab: settings[1] || "models" };
  if (hash === "#/new") return { page: "new" };
  if (hash === "#/new/dataset") return { page: "dataset" };
  if (hash === "#/runs") return { page: "runs" };
  if (hash.startsWith("#/compare?")) {
    const names = [...new Set(new URLSearchParams(hash.slice("#/compare?".length)).getAll("run"))];
    return { page: "compare", names };
  }
  if (hash.startsWith("#/runs/")) {
    try {
      const name = decodeURIComponent(hash.slice("#/runs/".length));
      if (/^[a-z0-9][a-z0-9._-]*(?:\/[a-z0-9][a-z0-9._-]*)?$/i.test(name)) return { page: "detail", name };
    } catch {
      return { page: "overview" };
    }
  }
  return { page: "overview" };
}

function runRoute(name) {
  return `#/runs/${encodeURIComponent(name)}`;
}

function animateRoute(panel) {
  if (!panel || document.body.classList.contains("booting")
      || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  panel.animate?.(
    [{ opacity: 0, transform: "translateY(7px)" }, { opacity: 1, transform: "translateY(0)" }],
    { duration: 220, easing: "ease-out" },
  );
}

function closeModelSettings(saved = false) {
  if (!state.modelEditor) return true;
  if (!saved && state.modelEditor.isDirty() && !window.confirm("放弃尚未保存的模型和角色设置？")) return false;
  state.modelEditor.destroy();
  state.modelEditor = null;
  return true;
}

function openModelSettings() {
  if (state.modelEditor) return;
  const root = state.root;
  const back = state.lastRouteHash || (assistantEnabled() ? "#/agent" : "#/lab");
  const editor = window.rsiModelSettings.mount($("modelSettingsPage"), {
    config: state.modelConfig,
    tab: currentRoute().tab,
    onTab(tab) {
      const hash = tab === "models" ? "#/settings" : `#/settings/${tab}`;
      if (location.hash !== hash) history.replaceState(null, "", hash);
    },
    harnesses: state.harnesses,
    runtimes: window.rsiLabHost?.capabilities?.planners?.runtimes || [],
    async onHarness(change) {
      if (root !== state.root) throw new Error("工作区已切换，请重新打开环境配置。");
      const result = await post("/api/harnesses", {...change, root});
      if (root !== state.root) throw new Error("请重新打开环境配置。");
      const before = state.harnesses;
      state.harnesses = result.harnesses;
      window.rsiLabHost.capabilities = result.capabilities;
      const available = h => h.items.filter(row => row.connected).map(row => [row.id, row.ready]);
      if (JSON.stringify(available(before)) === JSON.stringify(available(result.harnesses))) return result.harnesses;
      const previous = $("agentBackend").value;
      renderAgentBackends(state.catalog.agent_backends);
      if (previous && harnessReady(previous, "worker")) $("agentBackend").value = previous;
      updateAgentHint();
      if (!state.catalog.catalog_pending) renderExperimentSelectors();
      if (state.page === "agent") window.rsiAgent.enter(root, currentRoute().jobId, true);
      return result.harnesses;
    },
    async onSave(config) {
      if (root !== state.root) throw new Error("工作区已切换，请重新打开模型设置。");
      const result = await post("/api/settings", {root, model_config:config});
      if (root !== state.root || state.modelEditor !== editor) return;
      state.modelConfig = result.model_config;
      state.settings = result.settings;
      state.catalog.model_env = result.model_env;
      renderModelEnv(result.model_env);
      renderHealth(state.health || {}, state.catalog);
      closeModelSettings(true);
      location.hash = back;
      toast("环境配置已保存", "ok");
    },
    onCancel() {
      if (closeModelSettings()) location.hash = back;
    },
  });
  state.modelEditor = editor;
}

async function showRoute() {
  const { page, name, names, jobId } = currentRoute();
  if (page !== "settings") {
    if (!closeModelSettings()) {
      history.replaceState(null, "", "#/settings");
      return;
    }
    state.lastRouteHash = location.hash || (page === "agent" ? "#/agent" : "#/lab");
  }
  $("agentLink").hidden = !assistantEnabled();
  if (page !== "agent") window.rsiAgent?.leave(page === "settings");
  const request = Symbol(page);
  state.routeRequest = request;
  state.page = page;
  if (page !== "new" && $("yamlDialog").open) $("yamlDialog").close();
  const loader = $("routeLoading");
  const panel = document.querySelector(`[data-page="${page}"]`);
  document.querySelectorAll("[data-page]").forEach((item) => { item.hidden = true; });
  loader.hidden = !state.catalog;
  if (page === "runs" && state.runs?.length) {
    renderRuns();
    panel.hidden = false;
    loader.hidden = true;
  }
  if (page === "overview" && state.overview) {
    panel.hidden = false;
    loader.hidden = true;
  }
  document.querySelectorAll("[data-nav]").forEach((link) => {
    if (link.dataset.nav === (page === "detail" || page === "compare" ? "runs" : page === "dataset" ? "new" : page)) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  if (page !== "detail") {
    resetGameReplay();
    state.detailRequest = null;
    state.detailRefresh = false;
    state.selected = null;
    state.detail = null;
    state.logName = null;
  }
  window.scrollTo(0, 0);
  try {
    if (page === "agent") {
      window.rsiAgent.enter(state.root, jobId, Boolean(state.catalog));
      return;
    }
    if (!state.catalog) return;
    if (page === "settings") return openModelSettings();
    if ((page === "new" || page === "dataset") && state.catalogReady) {
      const catalog = await state.catalogReady;
      if (!catalog || state.routeRequest !== request) return;
    }
    if (page === "overview") await loadOverview();
    if (page === "new") {
      updateYamlStatus();
      await loadImages();
    }
    if (page === "dataset") await refreshDatasetJob();
    if (page === "runs") await loadRuns({ fast: false });
    if (page === "detail") await selectRun(name);
    if (page === "compare") await loadComparison(names, request);
  } finally {
    if (state.routeRequest === request) {
      state.routeRequest = null;
      loader.hidden = true;
      panel.hidden = false;
      animateRoute(panel);
    }
  }
}

function renderHealth(health, payload) {
  const chips = [];
  chips.push(
    !health.docker_available
      ? `<span class="chip bad">Docker 缺失</span>`
      : health.docker_error
        ? `<span class="chip warn">Docker 查询失败</span>`
        : `<span class="chip ok">Docker 就绪</span>`,
  );
  if (health.docker_available && !health.docker_error) {
    const count = health.image_count ?? (health.images || []).length;
    chips.push(count
      ? `<span class="chip ok">${count} 个 CO-RSI 镜像</span>`
      : `<span class="chip warn">无 CO-RSI 镜像</span>`);
  }
  const modelEnv = payload.model_env || {};
  const envReady = modelEnv.has_key || modelEnv.repo_env;
  chips.push(
    envReady
      ? `<span class="chip ok">模型凭证就绪</span>`
      : `<span class="chip warn clickable" data-open-api="1">缺少模型凭证 · 点此填写</span>`,
  );
  const warnings = (health.warnings || []).filter((item) =>
    !item.startsWith("未找到模型凭证") && !item.startsWith("未找到 docker") && !item.startsWith("docker 查询失败"),
  );
  warnings.forEach((item) => chips.push(`<span class="chip warn">${escapeHtml(item)}</span>`));
  const holder = $("ticker");
  if (holder) holder.title = [health.docker_error, ...warnings].filter(Boolean).join("\n");
  $("configHint").innerHTML = chips.join(" ");
}

function harnessReady(id, role) {
  return !id || !state.harnesses || state.harnesses.items.some(item =>
    item.id === id && item.connected && item.ready.includes(role));
}

function templateAvailable(item) {
  return !item.error && (isFileRecipe(item) || (harnessReady(item.backend, "target") &&
    (item.frozen_only || harnessReady(item.worker_backend, "worker"))));
}

function renderAgentBackends(backends) {
  const list = backends && backends.length ? backends : [
    { id: "liteagent", label: "沿用算子配置" },
    { id: "codex", label: "codex" },
    { id: "workswarm", label: "workswarm" },
  ];
  $("agentBackend").innerHTML = list
    .filter(item => item.id === "liteagent" || harnessReady(item.id, "worker"))
    .map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.label)}</option>`)
    .join("");
  $("agentBackend").addEventListener("change", updateAgentHint);
  updateAgentHint();
}

function updateAgentHint() {
  const backend = $("agentBackend").value;
  const hints = {
    liteagent: "agentic_mutator 沿用算子配置；其余算子使用各自的配置。",
    codex: "仅配置 agentic_mutator。选中该算子时，镜像需提供 codex CLI。",
    workswarm: "仅配置 agentic_mutator。选中该算子时，镜像需提供 jiuwenswarm-process。",
  };
  $("agentHint").textContent = hints[backend] || "";
}

function syncSettingsToForm(payload) {
  const settings = payload.settings || {};
  if (settings.image) $("imageInput").value = settings.image;
  if (settings.agent_backend && harnessReady(settings.agent_backend, "worker")) $("agentBackend").value = settings.agent_backend;
  if (settings.agent_model) $("agentModel").value = settings.agent_model;
  updateAgentHint();
  renderModelEnv(payload.model_env);
}

function renderModelEnv(modelEnv) {
  const node = $("apiState");
  const hint = $("apiHint");
  if (!node) return;
  const ready = Boolean(modelEnv && modelEnv.has_key);
  const fallback = Boolean(modelEnv && modelEnv.repo_env);
  node.textContent = ready ? "已配置" : fallback ? "用仓库 .env" : "未配置 · 必填";
  node.className = `chip small ${ready ? "ok" : fallback ? "warn" : "bad"}`;
  node.title = ready
    ? `密钥已写入 ${modelEnv.path}（不回显）`
    : fallback
      ? `未写入 model.env，启动时会复用 ${modelEnv.repo_env_path}`
      : "启动真实运行前必须填 API_KEY，或在仓库根放一份 .env";
  if (hint) {
    hint.textContent = ready
      ? `默认连接 · ${state.settings?.model || "已配置"}`
      : fallback
        ? `未写入；将复用 ${modelEnv.repo_env_path}`
        : "请先添加模型连接再启动实验";
  }
}

async function refreshTemplateHistory() {
  if (Array.isArray(state.catalog?.recent_templates)) return;
  try {
    const result = await api(`/api/jobs?root=${encodeURIComponent(state.root)}`);
    state.catalog.recent_templates = Object.values(result.jobs || {})
      .filter((job) => job.experiment)
      .sort((left, right) => String(right.started_at || "").localeCompare(String(left.started_at || "")))
      .map((job) => job.experiment);
  } catch {
    state.catalog.recent_templates = [];
  }
}

function isBundledTemplate(item) {
  if (item.origin === "example" || item.origin === "profile") return true;
  if (item.composed && item.path.split("/").length === 3) return true;
  if (item.scope?.kind === "frozen" && /(^|\/)transfer\//.test(item.path)) return true;
  return item.path.startsWith(`${item.benchmark}/`) && !item.path.slice(item.path.indexOf("/") + 1).includes("/");
}

function isFileRecipe(base) {
  return (
    base?.configuration_kind === "file_recipe"
    || base?.configuration_kind === "model_runner"
    || base?.path?.startsWith("artifact:")
    || base?.path?.startsWith("model:")
    || base?.optimization_objects?.includes("artifact")
    || base?.optimization_objects?.includes("model")
  );
}

function renderExperimentSelectors() {
  const experiments = (state.catalog.experiments || []).filter(templateAvailable);
  const select = $("benchmarkSelect");
  const previous = select.value;
  const currentObject = $("optimizationObject").value;
  const objectsByScenario = new Map();
  const labels = new Map();
  for (const item of experiments) {
    const id = item.benchmark || "未标注";
    const objects = objectsByScenario.get(id) || new Set();
    for (const object of item.optimization_objects || ["harness"]) objects.add(object);
    objectsByScenario.set(id, objects);
    labels.set(id, item.scenario_label || labels.get(id) || id);
  }
  const artifact = [...labels.keys()].filter((id) => objectsByScenario.get(id).has("artifact"));
  const model = [...labels.keys()].filter((id) => objectsByScenario.get(id).has("model"));
  const harness = [...labels.keys()].filter(
    (id) => !objectsByScenario.get(id).has("artifact") && !objectsByScenario.get(id).has("model")
  );
  const group = (title, ids) => ids.length ? `<optgroup label="${title}">${ids.map((id) =>
    `<option value="${escapeHtml(id)}">${escapeHtml(labels.get(id))}</option>`).join("")}</optgroup>` : "";
  select.innerHTML = '<option value="">全部场景</option>'
    + group("Harness 优化", harness)
    + group("产物优化", artifact)
    + group("模型优化", model);
  const objectSelect = $("optimizationObject");
  const hasModelOption = [...objectSelect.options].some((option) => option.value === "model");
  if (model.length && !hasModelOption) objectSelect.add(new Option("Model", "model"));
  if (!model.length && hasModelOption) {
    if (objectSelect.value === "model") objectSelect.value = "harness";
    for (const option of [...objectSelect.options]) {
      if (option.value === "model") objectSelect.remove(option.index);
    }
  }
  const activeObject = objectSelect.value;
  const available = [...labels.keys()].filter((id) => objectsByScenario.get(id).has(activeObject));
  select.value = available.includes(previous) ? previous
    : activeObject === "harness" && available.includes("searchqa") ? "searchqa"
      : available[0] || "";
  renderBaseOptions();
}

function renderBaseOptions(preferredPath = "") {
  const benchmark = $("benchmarkSelect").value;
  const object = $("optimizationObject").value;
  const candidates = (state.catalog.experiments || [])
    .filter((item) => templateAvailable(item) && (!benchmark || (item.benchmark || "未标注") === benchmark)
      && (item.optimization_objects || ["harness"]).includes(object));
  const artifact = object === "artifact" || object === "model" || (candidates.length > 0 && candidates.every(isFileRecipe));
  const harness = $("harnessBase");
  $("harnessBaseField").hidden = artifact;
  const backendOf = (item) => item.backend || "";
  const backends = [...new Set(artifact ? [] : candidates.map(backendOf))];
  const previousBackend = harness.value;
  const preferredBase = candidates.find((item) => item.path === preferredPath);
  const labels = { liteagent: "LiteAgent", jiuwenswarm: "JiuwenSwarm" };
  harness.replaceChildren(...backends.map((id) => new Option(labels[id] || id || "由模板决定", id)));
  harness.disabled = backends.length <= 1;
  harness.value = preferredBase && !artifact ? backendOf(preferredBase)
    : previousBackend && backends.includes(previousBackend) ? previousBackend
      : backends.includes("liteagent") ? "liteagent" : backends.find(Boolean) || "";
  const entries = new Map(candidates.filter((item) => artifact || backendOf(item) === harness.value)
    .map((item) => [item.path, item]));
  const bundled = [...entries.values()].filter((item) => isFileRecipe(item) || isBundledTemplate(item));
  const research = new Map();
  for (const item of bundled) {
    if (!item.research_group) continue;
    if (!research.has(item.research_group)) research.set(item.research_group, []);
    research.get(item.research_group).push(item);
  }
  const researchLabels = {
    transfer: "研究 · 冻结 Harness 跨数据集迁移",
  };
  $("counts").disabled = artifact;
  $("templateImport").disabled = artifact;
  $("yamlOpen").textContent = artifact ? "预览 Recipe YAML" : "高级选项 · 编辑 YAML";
  const recent = [...new Set(state.catalog.recent_templates || [])]
    .map((path) => entries.get(path))
    .filter((item) => item && !isBundledTemplate(item))
    .slice(0, 3);
  const recentPaths = new Set(recent.map((item) => item.path));
  const workspace = [...entries.values()].filter((item) => !isBundledTemplate(item) && !recentPaths.has(item.path));
  const group = (label, items) => !items.length ? "" : `<optgroup label="${label}">${items.map((item) => {
    const counts = item.counts || {};
    const title = isFileRecipe(item) ? item.name : `${item.path} · T${counts.train ?? "—"}/V${counts.val ?? "—"}/T${counts.test ?? "—"}`;
    return `<option value="${escapeHtml(item.path)}">${escapeHtml(title)}</option>`;
  }).join("")}</optgroup>`;
  const ordered = [...bundled, ...recent, ...workspace];
  const select = $("baseSelect");
  select.innerHTML = group("场景自带", bundled.filter((item) => !item.research_group))
    + [...research].map(([id, items]) => group(escapeHtml(researchLabels[id] || id), items)).join("")
    + group("近期运行", recent) + group("工作目录", workspace);
  const preferred = ordered.find((item) => item.path === preferredPath)
    || bundled.find((item) => item.path.endsWith("/evolution.yaml"))
    || ordered[0];
  select.disabled = !preferred;
  ["createBtn", "runBtn"].forEach((id) => { $(id).disabled = !preferred; });
  $("yamlOpen").disabled = !preferred || object === "artifact" || object === "model";
  if (preferred) {
    select.value = preferred.path;
    applyBaseDefaults(preferred);
  } else {
    applyTemplateImage(null);
    $("benchmarkMeta").textContent = object === "model"
      ? state.catalog.model_warnings?.join(" · ") || "当前场景暂无模型模板。"
      : artifact
        ? state.catalog.artifact_warnings?.join(" · ") || "当前场景暂无产物模板。"
        : "";
    select.innerHTML = '<option value="">暂无兼容任务模板</option>';
    renderMethodOptions(null);
  }
}

async function importTemplate(file) {
  if (!file) return;
  const button = $("templateImport");
  button.disabled = true;
  try {
    if (!Array.isArray(state.catalog.method_templates)) throw new Error("请重新启动 Lab 服务以加载新版接口，再导入模板。");
    if (file.size > 256 * 1024) throw new Error("模板文件不能超过 256 KB。");
    const result = await post("/api/experiment", withRoot({
      action: "import-template", filename: file.name, content: await file.text(),
      benchmark: $("benchmarkSelect").value,
    }));
    if (!result.template) throw new Error("当前 Gateway 未加载模板导入功能。");
    state.catalog = await api(`/api/bootstrap?root=${encodeURIComponent(state.root)}&refresh=1`);
    renderExperimentSelectors();
    $("benchmarkSelect").value = result.benchmark;
    $("optimizationObject").value = "harness";
    renderBaseOptions(result.template);
    toast("任务模板已导入", "ok");
  } catch (error) {
    toast(error.message, "bad");
  } finally {
    $("templateFile").value = "";
    button.disabled = false;
  }
}

function currentBase() {
  const path = $("baseSelect").value;
  return (state.catalog.experiments || []).find((item) => item.path === path) || null;
}

const DEFAULT_FULL_POOL = ["aime", "searchqa"];
let attemptsBeforeMethod;

function defaultAttempts() {
  return state.catalog?.scale_defaults?.max_attempts ?? 3;
}

function supportsFullPool(item) {
  return Boolean(item && item.dataset_source !== "local"
    && (state.catalog?.scale_defaults?.full_pool_benchmarks || DEFAULT_FULL_POOL).includes(item.benchmark));
}

function usesPresetDefaults(item) {
  return Boolean(item?.research_group || item?.official_variant || item?.execution_mode);
}

function applyBaseDefaults(item) {
  if (!item) return;
  applyTemplateImage(item.runtime_image || null);
  updateYamlStatus();
  attemptsBeforeMethod = undefined;
  const frozen = item.scope?.kind === "frozen";
  $("maxAttempts").disabled = frozen;
  const artifact = isFileRecipe(item);
  const configured = artifact || usesPresetDefaults(item);
  $("maxAttempts").value = frozen ? 0 : configured ? item.max_attempts ?? defaultAttempts() : defaultAttempts();
  $("tokenLimit").value = configured ? item.token_limit ?? "" : "";
  $("tokenLimit").disabled = item.runner === "cannbench-product";
  const sched = item.scheduling || {};
  const quotas = sched.quotas || {};
  $("maxOperatorCalls").value = quotas.search?.frontier ?? sched.parallelism ?? item.concurrency?.max_operator_calls ?? "";
  $("maxActiveWorkers").value = quotas.compute?.slots ?? sched.parallelism ?? item.concurrency?.max_active_workers ?? "";
  const counts = item.counts || {};
  const complete = supportsFullPool(item);
  const useTemplateSample = configured || !complete || item.path.endsWith("-pilot.yaml");
  $("counts").value = useTemplateSample && [counts.train, counts.val, counts.test].every((value) => Number.isInteger(value))
    ? `${counts.train}/${counts.val}/${counts.test}`
    : "";
  $("counts").placeholder = complete ? "完整数据集，或填写 8/4/4" : "例如 8/4/4";
  const meta = [];
  if (item.research_group && item.method) meta.push(item.method.toUpperCase());
  if (item.backend) meta.push(`agent:${item.backend}`);
  if (item.scoring) meta.push(`scoring:${item.scoring}`);
  if (item.total_timeout) meta.push(`timeout:${Math.round(item.total_timeout / 60)}min`);
  if (item.runner === "cannbench-product") {
    meta.push(item.operator, "支持四路并行优化", "可编辑范围 project/**");
    if (item.missing?.length) meta.push(`缺少依赖：${item.missing.join("、")}`);
  }
  $("benchmarkMeta").textContent = meta.join(" · ");
  renderMethodOptions(item);
}

function applyTemplateImage(image) {
  if ((state.templateImage?.recommended || null) === image) return;
  const input = $("imageInput");
  const picker = $("imageList");
  const previous = state.templateImage?.previous ?? input.value;
  if (image || input.value === state.templateImage?.recommended) {
    input.value = image || previous;
    const exists = [...picker.options].some((option) => option.value === input.value);
    picker.value = exists ? input.value : "__custom__";
    input.hidden = exists;
  }
  state.templateImage = image ? {recommended: image, previous} : null;
}

const BUNDLED_METHOD_TEMPLATES = [
  {
    "id": "gepa",
    "label": "GEPA",
    "description": "适合问答、检索或代码生成等有逐题反馈的任务。通过反思与 Pareto 候选选择优化系统提示词，按评测调用预算停止。",
    "operators": {
      "select": "gepa_pareto_selector",
      "rollout": "gepa_minibatch_sampler",
      "diagnose": "gepa_reflection",
      "optimize": "gepa_instruction",
      "filter": "gepa_minibatch_guard",
      "gate": "population_admission_gate"
    }
  },
  {
    "id": "opro",
    "label": "OPRO",
    "description": "适合能够重复打分的问答、推理或代码生成任务。利用候选提示词的历史成绩，批量搜索更好的系统提示词。",
    "operators": {
      "diagnose": "opro_history",
      "optimize": "opro_text",
      "filter": "resource_guard"
    }
  },
  {
    "id": "ace",
    "label": "ACE",
    "description": "适合反复遇到类似失败模式的问答、推理或工具任务。把成功策略和失败教训积累到系统提示词中的经验手册。",
    "operators": {
      "rollout": "ace_task_stream_sampler",
      "diagnose": "ace_playbook_reflector",
      "optimize": "ace_playbook_updater",
      "filter": "ace_playbook_guard"
    }
  },
  {
    "id": "ahe",
    "label": "AHE",
    "fixed_operator_stages": ["gate"],
    "description": "适合工具调用、代码等 Agent 任务。优化 Harness 的运行流程、工具、配置和提示词，需要场景开放这些资源供编辑。",
    "operators": {
      "rollout": "full_or_random_sampler",
      "diagnose": "ahe_debugger",
      "optimize": "ahe_agentic_mutator",
      "filter": "ahe_manifest_filter",
      "gate": "ahe_attribution_gate"
    }
  }
];

function availableMethods() {
  return state.catalog?.method_templates || BUNDLED_METHOD_TEMPLATES;
}

function currentMethod() {
  return availableMethods().find((item) => item.id === $("methodSelect").value);
}

function renderMethodOptions(base) {
  $("paperModels").hidden = base?.path !== "examples/paper_refinement/recipe.yaml";
  const select = $("methodSelect");
  const preset = (base?.research_group || base?.official_variant) && base.method;
  const label = preset ? `沿用配方 · ${preset.toUpperCase()}` : "沿用任务模板 / 手动配置";
  select.replaceChildren(new Option(base ? label : "暂无兼容方法", ""));
  const artifact = isFileRecipe(base);
  if (artifact) select.options[0].textContent = "手动配置阶段算子";
  select.disabled = !base;
  if (base) {
    for (const method of availableMethods()) {
      if (!(method.optimization_objects || ["harness"]).includes($("optimizationObject").value)) continue;
      const availability = base.method_availability?.[method.id];
      const reason = availability?.reason || base.scope_error || "模板未提供此方法";
      const option = new Option(availability?.available ? method.label : `${method.label} · ${reason}`, method.id);
      option.disabled = !availability?.available;
      option.title = option.disabled ? reason : "";
      select.add(option);
    }
  }
  select.value = "";
  applyMethod();
}

function applyMethod() {
  const method = currentMethod();
  const base = currentBase();
  const cannParallel = base?.runner === "cannbench-product" && method?.id === "tree_exploration";
  $("cannParallelFields").hidden = !cannParallel;
  const description = method?.description || base?.description || "";
  const gatewayHint = Array.isArray(state.catalog?.method_templates) ? "" : "更新 Lab 服务后可使用方法模板与 YAML 导入。";
  const ahe = base?.method_availability?.ahe;
  const aheHint = base?.scope?.kind !== "frozen" && ahe?.available === false ? `AHE：${ahe.reason}` : "";
  $("methodDescription").textContent = [description, aheHint, gatewayHint].filter(Boolean).join(" ");
  const attempts = $("maxAttempts");
  if (method && attemptsBeforeMethod === undefined) {
    attemptsBeforeMethod = attempts.value;
    attempts.value = "";
  } else if (!method && attemptsBeforeMethod !== undefined) {
    if (!attempts.value) attempts.value = attemptsBeforeMethod;
    attempts.placeholder = "";
    attemptsBeforeMethod = undefined;
  }
  renderEditableScope();
  updateYamlStatus();
  renderOperatorFields();
}

function scopeIdentity() {
  return JSON.stringify([state.root, $("baseSelect").value, $("methodSelect").value, $("optimizationObject").value]);
}

function displayScope(selection) {
  const frozen = selection.kind === "frozen";
  const scopePaths = $("scopePaths");
  scopePaths.dataset.frozen = String(frozen);
  const configurable = selection.kind === "files" && selection.available;
  const entries = configurable ? selection.files : selection.rules;
  if (frozen) {
    $("scopeMessage").textContent = selection.frozen_reason === "transfer"
      ? "本次仅评估迁移得到的资源，演进次数为 0。"
      : "本次仅评估初始资源，演进次数为 0。";
  } else {
    const message = configurable ? "勾选要写入配置的具体文件。"
      : selection.kind === "instruction" ? "由所选方法固定为 Target 指令文件。"
      : entries?.length ? "沿用模板的路径规则及模块，通配规则会保留。" : "当前模板未开放可编辑资源。";
    $("scopeMessage").textContent = selection.reason || message;
  }
  const groups = new Map();
  for (const {path, component, modules} of (selection.available || frozen ? entries || [] : [])) {
    const group = modules?.length ? modules.join(" / ") : component || "";
    if (!groups.has(group)) groups.set(group, []);
    const tag = configurable ? "label" : "div";
    groups.get(group).push(`<${tag} class="scope-choice">
      ${configurable ? `<input type="checkbox" value="${escapeHtml(path)}" checked />` : ""}
      <code>${escapeHtml(path)}</code></${tag}>`);
  }
  scopePaths.hidden = groups.size === 0;
  scopePaths.innerHTML = [...groups].map(([group, items]) => `<div role="group" aria-label="${escapeHtml(group)}">
    ${group ? `<span class="meta">${escapeHtml(group)}</span>` : ""}${items.join("")}</div>`).join("");
}

async function renderEditableScope() {
  const base = currentBase();
  const method = $("methodSelect").value;
  const identity = scopeIdentity();
  const request = Symbol();
  state.scopeRequest = request;
  state.scopeSelection = null;
  $("editableScope").hidden = !base;
  $("scopePaths").innerHTML = "";
  $("scopePaths").hidden = true;
  if (!base) return;
  if (isFileRecipe(base)) {
    const files = (base.editable_files || []).map(path => ({path, component: "artifact"}));
    displayScope({available: true, kind: "files", files});
    if (files.length) $("scopeMessage").textContent = "勾选允许改动的文件，其余文件保留为只读参考。";
    return;
  }
  if (!state.catalog?.scope_control) {
    displayScope({available: false, reason: "当前 CO-RSI 项目未提供范围查询。"});
    return;
  }
  $("scopeMessage").textContent = "正在读取编辑范围…";
  let selection;
  try {
    ({selection} = await post("/api/experiment", withRoot({action: "scope", base: base.path, method})));
  } catch (error) {
    selection = {available: false, reason: error.message};
  }
  if (state.scopeRequest !== request || scopeIdentity() !== identity) return;
  state.scopeSelection = {identity, ...selection};
  if (method) $("maxAttempts").placeholder = selection.loop?.max_attempts ?? "";
  if (selection.available || selection.kind === "frozen") {
    const frozen = selection.kind === "frozen";
    $("maxAttempts").disabled = frozen;
    if (frozen) $("maxAttempts").value = 0;
  }
  displayScope(selection);
  renderOperatorFields();
  updateYamlStatus();
}

function selectedScope() {
  return [...$("scopePaths").querySelectorAll("input:checked")];
}

function renderOperatorFields() {
  const base = currentBase();
  const method = currentMethod();
  const inherited = {...(base?.operators || {}), ...(method?.optimization_objects?.includes("artifact") ? method.operators : {})};
  if (base?.operators?.filter) inherited.filter = base.method_operators?.[method?.id]?.filter || base.operators.filter;
  if (method?.id === "artifact_single" && base?.operators?.gate) inherited.gate = base.method_operators?.[method.id]?.gate || base.operators.gate;
  const container = $("operatorFields");
  const stages = (state.catalog && state.catalog.stages) || [];
  const operators = (state.catalog && state.catalog.operators) || [];
  const artifact = isFileRecipe(base);
  const resolved = state.scopeSelection?.identity === scopeIdentity() ? state.scopeSelection : null;
  const effective = resolved?.operators || method?.operators || inherited;
  const fixed = resolved?.fixed_operator_stages || method?.fixed_operator_stages || base?.fixed_operator_stages || [];
  let editable = false;
  container.innerHTML = stages
    .filter(({stage}) => method || base?.method ? Object.hasOwn(effective, stage) && effective[stage] : true)
    .map((stage) => {
      const artifactOptions = (method?.optimization_objects?.includes("artifact") ? (base?.runner === "cannbench-product" ? base.operator_choices?.[stage.stage] : method.operator_choices?.[stage.stage]) : base?.operator_choices?.[stage.stage]) || [];
      if ((method && !artifact) || fixed.includes(stage.stage) || base?.locked_operator_stages?.includes(stage.stage) || (artifact && !artifactOptions.length)) {
        return `<label class="operator-row"><span><i class="dot set"></i>${escapeHtml(stage.label)}</span>
          <select data-stage="${stage.stage}" disabled><option>${escapeHtml((effective[stage.stage] || "—") + (fixed.includes(stage.stage) ? "（固定）" : ""))}</option></select></label>`;
      }
      editable = true;
      const options = artifact
        ? artifactOptions.filter((name) => name !== inherited[stage.stage]).map((name) => ({name}))
        : operators.filter((item) => item.stage === stage.stage && (item.registered || item.name === inherited[stage.stage]));
      const inheritLabel = effective[stage.stage] || "保持未覆盖";
      const optionHtml = [`<option value="">${escapeHtml(inheritLabel)}</option>`]
        .concat(
          options.filter((item) => item.name !== effective[stage.stage]).map(
            (item) =>
              `<option value="${escapeHtml(item.name)}" title="${escapeHtml(item.summary || "")}">${escapeHtml(
                item.name,
              )}</option>`,
          ),
        )
        .join("");
      return `<label class="operator-row"><span><i class="dot"></i>${escapeHtml(stage.label)}</span>
        <select data-stage="${stage.stage}">${optionHtml}</select></label>`;
    })
    .join("");
  if (editable) container.innerHTML += '<button class="btn ghost small" type="button" id="resetOperators">恢复默认</button>';
  if (artifact && base.operator_configs) {
    const flowDefaults = method?.optimization_objects?.includes("artifact") ? {...method.orchestrator_config, ...base.orchestrator_config, ...(method.id === "artifact_group" ? {num_agents: base.task_agents?.length} : {})} : base.orchestrator_config;
    const operatorDefaults = {...(method?.operator_configs || base.operator_configs)};
    for (const stage of Object.keys(base.operator_configs)) {
      if (stage === "filter" || base.operators?.[stage] === inherited[stage]) operatorDefaults[stage] = base.operator_configs[stage];
    }
    container.innerHTML += `<details class="artifact-parameters"><summary>通用算子与编排参数</summary>
      <p>留空继承；填写 JSON 仅覆盖指定字段。群体人数须与任务方向文件数量一致。</p>
      <label>编排参数<textarea id="artifactFlowConfig" rows="5" spellcheck="false" placeholder="${escapeHtml(JSON.stringify(flowDefaults || {}, null, 2))}"></textarea></label>
      <label>各阶段算子参数<textarea id="artifactOperatorConfig" rows="10" spellcheck="false" placeholder="${escapeHtml(JSON.stringify(operatorDefaults, null, 2))}"></textarea></label>
      <p>${(base.task_agents || []).map(agent => escapeHtml(agent.id + " → " + (agent.objective_file || agent.objective))).join("<br>")}</p>
      </details>`;
  }
  const editableSelects = container.querySelectorAll("select:not([disabled])");
  if (editable) $("resetOperators").addEventListener("click", () => {
    editableSelects.forEach((select) => {
      select.value = "";
      select.dispatchEvent(new Event("change"));
    });
  });
  editableSelects.forEach((select) => {
    const dot = select.closest(".operator-row").querySelector(".dot");
    const sync = () => dot.classList.toggle("set", Boolean(select.value));
    select.addEventListener("change", sync);
    sync();
  });
}

function defaultExperimentName() {
  if ($("expName").value.trim()) return;
  const now = new Date();
  const pad = (value) => String(value).padStart(2, "0");
  $("expName").value = `rsi-lab-${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(
    now.getHours(),
  )}${pad(now.getMinutes())}`;
}

function collectForm() {
  if (!$("baseSelect").value) throw new Error("请选择任务模板");
  if (!state.catalog?.scale_defaults) {
    throw new Error("请重新启动 Lab 服务以加载新版接口，再使用新的运行规模。");
  }
  const base = currentBase();
  const operators = {};
  document.querySelectorAll("#operatorFields select").forEach((select) => {
    if (!select.disabled && select.value) operators[select.dataset.stage] = select.value;
  });
  const counts = {};
  const raw = $("counts").disabled ? "" : $("counts").value.trim();
  const full = supportsFullPool(currentBase()) && (!raw || raw.toLowerCase() === "all" || raw === "全量");
  if (raw && !full) {
    const parts = raw.split(/[/,\s]+/).filter(Boolean).map(Number);
    const minimum = currentBase()?.dataset_source === "local" ? 0 : 1;
    if (parts.length !== 3 || parts.some((value) => !Number.isSafeInteger(value) || value < minimum) || parts[2] < 1) {
      throw new Error("Train/Validation/Test 需要三个数字，例如 8/4/4");
    }
    counts.train = parts[0];
    counts.val = parts[1];
    counts.test = parts[2];
  }
  const name = $("expName").value.trim().toLowerCase();
  if (!name) throw new Error("请填写实验名");
  const payload = {
    root: state.root,
    base: $("baseSelect").value,
    harness_revision: state.harnesses?.revision,
    method: $("methodSelect").value,
    optimization_object: $("optimizationObject").value,
    name,
    operators,
    counts,
    counts_mode: full ? "full" : "sample",
    training_mode: "attempts",
    image: $("imageInput").value.trim(),
    agent_backend: $("agentBackend").value,
    agent_model: $("agentModel").value.trim(),
  };
  if (payload.base === "examples/paper_refinement/recipe.yaml") {
    payload.paper_model = $("paperModel").value.trim();
    payload.paper_endpoint = $("paperEndpoint").value.trim();
  }
  if (base?.operator_configs && isFileRecipe(base)) {
    for (const [id, key] of [["artifactFlowConfig", "orchestrator_config"], ["artifactOperatorConfig", "operator_configs"]]) {
      const raw = $(id)?.value.trim();
      if (!raw) continue;
      let value;
      try { value = JSON.parse(raw); } catch { throw new Error("通用算子与编排参数必须是有效 JSON"); }
      if (!value || Array.isArray(value) || typeof value !== "object") throw new Error("参数必须为 JSON 对象");
      payload[key] = value;
    }
  }
  if (base?.runner === "cannbench-product" && payload.method === "tree_exploration") {
    for (const [id, key] of [["cannExplorationWorkers", "exploration_workers"], ["cannEvaluationWorkers", "evaluation_workers"]]) {
      const count = Number($(id).value);
      if (!Number.isSafeInteger(count) || count < 1) throw new Error("探索与测评并行数必须为正整数");
      payload[key] = count;
    }
  }
  const maxAttempts = $("maxAttempts").value.trim();
  if (maxAttempts || !payload.method) {
    payload.max_attempts = maxAttempts ? Number(maxAttempts) : defaultAttempts();
    if (!Number.isSafeInteger(payload.max_attempts) || payload.max_attempts < (payload.method ? 1 : 0)) {
      throw new Error("请填写有效的最大尝试次数");
    }
  }
  const tokenLimit = $("tokenLimit").value.trim();
  payload.token_limit = tokenLimit ? Number(tokenLimit) : null;
  if (state.catalog.scope_control && payload.optimization_object === "harness") {
    const scope = state.scopeSelection;
    if (scope?.identity !== scopeIdentity()) throw new Error("请等待当前编辑范围加载完成");
    if (!scope.available) throw new Error(scope.reason);
    if (scope.kind === "files") {
      const selected = selectedScope();
      if (!selected.length) throw new Error("请至少选择一个可编辑文件");
      payload.editable_paths = selected.map((item) => item.value);
    }
  }
  for (const [input, key] of [["maxOperatorCalls", "max_operator_calls"], ["maxActiveWorkers", "max_active_workers"]]) {
    const text = $(input).value.trim();
    if (!text) continue;
    const value = Number(text);
    if (!Number.isSafeInteger(value) || value < 1) throw new Error(`${key} 必须是正整数`);
    payload[key] = value;
  }

  const artifactFiles = currentBase()?.editable_files;
  if (usesPresetDefaults(base) && !payload.method) {
    const sameCounts = full
      ? ["train", "val", "test"].every((split) => base.counts?.[split] === "all")
      : ["train", "val", "test"].every((split) => counts[split] === base.counts?.[split]);
    if (sameCounts) {
      delete payload.counts;
      delete payload.counts_mode;
    }
    if (payload.max_attempts === base.max_attempts) {
      delete payload.max_attempts;
      delete payload.training_mode;
    }
    if (payload.token_limit === base.token_limit) delete payload.token_limit;
  }
  if (payload.optimization_object === "artifact" && artifactFiles?.length) {
    const selected = selectedScope();
    if (!selected.length) throw new Error("请至少选择一个可编辑文件");
    if (selected.length !== artifactFiles.length) {
      payload.editable_paths = selected.map((item) => item.value);
    }
  }
  return payload;
}

function yamlTemplateSelection() {
  return JSON.stringify([$("optimizationObject").value, $("baseSelect").value, $("methodSelect").value,
    selectedScope().map((input) => input.value)]);
}

function activeYaml() {
  const source = state.yamlSource;
  return source?.root === state.root && source.template === yamlTemplateSelection() ? source : null;
}

function updateYamlStatus() {
  const source = activeYaml();
  const status = $("yamlActive");
  status.hidden = !source;
  if (source) {
    const editable = source.surface?.editable;
    status.textContent = Array.isArray(editable)
      ? `已应用高级 YAML · 实际可编辑：${editable.join("、") || "无"}`
      : "已应用高级 YAML，生成和运行将使用编辑后的配置。";
  }
}

async function openYamlEditor() {
  const dialog = $("yamlDialog");
  const button = $("yamlOpen");
  button.disabled = true;
  try {
    if (!state.catalog?.yaml_editor) throw new Error("请重新启动 Lab 服务，以加载 YAML 编辑服务。");
    const root = state.root;
    const template = yamlTemplateSelection();
    const source = activeYaml();
    const draft = source || await post("/api/experiment", {...collectForm(), action: "preview-yaml"});
    if (state.page !== "new" || state.root !== root || yamlTemplateSelection() !== template) return;
    if (!source && !draft.preview) throw new Error("当前服务未加载 YAML 草稿功能");
    const artifact = isFileRecipe(currentBase());
    $("yamlText").value = draft.content;
    $("yamlText").readOnly = Boolean(artifact);
    $("yamlHeading").textContent = artifact ? "预览产物 Recipe" : "编辑实验 YAML";
    $("yamlStatus").textContent = "";
    $("yamlValidate").hidden = Boolean(artifact);
    $("yamlApply").hidden = Boolean(artifact);
    $("yamlRestore").hidden = !source || artifact;
    dialog.showModal();
    $("yamlText").focus();
  } catch (error) {
    toast(error.message, "bad");
  } finally {
    button.disabled = !currentBase();
  }
}

function yamlPayload(action, content) {
  const name = $("expName").value.trim().toLowerCase();
  if (!name) throw new Error("请填写实验名");
  return withRoot({action, content, name, image: $("imageInput").value.trim()});
}

async function validateEditedYaml(apply) {
  const dialog = $("yamlDialog");
  const status = $("yamlStatus");
  const editor = $("yamlText");
  const content = editor.value;
  const root = state.root;
  const template = yamlTemplateSelection();
  const request = Symbol();
  state.yamlRequest = request;
  const controls = [$("yamlValidate"), $("yamlApply"), $("yamlRestore")];
  controls.forEach((button) => { button.disabled = true; });
  status.textContent = "正在校验…";
  status.dataset.invalid = "false";
  try {
    const result = await post("/api/experiment", yamlPayload("validate-yaml", content));
    if (!dialog.open || state.yamlRequest !== request || state.root !== root || yamlTemplateSelection() !== template) return;
    if (!result.validated) throw new Error("当前服务未加载 YAML 校验功能");
    if (editor.value !== content) {
      status.textContent = "内容已修改，请重新校验。";
      return;
    }
    status.textContent = "校验通过";
    if (apply) {
      state.yamlSource = {root, template, content, surface: result.surface};
      updateYamlStatus();
      dialog.close();
    }
  } catch (error) {
    if (state.yamlRequest === request && dialog.open) {
      status.textContent = error.message;
      status.dataset.invalid = "true";
    }
  } finally {
    if (state.yamlRequest === request) controls.forEach((button) => { button.disabled = false; });
  }
}

function experimentPayload() {
  const source = activeYaml();
  return source ? yamlPayload("save-yaml", source.content) : collectForm();
}

async function createOnly() {
  try {
    const payload = experimentPayload();
    const result = await post("/api/experiment", payload);
    toast(`已生成 ${result.path}（展开链 ${result.chain.length} 层）`, "ok");
    labStorage.setItem("rsiLabLastExperiment", result.path);
  } catch (error) {
    toast(error.message, "bad");
  }
}

function renderDatasetJob(job) {
  const steps = {copy: "准备独立工作区", agent: "Agent 正在适配", "prepare-data": "下载并准备数据", validate: "验证数据集与 Experiment", validated: "验证通过，待启用", done: "已启用", cancelling: "正在取消", cancelled: "已取消"};
  $("datasetStatus").textContent = job.error || [steps[job.step], job.validation].filter(Boolean).join(" · ");
  $("datasetStart").disabled = job.status === "running";
  $("datasetCancel").hidden = job.status !== "running";
  $("datasetCancel").disabled = job.step === "cancelling";
  $("datasetApply").hidden = job.status !== "review";
  $("datasetFiles").hidden = !(job.files || []).length;
  $("datasetFiles").textContent = [
    (job.files || []).join("\n"), job.diff,
  ].filter(Boolean).join("\n\n");
  $("datasetStatus").title = job.log_dir || "";
  const native = job.native || {};
  const session = $("datasetNative");
  session.hidden = !native.session_id;
  session.textContent = native.session_id ? [
    `Agent 代码任务 ${native.title}`,
    job.step === "agent" ? native.progress : "",
    native.tool_calls ? `${native.tool_calls} 次工具调用` : "",
  ].filter(Boolean).join(" · ") : "";
  session.title = native.session_id || "";
}

async function refreshDatasetJob() {
  const id = labStorage.getItem(`rsiDatasetJob:${state.root}`);
  if (!id || state.datasetLoading) return;
  state.datasetLoading = true;
  try {
    const job = await api(`/api/dataset-import?root=${encodeURIComponent(state.root)}&id=${encodeURIComponent(id)}`);
    state.datasetJob = job;
    renderDatasetJob(job);
  } catch (error) {
    $("datasetStatus").textContent = error.message;
    $("datasetStart").disabled = false;
  } finally {
    state.datasetLoading = false;
  }
}

async function inspectDatasetSource() {
  const preview = $("datasetPreview");
  preview.hidden = false;
  try {
    const result = await post("/api/dataset-import", withRoot({ action: "inspect", source: $("datasetSource").value }));
    const fields = Object.entries(result.fields || {}).map(([field, type]) => `${field} (${type})`);
    preview.textContent = [result.summary, ...fields].join(" · ");
  } catch (error) {
    preview.textContent = error.message;
  }
}

async function cancelDatasetJob() {
  if (!state.datasetJob) return;
  $("datasetCancel").disabled = true;
  try {
    const job = await post("/api/dataset-import", withRoot({ action: "cancel", id: state.datasetJob.id }));
    state.datasetJob = job;
    renderDatasetJob(job);
  } catch (error) {
    $("datasetStatus").textContent = error.message;
    $("datasetCancel").disabled = false;
  }
}

async function startDatasetJob() {
  if (window.rsiLabHost?.capabilities?.dataset_agent === false) {
    $("datasetStatus").textContent = "生成数据集适配代码需要启用助手并配置 Codex CLI。使用现有模板进行规划不需要 Codex。";
    return;
  }
  $("datasetStart").disabled = true;
  $("datasetApply").hidden = true;
  $("datasetFiles").hidden = true;
  try {
    const job = await post("/api/dataset-import", withRoot({
      slug: $("datasetSlug").value,
      source: $("datasetSource").value,
      notes: $("datasetNotes").value,
    }));
    labStorage.setItem(`rsiDatasetJob:${state.root}`, job.id);
    state.datasetJob = job;
    renderDatasetJob(job);
  } catch (error) {
    $("datasetStatus").textContent = error.message;
    $("datasetStart").disabled = false;
  }
}

async function applyDatasetJob() {
  if (!state.datasetJob) return;
  $("datasetApply").disabled = true;
  try {
    const job = await post("/api/dataset-import", withRoot({ action: "apply", id: state.datasetJob.id }));
    const payload = await api(`/api/bootstrap?root=${encodeURIComponent(state.root)}&refresh=1`);
    state.catalog = payload;
    renderExperimentSelectors();
    $("benchmarkSelect").value = job.slug;
    renderBaseOptions(job.experiment);
    renderDatasetJob(job);
    location.hash = "#/new";
  } catch (error) {
    $("datasetStatus").textContent = error.message;
  } finally {
    $("datasetApply").disabled = false;
  }
}

async function createAndRun() {
  try {
    const payload = experimentPayload();
    const connection_revision = state.modelConfig?.revision || "";
    const runPreset = !connection_revision && usesPresetDefaults(currentBase()) && !activeYaml() && !payload.method && !payload.counts_mode
      && payload.max_attempts === undefined && payload.token_limit === undefined
      && payload.max_operator_calls === undefined && payload.max_active_workers === undefined
      && !Object.keys(payload.operators).length
      && (currentBase().operators?.optimize !== "agentic_mutator"
        || !["codex", "workswarm"].includes(payload.agent_backend));
    const experiment = runPreset ? {path: payload.base} : await post("/api/experiment", payload);
    labStorage.setItem("rsiLabLastExperiment", experiment.path);
    const started = await post(
      "/api/start",
      withRoot({
        run_name: payload.name,
        experiment: experiment.path,
        image: payload.image,
        connection_revision,
        harness_revision: state.harnesses?.revision,
        dry_run: true,
        steps: ["prepare", "init", "run"],
      }),
    );
    const preview = $("commandPreview");
    preview.hidden = false;
    preview.textContent = (started.commands || [])
      .map((command) => `# ${command.step}\n${command.display}`)
      .join("\n\n");
    if (started.ready === false) {
      toast(`缺少运行依赖：${started.missing.join("、")}`, "bad");
      return;
    }
    if (!$("confirmRun").checked) {
      toast("已展示 dry-run 命令。勾选「确认调用真实模型」后再点一次即可启动", "ok");
      return;
    }
    const launched = await post(
      "/api/start",
      withRoot({
        run_name: payload.name,
        experiment: experiment.path,
        image: payload.image,
        connection_revision,
        harness_revision: state.harnesses?.revision,
        dry_run: false,
        confirm: true,
        steps: ["prepare", "init", "run"],
      }),
    );
    toast(`已启动 ${launched.job.run_name}`, "ok");
    location.hash = runRoute(launched.job.run_name);
  } catch (error) {
    toast(error.message, "bad");
  }
}

async function saveApiSettings() {
  try {
    const body = withRoot({
      image: ($("imageInput").value === state.templateImage?.recommended
        ? state.templateImage.previous : $("imageInput").value).trim(),
      agent_backend: $("agentBackend").value,
      agent_model: $("agentModel").value.trim(),
    });
    const result = await post("/api/settings", body);
    state.settings = result.settings;
    renderModelEnv(result.model_env);
    renderHealth(state.health || {}, { model_env: result.model_env });
    toast("已保存镜像与算子偏好", "ok");
  } catch (error) {
    toast(error.message, "bad");
  }
}

function renderImagePicker(images) {
  const picker = $("imageList");
  const input = $("imageInput");
  const selected = input.value.trim();
  const names = new Set(images.map((item) => item.name));
  const coRsi = images.filter((item) => /^corsi/i.test(item.name));
  const others = images.filter((item) => !/^corsi/i.test(item.name));
  const group = (label, entries) => entries.length
    ? `<optgroup label="${label}">${entries.map((item) =>
      `<option value="${escapeHtml(item.name)}">${escapeHtml(item.name)}</option>`).join("")}</optgroup>`
    : "";
  picker.innerHTML = group("CO-RSI", coRsi) + group("其他本地镜像", others)
    + '<option value="__custom__">手动输入镜像</option>';
  const preferred = names.has("corsi-cannbench-runtime:local")
    ? "corsi-cannbench-runtime:local"
    : (coRsi[0] || images[0])?.name || "";
  input.value = selected || preferred;
  picker.value = names.has(input.value) ? input.value : "__custom__";
  input.hidden = picker.value !== "__custom__";
}

async function loadImages(force = false) {
  try {
    const refresh = force ? "&force=1" : "";
    const payload = await api(`/api/images?root=${encodeURIComponent(state.root)}${refresh}`);
    renderImagePicker(payload.images || []);
  } catch (error) {
    if (force) toast(error.message, "bad");
    if ($("imageList").value === "__custom__") $("imageInput").hidden = false;
  }
}

/* -------------------------------------------------------------------- runs */

async function loadRuns(options = {}) {
  if (!state.root) return;
  if (state.runsLoading) {
    if (!options.fast && state.runsLoadingFast) {
      await state.runsLoading;
      return loadRuns(options);
    }
    return state.runsLoading;
  }
  state.runsLoadingFast = Boolean(options.fast);
  const request = loadRunsInner(options);
  state.runsLoading = request;
  try {
    await request;
  } finally {
    if (state.runsLoading === request) state.runsLoading = null;
  }
}

async function loadRunsInner(opts) {
  const root = state.root;
  const workspace = state.workspaceRequest;
  const stopped = $("showStopped").checked ? "1" : "0";
  const light = opts.light ?? state.runs.length === 0;
  try {
    const payload = await api(
      `/api/runs?root=${encodeURIComponent(root)}&stopped=${opts.fast ? "0" : stopped}${light ? "&light=1" : ""}`,
    );
    if (state.root !== root || state.workspaceRequest !== workspace) return;
    state.runs = payload.runs || [];
    state.runsSummaryPending = Boolean(payload.summary_pending);
    renderRuns();
    renderTicker();
    if (state.runsSummaryPending) {
      setTimeout(() => {
        if (state.root === root && state.workspaceRequest === workspace && state.page === "runs") {
          void loadRuns({ ...opts, light: false });
        }
      }, 0);
    }
  } catch (error) {
    if (state.root !== root || state.workspaceRequest !== workspace) return;
    if (state.runs.length) {
      renderRuns();
      $("runsTitle").textContent += ` · 查询失败：${error.message}`;
    } else {
      $("runList").innerHTML = `<div class="empty">状态待确认 · ${escapeHtml(error.message)}</div>`;
    }
  }
}

function renderRuns() {
  renderCompareSelection();
  const filter = ($("runFilter").value || "").trim().toLowerCase();
  const visible = filter ? state.runs.filter((run) => run.name.toLowerCase().includes(filter)) : state.runs;
  $("runsTitle").textContent = `实验记录 ${visible.length}/${state.runs.length}${state.runsSummaryPending ? " · 评分与用量加载中" : ""}`;
  if (!visible.length) {
    $("runList").innerHTML = `<div class="empty">${
      state.runs.length ? "没有匹配的运行名" : "local_runs 下还没有运行记录"
    }</div>`;
    return;
  }
  $("runList").innerHTML = visible
    .map((run) => {
      const picked = state.comparePicked.has(run.name);
      const active = (state.compareMode ? picked : run.name === state.selected) ? " active" : "";
      const job = run.status;
      const series = (state.lastBoard[run.name] || {}).series || [];
      const values = series.map((item) => item.score).filter((value) => typeof value === "number");
      const spark = values.length > 1 ? sparkline(values, 62, 18, run.live ? COLORS.blue : COLORS.accent) : "";
      const sub = run.has_result
        ? "result.json"
        : run.kind === "container" && !run.data_loaded
          ? run.container_state === "volume"
            ? "历史 · 点击载入"
            : "点击加载"
          : "";
      return `<button class="run-row${active}" data-name="${escapeHtml(run.name)}" ${state.compareMode ? `aria-pressed="${picked}"` : ""} title="${escapeHtml(
        run.container || run.run_root || "",
      )}">
        <span>
          <span class="run-name" title="${escapeHtml(run.name)}">${state.compareMode ? `<span class="compare-check" aria-hidden="true">${picked ? "✓" : ""}</span>` : ""}${escapeHtml(run.name)}</span>
          ${sub || run.sync_error ? `<span class="run-sub">${escapeHtml(run.sync_error || sub)}</span>` : ""}
        </span>
        <svg class="run-spark" viewBox="0 0 62 18" preserveAspectRatio="none">${spark}</svg>
        <span class="run-state">${statusChip(job)}${
          run.live ? `<span class="chip busy small">LIVE</span>` : ""
        }</span>
        <span class="run-time" title="${escapeHtml(fmtTimeFull(run.updated_at))}">${escapeHtml(
          fmtTime(run.updated_at, { short: true }),
        )}</span>
      </button>`;
    })
    .join("");
  $("runList").querySelectorAll(".run-row").forEach((row) => {
    row.addEventListener("click", () => {
      if (state.compareMode) toggleCompareRun(row);
      else location.hash = runRoute(row.dataset.name);
    });
  });
}

let gameReplayKey = null;
let gameReplayRequest = 0;
let gameReplayPort = null;
let gameReplayTimer = null;
function resetGameReplay() {
  gameReplayKey = null;
  gameReplayRequest++;
  if (gameReplayPort) gameReplayPort.close();
  gameReplayPort = null;
  clearTimeout(gameReplayTimer);
  gameReplayTimer = null;
  $('gameReplayFrame').onload = null;
  $('gameReplayFrame').removeAttribute('src');
  $('gameReplayFrame').hidden = true;
  $('tabBtnGame').hidden = true;
}
function renderGameReplay() {
  const replay = state.detail?.game_replay;
  $('tabBtnGame').hidden = !replay;
  if (!replay) { resetGameReplay(); return; }
  const key = `${state.selected}:${replay.snapshot_id}:${replay.seed}:${replay.purpose}`;
  if (gameReplayKey && gameReplayKey !== key) resetGameReplay();
  $('tabBtnGame').hidden = false;
  $('gameReplaySummary').textContent = replay.ready
    ? `当前最佳版本 ${replay.snapshot_id.slice(0,12)} · ${replay.game_id} · ${replay.purpose === "showcase" ? "独立展示" : (replay.split || "历史对局")} · 种子 ${replay.seed}`
    : '当前最佳版本的对局正在生成，完成后可播放。';
  if (!$('tab-game').hidden && replay.ready && gameReplayKey !== key) loadGameReplay();
}
async function loadGameReplay(force = false) {
  const replay = state.detail?.game_replay;
  if (!replay?.ready) return;
  const key = `${state.selected}:${replay.snapshot_id}:${replay.seed}:${replay.purpose}`;
  if (!force && gameReplayKey === key) return;
  const request = ++gameReplayRequest;
  gameReplayKey = key;
  const caption = `当前最佳版本 ${replay.snapshot_id.slice(0,12)} · ${replay.game_id} · ${replay.purpose === "showcase" ? "独立展示" : (replay.split || "历史对局")} · 种子 ${replay.seed}`;
  const current = () => request === gameReplayRequest && key === `${state.selected}:${state.detail?.game_replay?.snapshot_id}:${state.detail?.game_replay?.seed}:${state.detail?.game_replay?.purpose}`;
  const fail = message => {
    if (!current()) return;
    clearTimeout(gameReplayTimer);
    if (gameReplayPort) gameReplayPort.close();
    gameReplayPort = null;
    gameReplayKey = null;
    $('gameReplaySummary').textContent = `${caption} · ${message}`;
  };
  if (gameReplayPort) gameReplayPort.close();
  clearTimeout(gameReplayTimer);
  $('gameReplayFrame').hidden = true;
  $('gameReplaySummary').textContent = `${caption} · 正在读取回放…`;
  try {
    const query = new URLSearchParams({root:state.root, name:state.selected, snapshot:replay.snapshot_id});
    const result = await api(`/api/game-replay?${query}`);
    if (!current()) return;
    if (!/^[a-z][a-z0-9-]*$/.test(replay.game_id)) throw new Error('无效的游戏类型');
    // Parse data without executing the API's HTML. Executable assets are served
    // as a real component page, rather than an inherited about:srcdoc document.
    const document = new DOMParser().parseFromString(result.html, 'text/html');
    const data = document.getElementById('data');
    if (!data) throw new Error('回放缺少对局数据');
    const payload = JSON.parse(data.textContent);
    const frame = $('gameReplayFrame');
    frame.onload = () => {
      if (!current()) return;
      const channel = new MessageChannel();
      gameReplayPort = channel.port1;
      channel.port1.onmessage = ({data}) => {
        if (!current()) return;
        if (data?.type === 'connected') {
          $('gameReplaySummary').textContent = `${caption} · 正在绘制对局…`;
          channel.port1.postMessage({type:'replay',game_id:replay.game_id,replay:payload});
        } else if (data?.type === 'ready') {
          clearTimeout(gameReplayTimer);
          $('gameReplaySummary').textContent = `${caption} · 已加载，可在下方操作`;
        } else if (data?.type === 'error') fail(data.message || '播放器绘制失败');
      };
      channel.port1.start();
      frame.contentWindow.postMessage({type:'corsi-game-connect'}, '*', [channel.port2]);
    };
    gameReplayTimer = setTimeout(() => fail('播放器未能就绪，请点击“刷新对局”重试'), 15000);
    frame.src = `games/${replay.game_id}.html`;
    frame.hidden = false;
    $('gameReplaySummary').textContent = `${caption} · 正在加载播放器…`;
  } catch (error) {
    if (request !== gameReplayRequest) return;
    $('gameReplayFrame').hidden = true;
    fail(error.message);
  }
}

async function selectRun(name) {
  if (!name) return;
  resetGameReplay();
  state.selected = name;
  selectedScoreSplit = null;
  selectedGroupAgent = null;
  state.logName = null;
  state.logOffset = 0;
  state.logTail = "";
  state.detail = null;
  $("artifactExportPath").hidden = true;
  resetPaper();
  $("tabBtnPaper").hidden = true;
  $("detailBody").hidden = true;
  $("detailEmpty").hidden = true;
  $("detailEmpty").textContent = "";
  document.querySelector('.tab[data-tab="timeline"]').click();
  await loadDetail(true, true);
}

async function loadDetail(resetLog, force) {
  const name = state.selected;
  if (!name || !state.root) return;
  if (state.detailRequest && !force) return; // the poller must not pile up requests
  const request = Symbol(name);
  state.detailRequest = request;
  try {
    const refresh = state.detailRefresh ? "&refresh=1" : "";
    state.detailRefresh = false;
    const detail = await api(
      `/api/run?root=${encodeURIComponent(state.root)}&name=${encodeURIComponent(name)}${refresh}`,
    );
    if (state.detailRequest !== request) return;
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
      toast(error.message, "bad");
    }
  } finally {
    if (state.detailRequest === request) state.detailRequest = null;
  }
}

function renderDetail() {
  renderGameReplay();
  const detail = state.detail;
  if (!detail) return;
  $("detailEmpty").hidden = true;
  $("detailBody").hidden = false;
  $("detailName").textContent = detail.name;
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
  $("stopBtn").hidden = !(
    detail.status === "running" || detail.stop_requested
  );
  $("stopBtn").disabled = Boolean(detail.stop_requested);
  $("stopBtn").textContent = Boolean(detail.stop_requested) ? "停止中…" : "停止";
  $("resumeBtn").hidden = !detail.resume_available;
  $("checkpointBtn").hidden = !detail.checkpoint_available;
  const deleteBtn = $("deleteBtn");
  if (deleteBtn) {
    const live = detail.status === "running" || detail.stop_requested;
    deleteBtn.disabled = live;
    deleteBtn.title = live ? "实验仍在运行，请先停止再删除" : "删除实验及其容器/卷";
  }

  const phase = detail.phase || {};
  const activeQuantities = [];
  if (detail.execution?.status === "running") {
    const finished = new Set((detail.attempts || []).filter(row => row.finished_at).map(row => row.attempt_id));
    const active = (detail.evaluation_progress || []).filter(row => !row.reported && !finished.has(row.attempt_id));
    const labels = {train:"训练", val:"验证", test:"最终评测", probe:"训练探针",
      initial_validation:"初始验证", parent_validation:"父本验证", candidate_validation:"候选验证"};
    for (const row of active) {
      const quantity = evaluationQuantity(row);
      if (quantity) activeQuantities.push(`${labels[row.role || row.split] || "评测"} ${quantity}`);
    }
  }
  const artifact = detail.job?.kind === "artifact";
  const modelJob = detail.job?.kind === "model";
  const selected = detail.selected_version || detail.result?.selected_version;
  $("artifactResume").hidden = !(
    (artifact && (detail.job.runner === "cannbench-product"
      ? detail.cannbench_resume : ["failed", "stopped"].includes(detail.job.status)))
    || (modelJob && detail.model_resume)
  );
  $("artifactExport").hidden = !artifact || !selected;
  const reasons = {
    attempt_limit: "达到尝试次数上限", budget_exhausted: "达到用量预算",
    evaluation_only: "评测完成", evaluation_incomplete: "评测未完成",
    epoch_limit: "达到轮次上限", metric_budget: "达到评测预算",
    stream_finished: "训练任务流已结束", max_steps: "达到算法步数上限",
    target_score: "达到目标分数", cancelled: "已取消", deadline: "运行期限已到",
    candidate_failures: "所有候选调用均失败",
  };
  const reason = jobStatus === "completed" && detail.result?.reason;
  const description = reason ? reasons[reason] || reason
    : jobStatus === "failed" ? detail.status_detail || "执行异常退出"
    : jobStatus === "stopped" ? "已确认执行退出"
    : jobStatus === "running" ? phase.label?.replace(/^运行中(?: · )?/, "") : "";
  const warnings = [
    detail.sync?.sync_error && `刷新失败，保留已有数据：${detail.sync.sync_error}`,
    detail.archive_error && `正式记录不完整：${detail.archive_error}`,
    detail.observation_status?.warnings?.length && "部分过程事件不可用",
    detail.usage?.errors?.length && "部分正式用量引用不可读",
    jobStatus !== "failed" && detail.status_detail,
  ].filter(Boolean);
  const attempts = phase.attempts_started ?? 0;
  const tries = phase.max_attempts == null ? attempts : `${attempts}/${phase.max_attempts}`;
  $("phaseLine").textContent = [
    `${detail.round_progress || phase.round_progress ? "轮次" : "尝试次数"} ${tries}`, ...activeQuantities, description && `${reason ? "结束原因 " : ""}${description}`,
  ].filter(Boolean).join(" · ");
  $("summaryWarnings").textContent = warnings.join(" · ");
  $("summaryWarnings").hidden = !warnings.length;
  const concurrency = phase.concurrency;
  const fields = [
    ["选中版本", selected ? `<code>${escapeHtml(selected.slice(0, 12))}</code> <button id="copySelectedVersion" class="btn ghost small" type="button">复制完整哈希</button>` : "—"],
    ["运行 ID", escapeHtml(detail.run_id || "—")],
    ["容器镜像", escapeHtml(detail.container?.image || detail.job?.image || detail.config?.image || "—")],
    ["并发上限", concurrency ? `算子 ${escapeHtml(concurrency.max_operator_calls ?? "—")}，Worker ${escapeHtml(concurrency.max_active_workers ?? "—")}` : "—"],
    ["实验更新时间", detail.updated_at ? escapeHtml(fmtTimeFull(detail.updated_at)) : "—"],
    ["最近检查", detail.checked_at ? escapeHtml(fmtTimeFull(detail.checked_at)) : "—"],
    ["归档同步", detail.sync?.refreshed_at ? escapeHtml(fmtTimeFull(detail.sync.refreshed_at)) : "—"],
  ];
  $("runSummaryFields").innerHTML = fields.map(([label, value]) => `<dt>${label}</dt><dd>${value}</dd>`).join("");
  if (selected) $("copySelectedVersion").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    try {
      await navigator.clipboard.writeText(selected);
      button.textContent = "已复制";
    } catch {
      window.prompt("复制完整哈希", selected);
    }
  });

  const metrics = detail.metrics || {};
  const evaluations = detail.evaluations || [];
  const definitions = (item) => item?.conditions?.metrics || detail.config?.metric_definitions || {};
  const scoreSnapshot = detail.selected_version;
  const scoreEvaluations = evaluations.filter(item => !item.is_showcase &&
    (!scoreSnapshot || item.snapshot_id === scoreSnapshot));
  const completeScore = item => item.complete === true && (item.coverage == null || item.coverage === 1);
  const latestTrain = [...scoreEvaluations].reverse().find(item => item.split === "train" && !item.is_probe && completeScore(item));
  updateCard("metricTrain", latestTrain?.metrics, definitions(latestTrain));
  const selectedVal = [...scoreEvaluations].reverse().find(item => item.split === "val" && completeScore(item));
  updateCard("metricVal", scoreSnapshot ? selectedVal?.metrics : metrics.val, definitions(selectedVal));
  const testRows = scoreEvaluations.filter(item => item.split === "test");
  const latestTest = testRows.findLast(completeScore);
  const testMetrics = testRows.length ? latestTest?.metrics : scoreSnapshot ? null : metrics.test;
  $("testCard").hidden = false;
  updateCard("metricTest", testMetrics, definitions(latestTest));
  if (!testMetrics || !Object.values(testMetrics).some(Number.isFinite)) {
    $("metricTest").innerHTML = '<div class="metric-row"><dt>尚未完成最终测试</dt><dd>—</dd></div>';
    delete $("metricTest").dataset.metrics;
  }
  const tokenNode = $("metricTokens");
  const native = detail.usage?.native;
  const usageSummary = tokenSummary(detail.usage || {});
  const tokens = Number.isFinite(usageSummary.tokens)
    ? `${fmtTokens(usageSummary.tokens)}${usageSummary.complete ? '' : '（部分）'}` : '—';
  if (tokenNode.textContent !== tokens) {
    tokenNode.textContent = tokens;
    tokenNode.closest(".card").classList.remove("bump");
    void tokenNode.closest(".card").offsetWidth;
    tokenNode.closest(".card").classList.add("bump");
  }
  tokenNode.title = `已知调用 ${detail.usage?.calls ?? 0} 次 · 调用数未知记录 ${detail.usage?.unknown_call_counts ?? 0} · 用量不完整 ${detail.usage?.incomplete_usage ?? 0} · 未计量 ${detail.usage?.unmetered ?? 0}`;
  if (native) tokenNode.title = `框架已记录 ${detail.usage.known_tokens || 0} Token；Agent 原生记录 · 输入 ${native.input_tokens} · 输出 ${native.output_tokens} · ${native.calls} 次调用 · ${native.sessions} 个会话；未计量用量仍未知，不等同于费用账单`;

  renderPipeline(detail);
  renderCalls(detail);
  renderDetailScore(evaluations);
  renderTimeline(detail.events || []);
  renderEvaluations(detail.evaluations || []);
  renderAttempts(detail.attempts || []);
  renderLogOptions(detail.logs || []);
  $("tabBtnPaper").hidden = !isArtifactRun(detail);
}

const METRIC_PERCENT = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 1 });
const METRIC_NUMBER = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
const METRIC_INTEGER = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 });

function tokenSummary(usage) {
  if (usage.summary) return usage.summary;
  if (Number.isFinite(usage.reported_tokens)) return {tokens:usage.reported_tokens, complete:!!usage.reported_complete};
  if (Number.isFinite(usage.display_tokens)) return {tokens:usage.display_tokens, complete:!!usage.complete};
  return {tokens:usage.known_tokens || usage.complete ? usage.known_tokens : null, complete:!!usage.complete};
}

function formatMetric(value, definition = {}) {
  if (!Number.isFinite(value)) return "—";
  if (definition.format === "percent") return METRIC_PERCENT.format(value);
  const formatter = definition.format === "integer" ? METRIC_INTEGER : METRIC_NUMBER;
  return formatter.format(value) + (definition.unit ? ` ${definition.unit}` : "");
}

function updateCard(id, metrics, definitions = {}) {
  const node = $(id);
  const values = metrics && typeof metrics === "object" ? metrics : {};
  const keys = Object.keys(values).filter((key) => Number.isFinite(values[key]));
  const team = keys.filter((key) => key.startsWith("team."));
  const rows = (team.length ? team : keys).map((key) => {
    const value = values[key];
    const definition = definitions[key] || {
      label: {"team.score": "得分", "team.completion": "完成率", "team.faults": "故障数"}[key],
      format: key === "team.completion" ? "percent" : "number",
    };
    return `<div class="metric-row"><dt>${escapeHtml(definition?.label || key)}</dt><dd>${escapeHtml(formatMetric(value, definition))}</dd></div>`;
  });
  const html = rows.length ? rows.join("") : '<div class="metric-row"><dt>暂无完整评测</dt><dd>—</dd></div>';
  if (node.dataset.metrics === html) return;
  node.dataset.metrics = html;
  node.innerHTML = html;
}


function pipelineStages(detail) {
  const calls = detail.calls || [];
  const operators = detail.config?.operators || {};
  const fixed = detail.config?.fixed_operator_stages || [];
  const progress = detail.round_progress || detail.phase?.round_progress;
  const rounds = progress?.rounds || [];
  const current = rounds.at(-1);
  const observed = new Set(calls.map(call => call.stage));
  const stages = STAGES.filter(([stage]) => Object.hasOwn(operators, stage) || observed.has(stage));
  return stages.map(([stage, label]) => {
    const grouped = calls.filter(call => call.stage === stage);
    const counts = current?.stages?.[stage] || {
      total: grouped.length,
      running: grouped.filter(call => call.status === "running" && !call.finished_at).length,
      completed: grouped.filter(call => call.finished_at).length,
      failed: grouped.filter(call => call.finished_at && ["failed", "error", "timeout", "cancelled"].includes(call.status)).length,
    };
    const status = counts.total ? `${counts.running} 运行 · ${counts.completed}/${counts.total} 已结束${counts.failed ? ` · ${counts.failed} 失败` : ""}`
      : fixed.includes(stage) ? "由编排处理" : "暂无本轮调用";
    return {
      label: label + (fixed.includes(stage) ? "（固定）" : ""),
      operator: typeof operators[stage] === "string" ? operators[stage] : "",
      tone: counts.running ? "active" : counts.failed ? "failed" : counts.completed ? "done" : "",
      status,
    };
  });
}

function renderPipeline(detail) {
  const stageCards = pipelineStages(detail).map(({label, operator, tone, status}) => {
    const binding = operator
      ? `<code class="stage-operator" title="${escapeHtml(operator)}">${escapeHtml(operator.split(".").at(-1))}</code>` : "";
    return `<div class="stage ${tone}"><span class="stage-label">${label}</span>${binding}<span class="stage-state">${status}</span></div>`;
  }).join("");
  $("pipeline").innerHTML = stageCards;
}

const callRecordPages = new Map();
const callRecordRequests = new Map();
const callRecordSelections = new Map();
function callRecordKey(callId, part, offset = 0) {
  return JSON.stringify([state.root, state.selected, callId, part, offset]);
}
async function loadCallRecord(node, callId, part = "input", offset = 0) {
  const target = node.querySelector(".call-record-content");
  const key = callRecordKey(callId, part, offset);
  const root = state.root, name = state.selected;
  callRecordSelections.set(callRecordKey(callId, "selection"), {part, offset});
  if (callRecordSelections.size > 64) callRecordSelections.delete(callRecordSelections.keys().next().value);
  target.textContent = "读取调用记录…";
  try {
    let value = callRecordPages.get(key);
    if (!value) {
      let pending = callRecordRequests.get(key);
      if (!pending) {
        const query = new URLSearchParams({root, name, call_id:callId, part, offset:String(offset)});
        pending = api(`/api/call-record?${query}`);
        callRecordRequests.set(key, pending);
      }
      try { value = await pending; } finally { callRecordRequests.delete(key); }
      if (value.size !== undefined) {
        callRecordPages.set(key, value);
        if (callRecordPages.size > 64) callRecordPages.delete(callRecordPages.keys().next().value);
      }
    }
    if (state.root !== root || state.selected !== name) return;
    node.dataset.recordPart = part;
    target.textContent = value.text;
    const next = node.querySelector(".call-record-next");
    next.hidden = !value.has_more;
    next.onclick = () => loadCallRecord(node, callId, part, value.next_offset);
  } catch(error) { target.textContent = error.message; }
}

function renderCalls(detail) {
  const container = $("callList");
  const expanded = new Set([...container.querySelectorAll("details[open]")].map((node) => node.dataset.callId));
  container.innerHTML = (detail.calls || []).map((call) => {
    const workerRows = (call.workers || []).map((worker) => `<li><code>${escapeHtml(worker.execution_id)}</code> · ${escapeHtml(STATUS[worker.status]?.[0] || worker.status)}${worker.reason ? ` · ${escapeHtml(String(worker.reason))}` : ""}</li>`).join("");
    const eventRows = (call.events || []).map((event) => `<li>${escapeHtml(fmtTime(event.at))} · ${escapeHtml(event.kind || "")} · ${escapeHtml(event.execution_id || "")}${event.message ? ` · ${escapeHtml(event.message)}` : ""}</li>`).join("");
    return `<details data-call-id="${escapeHtml(call.call_id)}" ${expanded.has(call.call_id) ? "open" : ""}><summary><code>${escapeHtml(call.call_id)}</code> · ${escapeHtml(call.stage || "阶段未知")} · ${statusChip(call.status)}</summary>
      <p>尝试 ${escapeHtml(call.attempt_id || "—")}${call.reason ? ` · ${escapeHtml(String(call.reason))}` : ""}</p>
      ${call.result !== undefined ? `<pre>${escapeHtml(JSON.stringify(call.result, null, 2).slice(0, 16000))}</pre>` : ""}
      <ul>${workerRows || "<li>暂无 Worker 记录</li>"}</ul><ul>${eventRows || "<li>暂无过程事件；正式结果以调用记录为准</li>"}</ul>
      ${(call.events || []).length >= 100 ? '<p class="hint">展示最近 100 条关联事件</p>' : ""}
      <div class="call-record-actions"><button type="button" class="btn ghost small" data-record-part="input">输入归档</button><button type="button" class="btn ghost small" data-record-part="result">结果归档</button><button type="button" class="btn ghost small" data-record-part="logs">Agent 日志</button></div>
      <pre class="call-record-content">展开后按需读取；大记录每次显示最多 64 KiB</pre><button type="button" class="btn ghost small call-record-next" hidden>下一段</button></details>`;
  }).join("") || '<p class="hint">暂无调用记录</p>';
  container.querySelectorAll("details[data-call-id]").forEach(node => {
    const id = node.dataset.callId;
    const restore = () => { const selected = callRecordSelections.get(callRecordKey(id, "selection")) || {part:"input",offset:0}; return loadCallRecord(node, id, selected.part, selected.offset); };
    node.addEventListener("toggle", () => { if(node.open) restore(); });
    node.querySelectorAll("[data-record-part]").forEach(button => button.addEventListener("click", () => loadCallRecord(node, id, button.dataset.recordPart)));
    if (node.open) restore();
  });
}

function renderTimeline(events) {
  const list = $("timeline");
  const sliced = events.slice(-200);
  if (!sliced.length) {
    list.innerHTML = `<li><span class="t">-</span><span class="k">暂无事件</span></li>`;
    return;
  }
  list.innerHTML = sliced
    .map((event) => {
      const extras = [event.stage, event.status, event.split, event.attempt_id, event.call_id, event.execution_id].filter(Boolean).join(" · ");
      const status = String(event.status || "");
      const klass = status === "failed" ? "bad" : status === "completed" ? "ok" : "";
      const kind = `<b>${escapeHtml(String(event.kind || ""))}</b>`;
      return `<li><span class="t">${escapeHtml(fmtTime(event.at))}</span>
        <span class="k">${kind} ${extras ? `<span class="${klass}">${escapeHtml(extras)}</span>` : ""}</span></li>`;
    })
    .join("");
}

function evaluationQuantity(row) {
  const valid = (count, total) => Number.isSafeInteger(count) && Number.isSafeInteger(total)
    && count >= 0 && count <= total;
  const parts = [];
  if (valid(row?.evaluated_questions, row?.question_count)) {
    parts.push(`已评 ${row.evaluated_questions}/${row.question_count} 题`);
  }
  if (row?.repetitions > 1 && valid(row.valid_samples, row.planned)) {
    parts.push(`有效采样 ${row.valid_samples}/${row.planned}`);
  }
  if (Number.isSafeInteger(row?.failed_samples) && row.failed_samples > 0) {
    parts.push(`失败 ${row.failed_samples}`);
  }
  return parts.join(" · ");
}

function renderEvaluations(evaluations) {
  const total = (evaluations || []).length;
  const limit = 200;
  const rows = (evaluations || []).slice(-limit).reverse();
  const evalTab = $("tabBtnEval");
  if (evalTab) evalTab.textContent = total > limit ? `评测 ${total} · 最近 ${limit}` : `评测 ${total}`;
  $("evalRows").innerHTML = rows.length
    ? rows
        .map((item) => {
          const quantity = evaluationQuantity(item.progress);
          return `<tr>
            <td title="${escapeHtml(item.evaluation_id || "")}">${escapeHtml((item.evaluation_id || "").slice(0, 16))}</td>
            <td>${escapeHtml(item.is_probe ? "TrainProbe（Train 子集）" : item.split || "-")}</td>
            <td>${escapeHtml(fmtMetrics(item.metrics, item.conditions?.metrics))}</td>
            <td>${item.complete === true ? "✓" : '<span class="chip warn small">不完整或未知</span>' }${quantity ? ` · ${quantity}` : ""}</td>
            <td>${escapeHtml(fmtTime(item.at))}</td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="5" class="muted">暂无评测</td></tr>`;
}

function renderAttempts(attempts) {
  const total = (attempts || []).length;
  const limit = 200;
  const list = (attempts || []).slice(-limit).reverse();
  const attemptTab = $("tabBtnAttempt");
  if (attemptTab) attemptTab.textContent = total > limit ? `尝试 ${total} · 最近 ${limit}` : `尝试 ${total}`;
  $("attemptRows").innerHTML = list.length
    ? list
        .map((attempt) => {
          const stages = Object.entries(attempt.stages || {})
            .map(([stage, status]) => `${stage}:${status}`)
            .join(" · ");
          const status = attempt.status === "failed" ? "failed" : attempt.status || "running";
          const candidate = attempt.candidate_snapshot_id
            ? `<div class="a-stages">候选快照 ${escapeHtml(attempt.candidate_snapshot_id)}</div>`
            : "";
          return `<div class="attempt">
            <div><div class="a-id">${escapeHtml(attempt.attempt_id || "-")} ${statusChip(status)}</div>
            <div class="a-stages">${escapeHtml(stages || "无阶段记录")}</div>
            ${attempt.reason ? `<div class="a-stages">${escapeHtml(attempt.reason)}</div>` : ""}${candidate}</div>
            <div class="a-time" title="${escapeHtml(fmtTimeFull(attempt.started_at))}"><span>${escapeHtml(fmtTime(attempt.started_at, { short: true }))}</span><br /><span>${escapeHtml(attempt.finished_at ? fmtTime(attempt.finished_at, { short: true }) : "…")}</span></div>
          </div>`;
        })
        .join("")
    : `<div class="empty">暂无尝试记录</div>`;
}

function renderLogOptions(logs) {
  const names = (logs || []).map((item) => item.name);
  $("logSelect").innerHTML = names.length
    ? names
        .map((name) => {
          const size = (logs.find((item) => item.name === name) || {}).size || 0;
          return `<option value="${escapeHtml(name)}">${escapeHtml(name)} · ${(size / 1024).toFixed(1)}KB</option>`;
        })
        .join("")
    : `<option value="">无日志</option>`;
  if (state.logName && names.includes(state.logName)) $("logSelect").value = state.logName;
}

async function loadLog() {
  const name = state.selected;
  const file = state.logName;
  const offset = state.logOffset;
  if (!name || !file) return;
  try {
    const payload = await api(
      `/api/log?root=${encodeURIComponent(state.root)}&name=${encodeURIComponent(
        name,
      )}&file=${encodeURIComponent(file)}&offset=${offset}`,
    );
    if (state.selected !== name || state.logName !== file || state.logOffset !== offset) return;
    if (payload.content) state.logTail += payload.content;
    state.logOffset = payload.next_offset || state.logOffset;
    renderLog();
  } catch (error) {
    if (state.selected !== name) return;
    $("logView").textContent = `读取日志失败：${error.message}`;
  }
}

function renderLog() {
  const view = $("logView");
  const level = $("logLevel").value;
  const needle = ($("logSearch").value || "").trim();
  const lines = state.logTail.replace(/\u001b\[[0-9;]*m/g, "").split("\n");
  view.innerHTML = lines
    .map((line) => {
      if (level && !new RegExp(`"level": ?"${level}"|\\b${level}\\b`).test(line)) return "";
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
  if ($("followLog").checked) view.scrollTop = view.scrollHeight;
}

function deleteLines(plan) {
  const lines = [];
  if (plan.container) lines.push(`容器 ${plan.container}`);
  if (plan.volume) lines.push(`docker 卷 ${plan.volume}`);
  if (plan.volume_kept) lines.push(`docker 卷 ${plan.volume_kept}（保留）`);
  if (plan.mirror) lines.push(`镜像副本 ${plan.mirror}`);
  if (plan.host) lines.push(`本地记录 ${plan.host}`);
  if (plan.job) lines.push("实验室作业记录");
  return lines;
}

async function openDeleteModal() {
  const name = state.selected;
  if (!name) return;
  try {
    const payload = await post("/api/delete", withRoot({ name, dry_run: 1 }));
    const plan = payload.plan || {};
    const lines = deleteLines(plan);
    state.deleteTarget = name;
    state.deletePlan = plan;
    $("confirmText").textContent = `将永久删除 ${name}：${lines.join("、") || "（没有可删除内容）"}。此操作不可撤销。`;
    const volumeBox = $("confirmVolume");
    volumeBox.checked = Boolean(plan.volume);
    volumeBox.disabled = !plan.volume;
    $("confirmModal").hidden = false;
  } catch (error) {
    toast(error.message, "bad");
  }
}

function closeDeleteModal() {
  $("confirmModal").hidden = true;
  state.deleteTarget = null;
}

async function confirmDelete() {
  const name = state.deleteTarget;
  if (!name) return closeDeleteModal();
  const volume = $("confirmVolume").checked ? 1 : 0;
  $("confirmModal").hidden = true;
  try {
    const payload = await post("/api/delete", withRoot({ name, confirm: 1, volume }));
    const removed = (payload.removed || []).join("、") || "无";
    const warnings = payload.warnings || [];
    toast(`已删除 ${name}：${removed}${warnings.length ? `；${warnings.join("；")}` : ""}`, warnings.length ? "warn" : "ok");
    state.deleteTarget = null;
    if (state.selected === name) location.hash = "#/runs";
  } catch (error) {
    toast(error.message, "bad");
  }
}

let checkpointSource = null;
let checkpointPlan = null;
let checkpointGeneration = 0;

function resetCheckpointPreview() {
  checkpointGeneration++;
  checkpointPlan = null;
  $("checkpointPreview").textContent = "";
  $("checkpointCreate").disabled = true;
}

function renderCheckpointPoints(points, history) {
  points.replaceChildren();
  const groups = new Map();
  function add(round, label, selection, available = true) {
    if (!groups.has(round)) {
      const group = document.createElement("optgroup");
      group.label = round === null ? "其他历史点" : round === 0 ? "初始版本" : `第 ${round} 轮`;
      groups.set(round, group);
    }
    const point = new Option(label, JSON.stringify(selection));
    point.disabled = !available;
    groups.get(round).appendChild(point);
  }
  for (const row of history.candidates) {
    const scores = Object.entries(row.scores || {}).flatMap(([split, metrics]) =>
      Object.entries(metrics).map(([name, score]) => `${split} ${name}=${score}`)
    ).join(" · ");
    const title = row.node_id === "root" ? "根候选" :
      row.slot == null ? row.node_id : `候选 ${row.slot + 1}`;
    add(row.node_id === "root" ? 0 : row.round, [title, row.status, scores, "从首轮演进"]
      .filter(Boolean).join(" · "), {
      source_run_id: row.source_run_id, node_id: row.node_id, snapshot_id: row.snapshot_id,
    }, Boolean(row.snapshot_id));
  }
  for (const row of history.checkpoints) {
    add(row.completed_round, "轮末 · 从下一轮继续", {
      source_run_id: row.source_run_id, checkpoint_id: row.checkpoint_id,
    });
  }
  const ordered = [...groups.keys()].sort((a, b) => (a ?? Infinity) - (b ?? Infinity));
  for (const round of ordered) points.appendChild(groups.get(round));
}

async function openCheckpointDialog() {
  const name = state.selected;
  try {
    const history = await post("/api/checkpoints", withRoot({ name, action: "list" }));
    checkpointSource = name;
    const points = $("checkpointPoint");
    renderCheckpointPoints(points, history);
    $("checkpointName").value = "";
    $("checkpointOverrides").value = "";
    resetCheckpointPreview();
    $("checkpointDialog").showModal();
  } catch (error) {
    toast(error.message, "bad");
  }
}

async function previewCheckpoint() {
  resetCheckpointPreview();
  const branchName = $("checkpointName").value.trim();
  const generation = checkpointGeneration;
  try {
    const request = {
      name: checkpointSource,
      branch_name: branchName,
      selection: JSON.parse($("checkpointPoint").value),
      overrides: JSON.parse($("checkpointOverrides").value || "{}"),
    };
    const preview = await post("/api/checkpoints", withRoot({...request, action: "preview"}));
    if (generation !== checkpointGeneration) return;
    $("checkpointPreview").textContent = JSON.stringify({
      起始轮次: preview.start_round,
      覆盖配置: preview.overrides,
      继承: preview.inherit,
      重建: preview.rebuild,
      补评: preview.reevaluate,
      预估复制字节: preview.estimated_copy_bytes,
    }, null, 2);
    checkpointPlan = request;
    $("checkpointCreate").disabled = !branchName;
  } catch (error) {
    if (generation === checkpointGeneration) $("checkpointPreview").textContent = error.message;
  }
}

async function createCheckpointBranch() {
  const request = checkpointPlan;
  if (!request) return;
  $("checkpointCreate").disabled = true;
  try {
    await post("/api/checkpoints", withRoot({...request, action: "create"}));
    $("checkpointDialog").close();
    toast(`已创建分支 ${request.branch_name}`, "ok");
    await loadRuns();
    location.hash = runRoute(request.branch_name);
  } catch (error) {
    $("checkpointPreview").textContent = error.message;
    $("checkpointCreate").disabled = false;
  }
}

async function resumeSelected() {
  if (!state.selected) return;
  try {
    await post("/api/resume", withRoot({ name: state.selected, dry_run: false, confirm: true }));
    toast("恢复已提交，由框架检查并继续实验", "ok");
    await loadDetail();
    await loadRuns();
  } catch (error) {
    toast(error.message, "bad");
  }
}

async function stopSelected() {
  if (!state.selected) return;
  try {
    if (state.detail) {
      state.detail.stop_requested = true;
      renderDetail();
    }
    await post("/api/stop", withRoot({ name: state.selected }));
    toast(`已请求停止 ${state.selected}`, "ok");
  } catch (error) {
    if (state.detail) state.detail.stop_requested = false;
    toast(error.message, "bad");
  } finally {
    await loadDetail(false);
  }
}

/* --------------------------------------------------------------- analytics */

function loadOverview() {
  if (!state.root) return;
  if (!state.overviewLoading) {
    const request = fetchOverview().finally(() => {
      if (state.overviewLoading === request) state.overviewLoading = null;
    });
    state.overviewLoading = request;
  }
  return state.overviewLoading;
}

async function fetchOverview() {
  const root = state.root;
  const workspace = state.workspaceRequest;
  try {
    const payload = await api(`/api/overview?root=${encodeURIComponent(root)}&limit=5`);
    if (state.root !== root || state.workspaceRequest !== workspace) return;
    state.overview = payload;
    state.lastBoard = {};
    (payload.board || []).forEach((row) => {
      state.lastBoard[row.name] = row;
    });
    renderTicker();
    renderRecentRuns(payload.board || []);
    renderStatusMix(payload.counts || {});
    if (state.page === "runs") renderRuns();
  } catch (error) {
    if (state.root !== root || state.workspaceRequest !== workspace) return;
    if (state.overview) renderRecentRuns(state.overview.board || []);
    else $("recentRuns").textContent = "状态待确认";
    const warning = document.createElement("p");
    warning.className = "recent-run-error";
    warning.textContent = `查询失败：${error.message}`;
    $("recentRuns").append(warning);
  }
}

function renderTicker() {
  const overview = state.overview;
  if (!overview) {
    for (const id of ["tickRunning", "tickCompleted", "tickFailed", "tickTotal", "tickEvals"]) {
      const node = $(id);
      node.dataset.value = "0";
      node.textContent = "—";
    }
    return;
  }
  const counts = overview.counts || {};
  animateNumber($("tickRunning"), counts.running || 0);
  animateNumber($("tickCompleted"), counts.completed || 0);
  animateNumber($("tickFailed"), (counts.failed || 0) + (counts.stopped || 0));
  animateNumber($("tickTotal"), overview.total || 0);
  const evals = (overview.board || []).slice(0, 5).reduce(
    (sum, row) => sum + (row.evaluations ?? (row.series || []).length),
    0,
  );
  animateNumber($("tickEvals"), evals);
}

function renderRecentRuns(board) {
  const node = $("recentRuns");
  const recent = board.slice(0, 5);
  if (!recent.length) {
    node.innerHTML = '<p class="empty">暂无实验记录</p>';
    return;
  }
  const versionNotice = recent.some((row) => !Object.hasOwn(row.config || {}, "operators"))
    ? '<p class="recent-run-meta">请重新启动 Lab 服务 以加载阶段算子。</p>'
    : "";
  const steps = { prepare: "准备输入", init: "初始化", run: "运行" };
  const splits = { val: "验证集", train: "训练集", test: "测试集" };
  node.innerHTML = versionNotice + recent.map((row) => {
    const config = row.config || {};
    const counts = config.counts || {};
    const parameters = [
      `场景 ${config.scenario_label || config.scenario || "未记录"}`,
      config.method && `方法 ${config.method.toUpperCase()}`,
      ["train", "val", "test"].some((key) => counts[key] != null)
        && `样本 Train/Validation/Test ${["train", "val", "test"].map((key) => counts[key] ?? "—").join("/")}`,
      config.max_attempts != null && `最大尝试 ${config.max_attempts}`,
      config.token_limit != null && `Token 预算 ${fmtTokens(config.token_limit)}`,
    ].filter((value) => value);
    const stageLabels = { select: "选择", rollout: "采样", diagnose: "诊断", optimize: "变异", filter: "护栏", gate: "准入" };
    const operators = Object.entries(stageLabels)
      .filter(([stage]) => config.operators?.[stage])
      .map(([stage, label]) => `${label} ${config.operators[stage]}`);
    const trend = row.trend || {};
    const values = (trend.values || []).filter(Number.isFinite);
    const caption = values.length
      ? `${row.selected_version ? "保留版本 · " : ""}${splits[trend.split] || trend.split} · ${trend.definition?.label || trend.metric}`
      : "暂无趋势数据";
    const plot = values.length > 1
      ? sparkline(values, 180, 42, COLORS.accent)
      : '<circle cx="90" cy="21" r="3.5" fill="currentColor" />';
    const chart = values.length
      ? `<svg viewBox="-3 -3 186 48" role="img" aria-label="${escapeHtml(caption)}">${plot}</svg>`
      : "";

    const metadata = [
      row.score_pending ? "当前保留版本待测评" : row.selected_version && Number.isFinite(row.score)
        ? `当前保留版本评分 ${new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 4}).format(row.score)}` : null,
      row.current_step ? steps[row.current_step] : null,
      row.image || config.image || (row.kind === "container" ? "Docker 容器" : null),
      row.updated_at ? `更新 ${fmtTimeFull(row.updated_at)}` : null,
    ].filter(Boolean);
    const progress = row.has_archive || row.attempts || row.evaluations
      ? `${row.rounds_started != null ? `${row.rounds_started} 轮` : `${row.attempts || 0} 次尝试`} · ${row.evaluations ?? (row.series || []).length} 条评测`
      : "暂无归档";
    const test = row.test && Object.keys(row.test).length
      ? `<div class="recent-run-meta">测试评估 ${escapeHtml(fmtMetrics(row.test, config.metric_definitions))}</div>`
      : "";
    return `<a class="recent-run" href="${escapeHtml(runRoute(row.name))}">
      <div class="recent-run-head"><strong>${escapeHtml(row.name)}</strong>${statusChip(row.status)}</div>
      <div class="recent-run-body">
        <div>
          <div class="recent-run-meta">${escapeHtml([progress, ...metadata].join(" · "))}</div>
          ${parameters.length ? `<div class="recent-run-config">${parameters.map((text) => `<span>${escapeHtml(text)}</span>`).join("")}</div>` : ""}
          ${operators.length ? `<div class="recent-run-config" aria-label="阶段算子">${operators.map((text) => `<span>${escapeHtml(text)}</span>`).join("")}</div>` : ""}
          ${test}
        </div>
        <div class="recent-run-trend">${chart}<span>${escapeHtml(caption)}</span></div>
      </div>
      ${row.error ? `<div class="recent-run-error">${escapeHtml(row.error)}</div>` : ""}
    </a>`;
  }).join("");
}

function renderStatusMix(counts) {
  const labels = {
    running: ["运行中", STATUS_COLORS.running],
    completed: ["已结束", STATUS_COLORS.completed],
    failed: ["失败", STATUS_COLORS.failed],
    stopped: ["已停止", STATUS_COLORS.stopped],
    preparing: ["准备中", STATUS_COLORS.preparing],
    no_log: ["无日志", STATUS_COLORS.no_log],
    unknown: ["待确认", STATUS_COLORS.unknown],
  };
  const items = Object.entries(counts)
    .filter(([key]) => key in labels)
    .map(([key, value]) => ({ label: labels[key][0], value, color: labels[key][1] }));
  donut($("chartStatus"), items, "RUNS");
  const total = items.reduce((sum, item) => sum + item.value, 0) || 1;
  $("chartStatusLegend").innerHTML = items
    .map(
      (item) =>
        `<span><i style="background:${item.color}"></i>${item.label} ${item.value} (${Math.round(
          (item.value / total) * 100,
        )}%)</span>`,
    )
    .join("");
}

function renderCompareSelection() {
  const count = state.comparePicked.size;
  $("compareToggle").setAttribute("aria-pressed", String(state.compareMode));
  $("compareToggle").textContent = state.compareMode ? "退出多选" : "对比实验";
  $("compareSelection").hidden = !state.compareMode;
  $("compareCount").textContent = `已选 ${count} 条 · 可选 2–10 条`;
  $("compareClear").disabled = !count;
  $("compareStart").disabled = count < 2;
}

function toggleCompareRun(row) {
  const name = row.dataset.name;
  if (state.comparePicked.has(name)) state.comparePicked.delete(name);
  else if (state.comparePicked.size >= 10) return toast("最多可选 10 个实验", "warn");
  else state.comparePicked.add(name);
  const picked = state.comparePicked.has(name);
  row.classList.toggle("active", picked);
  row.setAttribute("aria-pressed", String(picked));
  row.querySelector(".compare-check").textContent = picked ? "✓" : "";
  renderCompareSelection();
}

function openComparison() {
  if (state.comparePicked.size < 2 || state.comparePicked.size > 10) return;
  const params = new URLSearchParams();
  state.comparePicked.forEach((name) => params.append("run", name));
  location.hash = `#/compare?${params}`;
}

const COMPARE_COLORS = Array.from({length: 10}, (_, index) => `var(--chart-${index + 1})`);

function comparisonGroup(row) {
  return JSON.stringify(row.scenario && row.scoring ? [row.scenario, row.scoring] : [row.name]);
}

function comparisonMetrics(records) {
  return [...new Set(records.flatMap((metrics) => Object.entries(metrics || {})
    .filter(([, value]) => Number.isFinite(value))
    .map(([key]) => key)))];
}

function comparisonOptions(id, options, reset = false) {
  const control = $(id);
  const previous = control.value;
  control.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
  if (!reset && options.some(([value]) => value === previous)) control.value = previous;
  control.disabled = options.length < 2;
}

async function loadComparison(names, request) {
  const message = $("compareMessage");
  const content = $("compareContent");
  content.hidden = true;
  message.hidden = true;
  if (names.length < 2 || names.length > 10 || names.some((name) => !/^[a-z0-9][a-z0-9._-]*(?:\/[a-z0-9][a-z0-9._-]*)?$/.test(name))) {
    message.textContent = "请在实验记录中选择 2–10 条有效记录。";
    message.hidden = false;
    return;
  }
  state.compareMode = true;
  state.comparePicked = new Set(names);
  try {
    const payload = await api(`/api/compare?root=${encodeURIComponent(state.root)}&names=${encodeURIComponent(names.join(","))}`);
    if (state.routeRequest !== request) return;
    const rows = payload.runs || [];
    if (rows.some((row) => !Array.isArray(row.val_series))) throw new Error("请重新启动 Lab 服务，以载入新版对比服务。");
    const failures = (payload.errors || []).map(({name, error}) => `${name}：${error}`);
    if (rows.length < names.length - failures.length) throw new Error("请重新启动 Lab 服务，以加载完整的对比结果。");
    message.textContent = failures.join("；") || (rows.length < 2 ? "可读取的实验少于两条。" : "");
    message.hidden = !message.textContent;
    if (rows.length < 2) return;
    state.compare = rows.map((row, index) => ({...row, color: COMPARE_COLORS[index], group: comparisonGroup(row)}));
    const groups = new Map(state.compare.map((row) => [row.group, row.scoring ? `${row.scenario} · ${row.scoring}` : row.name]));
    comparisonOptions("compareScope", [...groups], true);
    $("compareScopeField").hidden = groups.size < 2;
    renderComparisonTable(state.compare);
    renderComparisonCharts(true);
    content.hidden = false;
  } catch (error) {
    if (state.routeRequest !== request) return;
    message.textContent = error.message;
    message.hidden = false;
  }
}

function renderComparisonTable(rows) {
  const metrics = comparisonMetrics(rows.map((row) => row.test));
  const header = metrics.map((metric) => {
    const label = rows.find((row) => row.metric_definitions?.[metric])?.metric_definitions[metric].label;
    return `<th scope="col">${escapeHtml(label || metric)}</th>`;
  }).join("");
  const body = rows.map((row) => {
    const peers = rows.filter((other) => other.group === row.group);
    const scores = metrics.map((metric) => {
      const score = row.test?.[metric];
      const values = peers.map((peer) => peer.test?.[metric]).filter(Number.isFinite);
      const definition = row.metric_definitions?.[metric];
      const preferred = definition?.direction === "minimize" ? Math.min : Math.max;
      const best = values.length > 1 && score === preferred(...values);
      const formatted = escapeHtml(formatMetric(score, definition));
      return `<td>${best ? `<strong class="comparison-best">${formatted}</strong>` : formatted}</td>`;
    }).join("");
    const budget = Number.isFinite(row.token_limit) ? fmtTokens(row.token_limit) : row.scoring ? "不限" : "—";
    const tokens = Number.isFinite(row.tokens) ? fmtTokens(row.tokens) : "—";
    const settings = [row.scenario_label || row.scenario, row.scoring, row.method?.toUpperCase()].filter(Boolean).join(" · ");
    return `<tr><th scope="row"><a href="${escapeHtml(runRoute(row.name))}">${escapeHtml(row.name)}</a><span>${escapeHtml(settings)}</span></th>${scores}<td>${tokens}</td><td>${budget}</td></tr>`;
  }).join("");
  $("compareTable").innerHTML = `<table><thead><tr><th scope="col">实验</th>${header}<th scope="col">实际 Token</th><th scope="col">Token 预算</th></tr></thead><tbody>${body}</tbody></table>${metrics.length ? "" : '<p class="meta">所选实验暂无完整 Test 成绩。</p>'}`;
}

function renderComparisonCharts(reset = false) {
  const all = state.compare || [];
  const rows = all.filter((row) => row.group === $("compareScope").value);
  const options = (records) => comparisonMetrics(records).map((key) => [key, key]);
  comparisonOptions("compareTestMetric", options(rows.map((row) => row.test)), reset);
  comparisonOptions("compareValMetric", options(rows.flatMap((row) => row.val_series.map((item) => item.metrics))), reset);
  const testKey = $("compareTestMetric").value;
  const valKey = $("compareValMetric").value;
  const points = rows.filter((row) => Number.isFinite(row.tokens) && Number.isFinite(row.test?.[testKey]))
    .map((row) => ({ row, points: [{x: row.tokens, y: row.test[testKey], label: `${fmtTokens(row.tokens)} Token`}]}));
  const val = rows.map((row) => ({ row, points: row.val_series.map((item, index) =>
    ({x: index + 1, y: item.metrics[valKey], label: item.id || `第 ${index + 1} 次 Validation`}))}));
  const rounds = Math.max(1, ...all.map((row) => row.val_series.length));
  renderComparisonPlot("compareScatter", points, testKey, "实际 Token", 0, Math.max(1, ...points.map((item) => item.points[0].x)), false);
  renderComparisonPlot("compareVal", val, valKey, "Validation 轮次", 1, rounds, true);
}

function renderComparisonPlot(id, series, metric, xLabel, minimumX, maximumX, line) {
  const node = $(id);
  const values = series.flatMap(({points}) => points.map(({y}) => y).filter(Number.isFinite));
  if (!values.length) { node.innerHTML = '<p class="empty">暂无可绘制的数据</p>'; return; }
  let low = Math.min(...values), high = Math.max(...values);
  const margin = Math.max((high - low) * 0.08, Math.abs(high) * 0.01, 0.001);
  low -= margin; high += margin;
  const left = 82, right = 860, top = 20, bottom = 266;
  const x = (value) => minimumX === maximumX ? (left + right) / 2 : left + (value - minimumX) / (maximumX - minimumX) * (right - left);
  const y = (value) => bottom - (value - low) / (high - low) * (bottom - top);
  const ticksY = Array.from({length: 5}, (_, i) => low + i / 4 * (high - low));
  const ticksX = [...new Set(Array.from({length: 6}, (_, i) => Math.round(minimumX + i / 5 * (maximumX - minimumX))))];
  const tick = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 4});
  const axis = ticksY.map((v) => `<line x1="${left}" x2="${right}" y1="${y(v)}" y2="${y(v)}" class="chart-grid"/><text x="${left-10}" y="${y(v)}" text-anchor="end" dominant-baseline="central">${tick.format(v)}</text>`).join("")
    + ticksX.map((v) => `<text x="${x(v)}" y="${bottom+24}" text-anchor="middle">${tick.format(v)}</text>`).join("");
  const visible = series.filter(({points}) => points.some(({y: score}) => Number.isFinite(score)));
  const drawing = visible.map(({row, points}) => {
    const actual = points.filter(({y: score}) => Number.isFinite(score));
    const last = actual.at(-1);
    const path = points.map((p, i) => !Number.isFinite(p.y) ? "" : `${Number.isFinite(points[i-1]?.y) ? "L" : "M"}${x(p.x)},${y(p.y)}`).join(" ");
    const trend = line ? `<path d="${path}" stroke="${row.color}" class="comparison-line" />${last.x < maximumX ? `<path d="M${x(last.x)},${y(last.y)} H${x(maximumX)}" stroke="${row.color}" class="comparison-line comparison-padding" />` : ""}` : "";
    const dots = actual.map((p) => `<circle cx="${x(p.x)}" cy="${y(p.y)}" r="${line ? 4 : 7}" fill="${row.color}" tabindex="0" aria-label="${escapeHtml(`${row.name} · ${p.label} · ${p.y}`)}"><title>${escapeHtml(`${row.name} · ${p.label} · ${p.y}`)}</title></circle>`).join("");
    return trend + dots;
  }).join("");
  const legend = visible.map(({row}) => `<span><i style="background:${row.color}"></i>${escapeHtml([row.method?.toUpperCase(), row.name].filter(Boolean).join(" · "))}</span>`).join("");
  node.innerHTML = `<div class="comparison-plot"><svg viewBox="0 0 890 330" role="img" aria-label="${escapeHtml(`${xLabel}与 ${metric}`)}">${axis}<path class="chart-axis" d="M${left},${top} V${bottom} H${right}" fill="none" /><text x="${(left+right)/2}" y="317" text-anchor="middle">${xLabel}</text><text x="17" y="${(top+bottom)/2}" text-anchor="middle" transform="rotate(-90 17 ${(top+bottom)/2})">${escapeHtml(metric)}</text>${drawing}</svg></div><div class="comparison-legend">${legend}</div>`;
}

/* ------------------------------------------------------------------- paper */

const paper = { name: null, snapshots: [], main: "", snapshot: "", file: "", data: null, token: 0 };

function isArtifactRun(detail) {
  const job = detail?.job || {};
  if (job.kind === "artifact") return job.runner !== "cannbench-product";
  return job.image === "host .venv";  // runs launched before the containerized artifact runner
}

const isValSplit = (row) => row.split === "val" || row.split === "gate";

function resetPaper() {
  paper.name = null;
  paper.snapshots = [];
  paper.snapshot = "";
  paper.file = "";
  paper.data = null;
  paper.token += 1;
  $("paperSnapshot").innerHTML = "";
  $("paperSummary").textContent = "";
  $("paperEmpty").hidden = true;
  $("paperBody").hidden = true;
  $("paperPdf").hidden = true;
  $("paperPages").innerHTML = "";
  $("paperView").textContent = "";
}

function paperApi(params) {
  const query = new URLSearchParams({ root: state.root, name: state.selected, ...params });
  return api(`/api/artifact?${query}`);
}

function paperValScore(item) {
  const val = [...(item.evaluations || [])].reverse().find(isValSplit);
  return val ? scoreOf(val.metrics) : null;
}

function paperVerdict(item) {
  const bits = [];
  const guard = item.filter;
  if (guard) bits.push(`护栏 ${guard.failures?.length ? `拒绝（${guard.failures.join("、")}）` : guard.status || "-"}`);
  if (item.gate) bits.push(`准入 ${item.gate.reason || item.gate.status || "-"}`);
  return bits;
}

function paperSnapshotLabel(item, index) {
  const score = paperValScore(item);
  return [
    `#${index}`,
    item.root ? "基线" : item.attempt_id || item.record_id || "候选",
    item.id.slice(0, 8),
    score !== null ? `val ${fmtNumber(score)}` : null,
    ...paperVerdict(item),
    item.root ? null : `${(item.changes || []).length} 个文件改动`,
    item.error ? `读取失败` : null,
  ].filter(Boolean).join(" · ");
}

async function loadPaper(force = false) {
  const name = state.selected;
  if (!name || (!force && paper.name === name)) return;
  const previous = force ? paper.snapshot : "";
  resetPaper();
  const token = paper.token;
  $("paperEmpty").hidden = false;
  $("paperEmpty").textContent = "读取快照…";
  try {
    const payload = await paperApi({ view: "list" });
    if (token !== paper.token || state.selected !== name) return;
    paper.name = name;
    paper.main = payload.main || "";
    paper.snapshots = payload.snapshots || [];
    if (!paper.snapshots.length) {
      $("paperEmpty").textContent = "该运行还没有记录任何快照。";
      return;
    }
    $("paperEmpty").hidden = true;
    $("paperSnapshot").innerHTML = paper.snapshots
      .map((item, index) => `<option value="${escapeHtml(item.id)}">${escapeHtml(paperSnapshotLabel(item, index))}</option>`)
      .join("");
    const candidates = paper.snapshots.filter((item) => !item.root && !item.error);
    const fallback = (candidates[candidates.length - 1] || paper.snapshots[0]).id;
    $("paperSnapshot").value = paper.snapshots.some((item) => item.id === previous) ? previous : fallback;
    await selectPaperSnapshot();
  } catch (error) {
    if (token !== paper.token) return;
    $("paperEmpty").hidden = false;
    $("paperEmpty").textContent = error.message;
  }
}

async function selectPaperSnapshot() {
  const item = paper.snapshots.find((row) => row.id === $("paperSnapshot").value);
  if (!item) return;
  paper.token += 1;
  paper.snapshot = item.id;
  paper.file = "";
  paper.data = null;
  const guard = item.filter || {};
  const valMetrics = fmtMetrics([...(item.evaluations || [])].reverse().find(isValSplit)?.metrics);
  $("paperSummary").textContent = [
    `${item.file_count ?? "-"} 个文件`,
    item.parent_id ? `父快照 ${item.parent_id.slice(0, 8)}` : item.root ? "根快照" : null,
    Number.isFinite(guard.diff_ratio) ? `改动比例 ${(guard.diff_ratio * 100).toFixed(1)}%` : null,
    guard.warnings ? `${guard.warnings} 条护栏警告` : null,
    valMetrics !== "-" ? `val ${valMetrics}` : null,
  ].filter(Boolean).join(" · ");
  if (item.error) {
    $("paperBody").hidden = true;
    $("paperPdf").hidden = true;
    $("paperEmpty").hidden = false;
    $("paperEmpty").textContent = item.error;
    return;
  }
  $("paperEmpty").hidden = true;
  $("paperBody").hidden = false;
  renderPaperFiles(item);
  const first = (item.changes || []).find((change) => change.kind !== "removed");
  await Promise.all([selectPaperFile(first ? first.path : paper.main), loadPaperPdf(false)]);
}

function renderPaperFiles(item) {
  const changes = item.changes || [];
  const rows = changes.map((change) => ({ ...change }));
  if (paper.main && !rows.some((row) => row.path === paper.main)) rows.push({ path: paper.main, kind: "main" });
  const kinds = { added: "新增", removed: "删除", modified: "", main: "主文件" };
  $("paperFiles").innerHTML = rows.map((row) => {
    const counts = row.kind === "main" ? "" : `<span class="pf-add">+${row.added ?? 0}</span><span class="pf-del">−${row.removed ?? 0}</span>`;
    const tag = kinds[row.kind] ? `<span class="muted">${kinds[row.kind]}</span>` : "";
    return `<li><button type="button" data-path="${escapeHtml(row.path)}" ${row.kind === "removed" ? "disabled" : ""}>
      <span class="pf-name mono">${escapeHtml(row.path)}</span>${tag}${counts}</button></li>`;
  }).join("") || '<li class="muted tiny">无文件</li>';
  if (item.root) {
    $("paperFiles").insertAdjacentHTML("beforeend", '<li class="muted tiny" style="padding:6px 8px">根快照没有父版本，只能看全文</li>');
  } else if (!changes.length) {
    $("paperFiles").insertAdjacentHTML("afterbegin", '<li class="muted tiny" style="padding:6px 8px">与父快照相比没有文件改动</li>');
  }
}

async function selectPaperFile(path) {
  if (!path) return;
  const token = paper.token;
  paper.file = path;
  paper.data = null;
  $("paperFiles").querySelectorAll("button[data-path]").forEach((button) => {
    button.classList.toggle("active", button.dataset.path === path);
  });
  $("paperFileName").textContent = path;
  $("paperView").textContent = "读取中…";
  try {
    const data = await paperApi({ view: "file", snapshot: paper.snapshot, file: path });
    if (token !== paper.token || paper.file !== path) return;
    paper.data = data;
    renderPaperText();
  } catch (error) {
    if (token === paper.token && paper.file === path) $("paperView").textContent = error.message;
  }
}

function renderPaperText() {
  const data = paper.data;
  const view = $("paperView");
  if (!data) return;
  if (data.binary) {
    view.textContent = `二进制文件 · ${fmtTokens(data.size)} 字节`;
    return;
  }
  const mode = document.querySelector('input[name="paperMode"]:checked')?.value || "diff";
  if (mode === "diff" && data.diff) {
    view.innerHTML = data.diff.split("\n").map((line) => {
      const klass = line.startsWith("@@") ? "ln-hunk"
        : line.startsWith("+++") || line.startsWith("---") ? "ln-meta"
          : line.startsWith("+") ? "ln-add"
            : line.startsWith("-") ? "ln-del" : "";
      return `<div class="${klass}">${escapeHtml(line) || "&nbsp;"}</div>`;
    }).join("");
  } else {
    const note = mode === "diff" ? "%% 与父快照没有差异，下面显示全文\n\n" : "";
    view.textContent = `${note}${data.content || ""}${data.truncated ? "\n\n%% …内容过长，已截断" : ""}`;
  }
  view.scrollTop = 0;
}

async function loadPaperPdf(compile) {
  const token = paper.token;
  const snapshot = paper.snapshot;
  const info = $("paperPdfInfo");
  const log = $("paperBuildLog");
  $("paperPdf").hidden = false;
  $("paperPages").innerHTML = "";
  $("paperCompileBtn").hidden = true;
  $("paperDownloadBtn").hidden = true;
  log.hidden = true;
  info.textContent = compile ? "编译中，最长约 2 分钟…" : "读取编译结果…";
  try {
    const result = await paperApi({ view: "pdf", snapshot, ...(compile ? { compile: "1" } : {}) });
    if (token !== paper.token) return;
    if (!result.built) {
      info.textContent = "该快照还没有编译缓存";
      $("paperCompileBtn").hidden = false;
      return;
    }
    const problems = [
      ...(result.errors || []).map((item) => `错误：${typeof item === "string" ? item : JSON.stringify(item)}`),
      ...(result.undefined_refs || []).map((item) => `未定义引用：${item}`),
      ...(result.undefined_citations || []).map((item) => `未定义文献：${item}`),
      result.timed_out ? "编译超时" : null,
    ].filter(Boolean);
    info.textContent = [
      result.ok ? "编译成功" : "编译失败",
      result.pages ? `${result.pages} 页` : null,
      result.pdf_size ? `${(result.pdf_size / 1024).toFixed(0)} KB` : null,
      problems.length ? `${problems.length} 个问题` : null,
      (result.chktex_warnings || []).length ? `chktex ${(result.chktex_warnings || []).length} 条` : null,
    ].filter(Boolean).join(" · ");
    if (problems.length || !result.ok) {
      log.hidden = false;
      log.textContent = [...problems, result.ok ? "" : result.log_tail].filter(Boolean).join("\n");
    }
    $("paperDownloadBtn").hidden = !result.pdf_size;
    for (let page = 1; page <= (result.pages || 0); page += 1) {
      const image = await paperApi({ view: "page", snapshot, page: String(page) });
      if (token !== paper.token) return;
      const node = document.createElement("img");
      node.alt = `第 ${page} 页`;
      node.loading = "lazy";
      node.src = `data:image/png;base64,${image.data}`;
      $("paperPages").append(node);
    }
  } catch (error) {
    if (token !== paper.token) return;
    info.textContent = error.message;
    $("paperCompileBtn").hidden = false;
  }
}

async function downloadPaperPdf() {
  const button = $("paperDownloadBtn");
  button.disabled = true;
  try {
    const result = await paperApi({ view: "download", snapshot: paper.snapshot });
    const bytes = Uint8Array.from(atob(result.data), (char) => char.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = result.filename || "paper.pdf";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (error) {
    toast(error.message, "bad");
  } finally {
    button.disabled = false;
  }
}

/* ------------------------------------------------------------------ timers */

function startTimers() {
  state.timers.forEach((timer) => clearInterval(timer));
  state.timers = [];
  state.timers.push(
    setInterval(() => {
      if (state.page === "dataset" && state.datasetJob?.status === "running") refreshDatasetJob();
      if (!$("autoRefresh").checked || !state.root || state.routeRequest) return;
      if (state.page === "runs") loadRuns({ fast: !$("showStopped").checked });
      if (state.page === "detail" && state.selected) loadDetail(false);
    }, 3000),
  );
  state.timers.push(
    setInterval(() => {
      if (!$("autoRefresh").checked || !state.root || state.routeRequest) return;
      if (state.page === "overview") loadOverview();
    }, 12000),
  );
  state.timers.push(
    setInterval(() => {
      const now = new Date();
      const pad = (value) => String(value).padStart(2, "0");
      $("clock").textContent = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
    }, 1000),
  );
}

/* ------------------------------------------------------------------- wiring */

window.addEventListener("hashchange", showRoute);
$("rootBtn").addEventListener("click", connect);
$("rootInput").addEventListener("keydown", (event) => {
  if (event.key === "Enter") connect();
});
$("artifactResume").addEventListener("click", async () => {
  const detail = state.detail;
  if (!detail?.job || !window.confirm("恢复运行会继续调用已配置的模型。确认恢复？")) return;
  try {
    if (detail.job.runner === "cannbench-product") {
      await post("/api/resume", withRoot({name: detail.name, dry_run: false, confirm: true}));
    } else if (detail.job.kind === "model") {
      await post("/api/start", withRoot({run_name: detail.name, experiment: detail.job.experiment, dry_run: false, confirm: true, resume: true}));
    } else {
      await post("/api/start", withRoot({run_name: detail.name, experiment: detail.job.experiment, dry_run: false, confirm: true}));
    }
    await loadDetail(true, true);
  } catch (error) {
    toast(error.message, "bad");
  }
});
$("artifactExport").addEventListener("click", async () => {
  const detail = state.detail;
  if (!detail) return;
  try {
    const exported = await post("/api/artifact/export", withRoot({name: detail.name}));
    $("artifactExportPath").textContent = exported.path;
    $("artifactExportPath").hidden = false;
    toast("已导出产物 ZIP", "ok");
  } catch (error) {
    toast(error.message, "bad");
  }
});
$("benchmarkSelect").addEventListener("change", () => {
  const scenario = $("benchmarkSelect").value;
  const options = (state.catalog.experiments || []).filter((row) => row.benchmark === scenario && !row.error);
  if (options.length && !options.some((row) => (row.optimization_objects || ["harness"]).includes($("optimizationObject").value))) {
    $("optimizationObject").value = (options[0].optimization_objects || ["harness"])[0];
  }
  renderBaseOptions();
});
$("baseSelect").addEventListener("change", () => applyBaseDefaults(currentBase()));
$("harnessBase").addEventListener("change", () => renderBaseOptions());
$("optimizationObject").addEventListener("change", () => {
  const object = $("optimizationObject").value;
  const scenario = $("benchmarkSelect");
  if (!(state.catalog.experiments || []).some((row) => row.benchmark === scenario.value
      && (row.optimization_objects || ["harness"]).includes(object))) scenario.value = "";
  renderBaseOptions();
});
$("scopePaths").addEventListener("change", updateYamlStatus);
$("methodSelect").addEventListener("change", applyMethod);
$("templateImport").addEventListener("click", () => $("templateFile").click());
$("templateFile").addEventListener("change", () => importTemplate($("templateFile").files[0]));
$("createBtn").addEventListener("click", createOnly);
$("yamlOpen").addEventListener("click", openYamlEditor);
$("yamlClose").addEventListener("click", () => $("yamlDialog").close());
$("yamlValidate").addEventListener("click", () => validateEditedYaml(false));
$("yamlApply").addEventListener("click", () => validateEditedYaml(true));
$("yamlRestore").addEventListener("click", () => {
  state.yamlSource = null;
  updateYamlStatus();
  $("yamlDialog").close();
});
$("yamlDialog").addEventListener("close", () => {
  state.yamlRequest = null;
  ["yamlValidate", "yamlApply", "yamlRestore"].forEach((id) => { $(id).disabled = false; });
});
$("yamlText").addEventListener("input", () => { $("yamlStatus").textContent = ""; });
$("runBtn").addEventListener("click", createAndRun);
$("datasetStart").addEventListener("click", startDatasetJob);
$("datasetInspect").addEventListener("click", inspectDatasetSource);
$("datasetCancel").addEventListener("click", cancelDatasetJob);
$("datasetApply").addEventListener("click", applyDatasetJob);
$("apiSave").addEventListener("click", saveApiSettings);
$("configHint").addEventListener("click", (event) => {
  const trigger = event.target.closest("[data-open-api]");
  if (!trigger) return;
  location.hash = "#/settings";
});
$("imageRefresh").addEventListener("click", () => loadImages(true));
$("imageList").addEventListener("change", () => {
  const picker = $("imageList");
  const input = $("imageInput");
  input.hidden = picker.value !== "__custom__";
  if (input.hidden) input.value = picker.value;
  else input.focus();
});
$("refreshBtn").addEventListener("click", () => loadRuns({ fast: false }));
$("analyticsRefresh").addEventListener("click", loadOverview);
$("runFilter").addEventListener("input", renderRuns);
$("showStopped").addEventListener("change", () => loadRuns({ fast: false }));
$("stopBtn").addEventListener("click", stopSelected);
$("checkpointBtn").addEventListener("click", openCheckpointDialog);
$("checkpointClose").addEventListener("click", () => $("checkpointDialog").close());
$("checkpointPlan").addEventListener("click", previewCheckpoint);
$("checkpointCreate").addEventListener("click", createCheckpointBranch);
for (const id of ["checkpointPoint", "checkpointName", "checkpointOverrides"]) {
  $(id).addEventListener("input", resetCheckpointPreview);
}
$("resumeBtn").addEventListener("click", resumeSelected);
$("deleteBtn").addEventListener("click", openDeleteModal);
$("confirmCancel").addEventListener("click", closeDeleteModal);
$("confirmOk").addEventListener("click", confirmDelete);
$("confirmModal").addEventListener("click", (event) => {
  if (event.target === $("confirmModal")) closeDeleteModal();
});
$("reloadBtn").addEventListener("click", () => {
  if (!state.selected) return;
  state.detailRefresh = true;
  toast("正在重新读取容器产物…", "warn");
  loadDetail(true, true);
});
$("reloadLogBtn").addEventListener("click", () => {
  state.logOffset = 0;
  state.logTail = "";
  loadLog();
});
$("logSelect").addEventListener("change", () => {
  state.logName = $("logSelect").value;
  state.logOffset = 0;
  state.logTail = "";
  loadLog();
});
$("logLevel").addEventListener("change", renderLog);
$("logSearch").addEventListener("input", renderLog);
$("compareToggle").addEventListener("click", () => {
  state.compareMode = !state.compareMode;
  renderRuns();
});
$("compareClear").addEventListener("click", () => {
  state.comparePicked.clear();
  renderRuns();
});
$("compareStart").addEventListener("click", openComparison);
$("compareScope").addEventListener("change", () => renderComparisonCharts(true));
$("compareTestMetric").addEventListener("change", () => renderComparisonCharts());
$("compareValMetric").addEventListener("change", () => renderComparisonCharts());

document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((item) => item.classList.toggle("active", item === tab));
    document.querySelectorAll(".tabpane").forEach((pane) => {
      pane.hidden = pane.id !== `tab-${tab.dataset.tab}`;
    });
    if (tab.dataset.tab === "logs" && state.logName) loadLog();
    if (tab.dataset.tab === "game") loadGameReplay();
    else if (!$('gameReplayFrame').hidden) {
      resetGameReplay();
      $("tabBtnGame").hidden = !state.detail?.game_replay;
    }
    if (tab.dataset.tab === "paper") loadPaper();
  });
});

$("paperSnapshot").addEventListener("change", selectPaperSnapshot);
$("paperReloadBtn").addEventListener("click", () => loadPaper(true));
$("paperFiles").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-path]");
  if (button && !button.disabled) selectPaperFile(button.dataset.path);
});
document.querySelectorAll('input[name="paperMode"]').forEach((input) => input.addEventListener("change", renderPaperText));
$("paperCompileBtn").addEventListener("click", () => loadPaperPdf(true));
$("paperDownloadBtn").addEventListener("click", downloadPaperPdf);

for (const [button, split] of [["scoreVal", "val"], ["scoreTrain", "train"]]) {
  $(button).addEventListener("click", () => {
    selectedScoreSplit = split;
    if (state.detail) renderDetailScore(state.detail.evaluations || []);
  });
}

window.__rsiLab = state; // debugging handle (read-only by convention)

if (typeof ResizeObserver === "function") {
  const chartScore = $("chartScore");
  new ResizeObserver(() => {
    if (state.page === "detail" && state.detail && chartScore.clientWidth) {
      renderDetailScore(state.detail.evaluations || []);
    }
  }).observe(chartScore);
}

/* boot -------------------------------------------------------------------- */

async function initialWorkspaceRoot() {
  const fromUrl = new URLSearchParams(location.search).get("root");
  if (fromUrl && window.rsiLabHost.runtime !== "standalone") return fromUrl;
  const stored = labStorage.getItem("rsiLabRoot");
  let configured;
  try {
    configured = await window.rsiLabHost.defaultRoot();
  } catch (error) {
    if (window.rsiLabHost.runtime !== "standalone" && stored) return stored;
    throw error;
  }
  if (window.rsiLabHost.runtime === "standalone") return fromUrl || configured;
  const previousDefault = labStorage.getItem("rsiLabDefaultRoot");
  if (configured) labStorage.setItem("rsiLabDefaultRoot", configured);
  // A newly installed or reconfigured host must not inherit another workspace's
  // browser cache. Once reconciled, preserve the user's manual selection.
  return configured && configured !== previousDefault ? configured : stored || configured;
}

(async function boot() {
  try {
    const root = await initialWorkspaceRoot();
    if (window.rsiLabHost.runtime === "standalone" && assistantEnabled() && !labStorage.getItem("rsiLabTheme")) {
      document.documentElement.dataset.theme = "light";
      $("themeToggle").setAttribute("aria-pressed", "true");
    }
    window.dispatchEvent?.(new Event("rsi-lab-ready"));
    $("rootInput").value = root;
    await showRoute();
    if (root) await connect({ startup: true });
  } catch (error) {
    toast(error.message, "bad");
  } finally {
    document.body.classList.remove("booting");
    animateRoute(document.querySelector("[data-page]:not([hidden])"));
  }
})();

$('gameReplayReload').addEventListener('click', () => loadGameReplay(true));
