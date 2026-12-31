// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
(() => {
  const SVG_NS = "http://www.w3.org/2000/svg";

  const CASE_ART = {
    searchqa: {
      icon: "search",
      art: [
        ["rect", { x: "8", y: "5", width: "43", height: "45", rx: "6" }],
        ["path", { d: "M16 15h26M16 23h16M16 31h11M16 39h9M59 38l13 13" }],
        ["circle", { cx: "48", cy: "28", r: "15" }],
        ["path", { d: "M42 25a6 6 0 1 1 9 5q-3 1-3 4m0 3v1" }],
      ],
    },
    aime: {
      icon: "geometry",
      tone: "violet",
      art: [
        ["path", { d: "M10 46 36 7l34 39ZM36 7v39m0-8h8v8M20 31a18 18 0 0 1 8 15" }],
        ...[
          [10, 46],
          [36, 7],
          [70, 46],
        ].map(([cx, cy]) => ["circle", { cx, cy, r: 3 }]),
      ],
    },
    mbpp: {
      icon: "code",
      tone: "teal",
      art: [
        ["rect", { x: "5", y: "5", width: "70", height: "46", rx: "6" }],
        ["path", { d: "M5 16h70M12 11h2m4 0h2m4 0h2m2 14-10 8 10 8m24-16 10 8-10 8m-9-19-6 22" }],
      ],
    },
    gpqa: {
      icon: "lab",
      tone: "violet",
      art: [
        ...[0, 60, 120].map((angle) => [
          "ellipse",
          { cx: 40, cy: 28, rx: 29, ry: 11, transform: `rotate(${angle} 40 28)` },
        ]),
        ["circle", { cx: 40, cy: 28, r: 4, class: "case-dot" }],
      ],
    },
    cannbench: {
      icon: "chip",
      tone: "teal",
      art: [
        ["path", { d: "M24 4v48M35 4v48M46 4v48M57 4v48M12 17h56M12 28h56M12 39h56" }],
        ["rect", { x: "17", y: "9", width: "46", height: "38", rx: "6" }],
        ["rect", { x: "26", y: "16", width: "28", height: "24", rx: "3" }],
        ["path", { d: "M35 16v24m10-24v24M26 28h28" }],
      ],
    },
    swebench: {
      icon: "branch",
      art: [
        [
          "path",
          { d: "M5 12h13q8 0 14 16t14 16h28M5 28h69M5 44h13q8 0 14-16t14-16h28M67 6l7 6-7 6m0 4 7 6-7 6m0 4 7 6-7 6" },
        ],
        ["circle", { cx: "10", cy: "12", r: "4" }],
        ["circle", { cx: "10", cy: "28", r: "4" }],
        ["circle", { cx: "10", cy: "44", r: "4" }],
      ],
    },
    kitchen_coop: {
      icon: "pot",
      tone: "amber",
      art: [
        [
          "path",
          {
            d: "M14 24h52l-4 20q-1 6-8 6H26q-7 0-8-6ZM14 29H6v5h10m48 0h10v-5h-8M11 20h58M29 15c-7-6 7-6 0-12m11 12c-7-6 7-6 0-12m11 12c-7-6 7-6 0-12",
          },
        ],
      ],
    },
    paper_refinement: {
      icon: "paper",
      tone: "teal",
      art: [
        [
          "path",
          { d: "M47 50H14V5h32l10 10v8M46 5v11h10M22 19h16M22 27h23M22 35h13M44 45l2-9 20-20 7 7-20 20ZM61 21l7 7" },
        ],
      ],
    },
    tank_arena: {
      icon: "aim",
      tone: "violet",
      art: [
        ["circle", { cx: 40, cy: 28, r: 21 }],
        ["circle", { cx: 40, cy: 28, r: 11 }],
        ["path", { d: "M40 2v12m0 28v12M9 28h17m28 0h17" }],
        ["circle", { cx: 40, cy: 28, r: 2, class: "case-dot" }],
      ],
    },
    tetris_group: {
      icon: "blocks",
      tone: "amber",
      art: [
        ...[
          [33, 3],
          [46, 3],
          [59, 3],
          [46, 16],
          [7, 29],
          [20, 29],
          [7, 42],
          [20, 42],
          [33, 42],
          [46, 42],
          [59, 42],
          [59, 29],
        ].map(([x, y]) => ["rect", { x, y, width: 11, height: 11, rx: 2 }]),
      ],
    },
    werewolf_arena: {
      icon: "swarm",
      tone: "violet",
      art: [["path", { d: "M55 7a23 23 0 1 0 11 35A26 26 0 0 1 55 7ZM60 13v13m-6-6h12M16 8v8m-4-4h8" }]],
    },
    generic: {
      icon: "versions",
      art: [
        ["path", { d: "m8 38 32 14 32-14-32-14Z" }],
        ["path", { d: "m8 28 32 14 32-14-32-14Z" }],
        ["path", { d: "m8 18 32 14 32-14L40 4Z" }],
        ["circle", { cx: "40", cy: "18", r: "4" }],
      ],
    },
  };

  const STATUS_LABELS = {
    idle: "等待输入",
    planning: "规划中",
    clarify: "等待补充",
    review: "待确认方案",
    failed: "规划失败",
    started: "实验已创建",
  };

  function svgEl(tag, attrs = {}) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      el.setAttribute(k, String(v));
    }
    return el;
  }

  function iconSvg(name, cls = "") {
    const svg = svgEl("svg", { "aria-hidden": "true" });
    if (cls) svg.setAttribute("class", cls);
    svg.appendChild(svgEl("use", { href: `#${name}` }));
    return svg;
  }

  function createSprite() {
    const svg = svgEl("svg", { class: "sprite", "aria-hidden": "true" });
    const defs = svgEl("defs");

    const symbols = {
      search: [
        ["circle", { cx: 10, cy: 10, r: 7 }],
        ["path", { d: "m15 15 6 6" }],
      ],
      pot: [["path", { d: "M4 11h16l-2 9H6ZM2 11h20M8 7V4m4 3V4m4 3V4" }]],
      paper: [["path", { d: "M5 2h10l4 4v16H5ZM14 2v5h5M9 11h6m-6 4h6" }]],
      aim: [
        ["circle", { cx: 12, cy: 12, r: 8 }],
        ["path", { d: "M12 1v6m0 10v6M1 12h6m10 0h6" }],
      ],
      blocks: [["path", { d: "M3 3h8v8H3ZM13 3h8v8h-8ZM3 13h8v8H3Z" }]],
      geometry: [["path", { d: "M2 20 11 4l11 16ZM11 4v16m0-4h4v4" }]],
      chip: [
        ["rect", { x: 5, y: 5, width: 14, height: 14, rx: 2 }],
        ["path", { d: "M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3M9 9h6v6H9z" }],
      ],
      branch: [
        ["path", { d: "M6 5v14m0-5q12 0 12-8" }],
        ...[
          [6, 4],
          [6, 20],
          [18, 4],
        ].map(([cx, cy]) => ["circle", { cx, cy, r: 2 }]),
      ],
      plus: [["path", { d: "M5 12h14M12 5v14" }]],
      folder: [["path", { d: "M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z" }]],
      history: [["path", { d: "M3 5v5h5M3.5 10A9 9 0 1 1 5 18M12 7v5l3 2" }]],
      lab: [["path", { d: "M9 3h6m-5 0v7L4 19q-1 2 2 2h12q3 0 2-2l-6-9V3M7 15h10" }]],
      sliders: [
        ["path", { d: "M4 6h16M4 12h16M4 18h16" }],
        ["circle", { cx: "9", cy: "6", r: "2" }],
        ["circle", { cx: "15", cy: "12", r: "2" }],
        ["circle", { cx: "10", cy: "18", r: "2" }],
      ],
      moon: [["path", { d: "M21 13A9 9 0 0 1 11 3a9 9 0 1 0 10 10Z" }]],
      sun: [
        ["circle", { cx: "12", cy: "12", r: "4" }],
        ["path", { d: "M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1" }],
      ],
      arrow: [["path", { d: "M12 20V4m-7 7 7-7 7 7" }]],
      refresh: [["path", { d: "M3 12a9 9 0 0 1 15.5-6.3L21 8m0-5v5h-5M21 12a9 9 0 0 1-15.5 6.3L3 16m0 5v-5h5" }]],
      panel: [
        ["rect", { x: "3", y: "4", width: "18", height: "16", rx: "3" }],
        ["path", { d: "M10 4v16" }],
      ],
      play: [["path", { d: "M6 4v16l14-8Z" }]],
      stop: [["rect", { x: "6", y: "6", width: "12", height: "12", rx: "2" }]],
      down: [["path", { d: "m6 9 6 6 6-6" }]],
      check: [["path", { d: "m5 12 4.5 4.5L19 7" }]],
      edit: [["path", { d: "M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z" }]],
      close: [["path", { d: "M18 6 6 18M6 6l12 12" }]],
      alert: [
        ["circle", { cx: "12", cy: "12", r: "9" }],
        ["path", { d: "M12 8v5M12 16.5h.01" }],
      ],
      code: [["path", { d: "m7 7-5 5 5 5M17 7l5 5-5 5M14 4l-4 16" }]],
      versions: [["path", { d: "m2 8 10-5 10 5-10 5Zm0 5 10 5 10-5M2 17l10 5 10-5" }]],
      swarm: [
        ["circle", { cx: "12", cy: "5", r: "3" }],
        ["circle", { cx: "5", cy: "18", r: "3" }],
        ["circle", { cx: "19", cy: "18", r: "3" }],
        ["path", { d: "m10 8-4 7m8-7 4 7M8 18h8" }],
      ],
    };

    const ribbon = svgEl("linearGradient", { id: "ribbon", x1: "0", y1: "0", x2: "1", y2: ".6" });
    ribbon.append(
      svgEl("stop", { "stop-color": "#14d8ff" }),
      svgEl("stop", { offset: ".44", "stop-color": "#1476ff" }),
      svgEl("stop", { offset: ".72", "stop-color": "#5244ef" }),
      svgEl("stop", { offset: "1", "stop-color": "#9660ff" }),
    );
    const fold = svgEl("linearGradient", { id: "fold", x1: "0", y1: "0", x2: "1", y2: ".4" });
    fold.append(
      svgEl("stop", { "stop-color": "#1155d5" }),
      svgEl("stop", { offset: ".5", "stop-color": "#33b5ff" }),
      svgEl("stop", { offset: "1", "stop-color": "#714bff" }),
    );
    const mark = svgEl("symbol", { id: "mark", viewBox: "0 0 100 64" });
    mark.append(
      svgEl("path", {
        fill: "url(#ribbon)",
        "fill-rule": "evenodd",
        d: "M50 22C42 12 36 6 25 6C10 6 1 18 1 32s9 26 24 26c11 0 17-7 25-17 8 10 14 17 25 17 15 0 24-12 24-26S90 6 75 6C64 6 58 12 50 22ZM42 32C35 41 31 46 25 46c-8 0-12-6-12-14s4-14 12-14c6 0 10 5 17 14Zm16 0c7-9 11-14 17-14 8 0 12 6 12 14s-4 14-12 14c-6 0-10-5-17-14Z",
      }),
      svgEl("path", {
        fill: "url(#fold)",
        d: "M25 6C45 6 59 46 75 46c7 0 12-6 12-14 0 15-8 26-18 25C53 54 37 18 25 18c-7 0-12 6-12 14C13 18 17 8 25 6Z",
      }),
    );
    defs.append(ribbon, fold, mark);

    for (const [id, paths] of Object.entries(symbols)) {
      const sym = svgEl("symbol", { id, viewBox: "0 0 24 24" });
      for (const [tag, attrs] of paths) sym.appendChild(svgEl(tag, attrs));
      defs.appendChild(sym);
    }

    svg.appendChild(defs);
    return svg;
  }

  function createRingController(canvas) {
    const ctx = canvas.getContext ? canvas.getContext("2d") : null;
    const motion =
      typeof window.matchMedia === "function"
        ? window.matchMedia("(prefers-reduced-motion: reduce)")
        : { matches: false };
    const tau = Math.PI * 2;
    const { sin, cos } = Math;
    let seed = 53;
    const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
    const dust = Array.from({ length: 1350 }, () => ({
      angle: random() * tau,
      offset: (random() + random() - 1) * 83,
      radius: 0.35 + random() ** 4 * 1.6,
      speed: 0.04 + random() * 0.12,
    }));
    const samples = Array.from({ length: 241 }, (_, j) => {
      const a = (j * tau) / 240;
      return { a, x: cos(a), y: sin(a) };
    });

    let phase = 0;
    let previous = 0;
    let frame = 0;
    let isDark = false;
    let mode = "ambient"; // "ambient" | "active" | "static"
    let destroyed = false;
    let paused = false;

    function circle(x, y, r, fill) {
      ctx.beginPath();
      ctx.arc(x, y, r, 0, tau);
      if (fill) ctx.fill();
      else ctx.stroke();
    }

    function draw() {
      if (!ctx || destroyed) return;
      const night = isDark;
      ctx.clearRect(-240, -240, 480, 480);

      const gradient = ctx.createLinearGradient(-146, -64, 145, 60);
      gradient.addColorStop(0, night ? "#4be4ff" : "#00bfe9");
      gradient.addColorStop(0.32, night ? "#529cff" : "#187aff");
      gradient.addColorStop(0.64, night ? "#738cff" : "#5050ff");
      gradient.addColorStop(1, night ? "#d790ff" : "#994dff");

      const halo = ctx.createRadialGradient(0, 0, 25, 0, 0, 215);
      halo.addColorStop(0, night ? "#3468f530" : "#fffffffa");
      halo.addColorStop(0.39, night ? "#526bff16" : "#ffffffa0");
      halo.addColorStop(0.64, night ? "#6357e761" : "#84a4ff40");
      halo.addColorStop(0.83, night ? "#4675fc20" : "#85afff17");
      halo.addColorStop(1, "#698cff00");

      ctx.globalAlpha = 1;
      ctx.fillStyle = halo;
      circle(0, 0, 215, true);

      ctx.fillStyle = gradient;
      ctx.strokeStyle = gradient;
      ctx.lineWidth = 0.6;
      ctx.globalAlpha = 0.26;
      for (const r of [79, 103, 184]) circle(0, 0, r, false);
      ctx.setLineDash([1, 4]);
      circle(0, 0, 199, false);
      circle(0, 0, 97, false);
      ctx.setLineDash([]);

      ctx.beginPath();
      for (let j = 0; j < 160; j += 1) {
        const a = (j / 160) * tau;
        const r = j % 10 ? 189 : 194;
        ctx.moveTo(185 * cos(a), 185 * sin(a));
        ctx.lineTo(r * cos(a), r * sin(a));
      }
      ctx.stroke();

      for (let layer = 0; layer < 3; layer += 1) {
        const n = layer === 0 ? 46 : 24;
        for (let i = 0; i < n; i += 1) {
          const u = i / (n - 1) - 0.5;
          const f = layer * 2.1 + phase;
          ctx.globalAlpha = (layer === 0 ? 0.35 : 0.19) + 0.08 * cos(u * tau);
          ctx.lineWidth = i % 7 === 0 ? 1.1 : 0.68;
          ctx.beginPath();
          for (const { a, x, y } of samples) {
            const radius =
              141 +
              6 * sin(3 * a - phase) +
              17 * sin(2 * a + f + u * 2.5) +
              8 * cos(5 * a - f + u * 2) +
              24 * u * sin(3 * a + f);
            ctx.lineTo(x * radius, y * radius);
          }
          ctx.stroke();
        }
      }

      for (const p of dust) {
        const a = p.angle + phase * p.speed;
        const r = 145 + p.offset + 10 * sin(4 * a - phase);
        ctx.globalAlpha = 0.34 + 0.28 * sin(phase * 2 + p.angle * 9 + p.offset);
        circle(r * cos(a), r * sin(a), p.radius, true);
      }

      for (let j = 0; j < 7; j += 1) {
        const a = phase * 0.33 + j * 2.4;
        const r = [184, 103, 165][j % 3];
        ctx.globalAlpha = 0.16;
        circle(r * cos(a), r * sin(a), 7, true);
        ctx.globalAlpha = 0.9;
        circle(r * cos(a), r * sin(a), 2.8, true);
      }
    }

    function stopRaf() {
      if (frame) {
        cancelAnimationFrame(frame);
        frame = 0;
      }
    }

    function tick(now) {
      if (destroyed) return;
      if (!previous || now - previous >= 40) {
        const speed = mode === "active" ? 0.00115 : 0.00032;
        if (previous) phase += Math.min(80, now - previous) * speed;
        previous = now;
        draw();
      }
      frame = requestAnimationFrame(tick);
    }

    function update() {
      if (!ctx || destroyed || paused) return;
      stopRaf();
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const size = Math.round((canvas.clientWidth || 0) * dpr);
      if (!size || document.hidden) return;
      if (canvas.width !== size || canvas.height !== size) {
        canvas.width = size;
        canvas.height = size;
      }
      ctx.setTransform(size / 480, 0, 0, size / 480, size / 2, size / 2);
      draw();
      if (!motion.matches && mode !== "static") {
        previous = 0;
        frame = requestAnimationFrame(tick);
      }
    }

    let resizeFrame;
    const resizeObserver =
      typeof ResizeObserver === "function"
        ? new ResizeObserver(() => {
            // Resizing the drawing buffer inside the observer can trigger another layout.
            cancelAnimationFrame(resizeFrame);
            resizeFrame = requestAnimationFrame(update);
          })
        : null;
    resizeObserver?.observe(canvas);
    motion.addEventListener?.("change", update);
    document.addEventListener("visibilitychange", update);

    return {
      setState(nextDark, nextMode) {
        paused = false;
        const changed = isDark !== nextDark || mode !== nextMode;
        isDark = nextDark;
        mode = nextMode;
        if (changed) update();
      },
      resize: update,
      pause() {
        paused = true;
        stopRaf();
        cancelAnimationFrame(resizeFrame);
      },
      destroy() {
        destroyed = true;
        stopRaf();
        resizeObserver?.disconnect();
        cancelAnimationFrame(resizeFrame);
        motion.removeEventListener?.("change", update);
        document.removeEventListener("visibilitychange", update);
      },
    };
  }

  function formatCounts(counts) {
    if (!counts || typeof counts !== "object") return "";
    const parts = [];
    if (counts.train != null) parts.push(`Train ${counts.train}`);
    if (counts.val != null) parts.push(`Val ${counts.val}`);
    else if (counts.gate != null) parts.push(`Gate ${counts.gate}`);
    if (counts.test != null) parts.push(`Test ${counts.test}`);
    else if (counts.sealed != null) parts.push(`Sealed ${counts.sealed}`);
    return parts.join(" / ");
  }

  function harnessItemFor(harnesses, backendId) {
    if (!harnesses || !Array.isArray(harnesses.items) || !backendId) return null;
    return harnesses.items.find((item) => item && item.id === backendId) || null;
  }

  function isHarnessReadyForRole(harnesses, backendId, roleKey) {
    if (!harnesses || !Array.isArray(harnesses.items)) return true;
    const item = harnessItemFor(harnesses, backendId);
    return Boolean(
      item &&
        item.connected === true &&
        Array.isArray(item.ready) &&
        item.ready.includes(roleKey) &&
        (!Array.isArray(item.roles) || item.roles.includes(roleKey)),
    );
  }

  function harnessUnavailableReason(harnesses, backendId, roleKey) {
    const item = harnessItemFor(harnesses, backendId);
    if (!item) return "尚未接入";
    if (item.reasons && typeof item.reasons[roleKey] === "string" && item.reasons[roleKey]) {
      return item.reasons[roleKey];
    }
    return item.connected ? `当前不可用于 ${roleKey}` : "尚未接入";
  }

  function resolveDefaultRoleProfile(profiles, roleBindingProfile, harnessProfile, defaultProfileId) {
    const list = Array.isArray(profiles) ? profiles : [];
    const find = (id) => (id ? list.find((p) => p.id === id) || null : null);
    return find(roleBindingProfile) || find(harnessProfile) || find(defaultProfileId) || null;
  }

  function summaryRows(summary, roles, harnesses = null) {
    if (!summary || typeof summary !== "object") return [];
    const backendMap = { liteagent: "LiteAgent", jiuwenswarm: "JiuwenSwarm" };
    const optMap = { artifact: "产物 (Artifact)", harness: "Harness" };
    const countsText = formatCounts(summary.counts);
    const tokenText =
      summary.token_limit === null
        ? "未设上限"
        : summary.token_limit !== undefined
          ? Number(summary.token_limit).toLocaleString("zh-CN")
          : null;

    const describe = (name) => {
      const role = roles[name];
      if (!role) return summary[name];
      return [backendDisplayLabel(role.backend, role, harnesses), role.model, role.source].filter(Boolean).join(" · ");
    };
    const candidates = [
      { label: "优化目标 (Target)", value: describe("target") },
      { label: "优化执行器 (Worker)", value: describe("worker") },
      { label: "可修改范围 (Scope)", value: summary.scope },
      { label: "数据集 / 场景", value: summary.dataset },
      { label: "优化对象", value: optMap[summary.optimization_object] || summary.optimization_object },
      { label: "Harness 底座", value: backendMap[summary.backend] || summary.backend },
      { label: "优化方法", value: summary.method ? String(summary.method).toUpperCase() : "沿用模板" },
      { label: "计划轮数", value: summary.round_limit > 0 ? String(summary.round_limit) : null },
      { label: "每周期轮数", value: summary.rounds_per_epoch > 0 ? String(summary.rounds_per_epoch) : null },
      { label: "最大尝试次数", value: summary.max_attempts != null ? String(summary.max_attempts) : null },
      { label: "数据划分", value: countsText || null },
      { label: "Token 预算", value: tokenText },
      { label: "费用上限", value: summary.cost_limit != null ? String(summary.cost_limit) : null },
      { label: "实验模型", value: roles.target?.model || roles.worker?.model ? null : summary.model, mono: true },
      { label: "运行镜像", value: summary.image, mono: true },
      { label: "任务模板", value: summary.template, mono: true },
    ];
    return candidates.filter((item) => item.value !== null && item.value !== undefined && item.value !== "");
  }

  function noticeTone(model) {
    if (model.disabled || model.status === "failed") return "bad";
    if (model.runStatus === "失败") return "bad";
    if (["待确认", "已停止", "执行已中断", "停止中"].includes(model.runStatus)) return "warn";
    if (/^(?:状态待确认|无法|失败|错误|中断|无效)/.test(model.notice)) return "bad";
    if (/警告|注意|受限|未连接|不可用|尚未接入/.test(model.notice)) return "warn";
    if (model.status === "review" || model.status === "started") return "ok";
    return "info";
  }

  function isCliManagedBackend(backendId, roleObj = null) {
    // A Codex Harness can use the Broker, unlike an external CLI mutator.
    return Boolean(roleObj?.external && (backendId === roleObj.backend || ["codex", "workswarm"].includes(backendId)));
  }

  function normalizeProfiles(rawProfiles) {
    if (!Array.isArray(rawProfiles)) return [];
    return rawProfiles
      .filter((item) => item && typeof item === "object" && typeof item.id === "string" && item.id)
      .map((item) => ({
        id: item.id,
        name: typeof item.name === "string" && item.name ? item.name : item.id,
        model: typeof item.model === "string" ? item.model : "",
      }));
  }

  function normalizeRole(raw) {
    if (!raw || typeof raw !== "object") return null;
    const backends = Array.isArray(raw.backends)
      ? raw.backends
          .filter((item) => item && typeof item === "object" && typeof item.id === "string" && item.id)
          .map((item) => ({
            id: item.id,
            label: typeof item.label === "string" && item.label ? item.label : item.id,
          }))
      : [];
    return {
      backend: typeof raw.backend === "string" ? raw.backend : "",
      model: typeof raw.model === "string" ? raw.model : "",
      source: typeof raw.source === "string" ? raw.source : "",
      profile: typeof raw.profile === "string" ? raw.profile : "",
      backends,
      editable: Boolean(raw.editable),
      reason: typeof raw.reason === "string" ? raw.reason : "",
      external: Boolean(raw.external),
    };
  }

  function formatProfileOption(profile) {
    return profile.model ? `${profile.name} (${profile.model})` : profile.name;
  }

  function backendDisplayLabel(backendId, roleObj, harnesses = null) {
    if (!backendId) return "—";
    const harnessItem = harnessItemFor(harnesses, backendId);
    if (harnessItem?.label) return harnessItem.label;
    const matched = roleObj?.backends?.find((b) => b.id === backendId);
    if (matched) return matched.label;
    const known = {
      liteagent: "LiteAgent",
      jiuwenswarm: "JiuwenSwarm",
      codex: "Codex",
      workswarm: "WorkSwarm",
    };
    return known[String(backendId).toLowerCase()] || backendId;
  }

  function formatRolePortMeta(roleObj, profiles, harnesses = null) {
    if (!roleObj) return "";
    const parts = [];
    if (roleObj.backend) parts.push(backendDisplayLabel(roleObj.backend, roleObj, harnesses));
    if (isCliManagedBackend(roleObj.backend, roleObj)) {
      parts.push(roleObj.model ? `${roleObj.model} · CLI` : "CLI 管理");
    } else if (roleObj.profile) {
      const matched = profiles.find((p) => p.id === roleObj.profile);
      parts.push(matched ? matched.name : roleObj.model || roleObj.profile);
    } else if (roleObj.model) {
      parts.push(roleObj.model);
    }
    return parts.join(" · ");
  }

  function button(text, iconName, cls = "") {
    const btn = document.createElement("button");
    btn.type = "button";
    if (cls) btn.className = cls;
    if (iconName) btn.appendChild(iconSvg(iconName));
    if (text) {
      btn.setAttribute("aria-label", text);
      const span = document.createElement("span");
      span.className = "btn-text";
      span.textContent = text;
      btn.appendChild(span);
    }
    return btn;
  }

  function createThreadDrawer(shell, onAction) {
    const drawer = document.createElement("dialog");
    drawer.className = "thread-drawer";
    drawer.setAttribute("aria-label", "对话历史");
    const head = document.createElement("header");
    const title = document.createElement("strong");
    title.textContent = "对话历史";
    const close = button("关闭历史", "close", "thread-icon");
    head.append(title, close);
    const create = button("新建对话", "plus", "thread-create");
    const content = document.createElement("div");
    content.className = "thread-content";
    const notice = document.createElement("p");
    notice.setAttribute("role", "status");
    drawer.append(head, create, content, notice);
    shell.appendChild(drawer);
    let active = "";
    let generation = 0;

    function select(target) {
      drawer.close();
      if (target) onAction("open-thread", target);
      else onAction("new");
    }

    function confirmDelete(row, thread) {
      const caption = document.createElement("span");
      caption.textContent = "删除此对话？实验会保留";
      const cancel = button("取消");
      const remove = button("删除", "", "thread-remove");
      const previous = [...row.childNodes];
      row.replaceChildren(caption, cancel, remove);
      cancel.focus();
      cancel.onclick = () => row.replaceChildren(...previous);
      remove.onclick = async () => {
        cancel.disabled = true;
        remove.disabled = true;
        try {
          await onAction("delete-thread", thread);
          if (drawer.open) await refresh();
        } catch (error) {
          notice.textContent = error.message;
          row.replaceChildren(...previous);
        }
      };
    }

    function projectBadgeText(root, projectNames, multiProject) {
      if (!multiProject || !root) return "";
      return projectNames.get(root) || root.split(/[\\/]/).filter(Boolean).pop() || root;
    }

    function threadRow(thread, experiment, projectLabel) {
      const row = document.createElement("div");
      row.className = "thread-row";
      const open = button(thread.title);
      open.title = thread.title;
      open.setAttribute("aria-current", String(active === thread.thread_id));
      open.onclick = () => select(thread);
      if (projectLabel) {
        const badge = document.createElement("small");
        badge.className = "project-badge";
        badge.textContent = projectLabel;
        badge.title = thread.workspace_root || projectLabel;
        open.appendChild(badge);
      }
      if (experiment) {
        const tag = document.createElement("small");
        tag.textContent = experiment;
        tag.title = experiment;
        open.appendChild(tag);
      }
      const remove = button("删除对话", "close", "thread-icon");
      remove.setAttribute("aria-label", "删除对话 " + thread.title);
      remove.onclick = () => confirmDelete(row, thread);
      row.append(open, remove);
      return row;
    }

    function section(label) {
      const part = document.createElement("section");
      const heading = document.createElement("h3");
      heading.textContent = label;
      part.appendChild(heading);
      return part;
    }

    function renderList({ runs = [], threads = [], projects = [], currentRoot, runsUnavailable }) {
      const tree = section("实验");
      const recent = section("最近对话");
      const projectNames = new Map();
      for (const project of projects) {
        const key = project.root || project.workspace_root;
        if (key && project.name) projectNames.set(key, project.name);
      }
      const distinctRoots = new Set(projectNames.keys());
      for (const run of runs) {
        const root = run.workspace_root || currentRoot;
        if (root) distinctRoots.add(root);
        if (root && run.workspace_name && !projectNames.has(root)) projectNames.set(root, run.workspace_name);
      }
      for (const thread of threads) {
        if (thread.workspace_root) distinctRoots.add(thread.workspace_root);
      }
      const multiProject = distinctRoots.size > 1;
      const experiments = new Map();
      function include(root, name) {
        const key = JSON.stringify([root, name]);
        if (!experiments.has(key)) experiments.set(key, { workspace_root: root, name, children: [] });
        return experiments.get(key);
      }
      for (const run of runs) include(run.workspace_root || currentRoot, run.name);
      for (const thread of threads) {
        const name = thread.bound_experiment_id;
        if (name) include(thread.workspace_root, name).children.push(thread);
        recent.appendChild(
          threadRow(thread, name, projectBadgeText(thread.workspace_root, projectNames, multiProject)),
        );
      }
      for (const experiment of experiments.values()) {
        const group = document.createElement("details");
        const summary = document.createElement("summary");
        const { name, children, workspace_root: expRoot } = experiment;
        const current = children.some((thread) => thread.thread_id === active);
        summary.textContent = name;
        summary.title = expRoot ? `${name} (${expRoot})` : name;
        const badgeText = projectBadgeText(expRoot, projectNames, multiProject);
        if (badgeText) {
          const badge = document.createElement("small");
          badge.className = "project-badge";
          badge.textContent = badgeText;
          badge.title = expRoot;
          summary.appendChild(badge);
        }
        if (current) summary.setAttribute("aria-current", "true");
        group.open = current;
        group.appendChild(summary);
        const actions = document.createElement("div");
        actions.className = "experiment-actions";
        for (const [action, label] of [
          ["discuss", "另开对话"],
          ["show-run", "查看实验"],
        ]) {
          const link = button(label);
          link.onclick = () => {
            drawer.close();
            onAction(action, experiment);
          };
          actions.appendChild(link);
        }
        group.appendChild(actions);
        for (const thread of children) group.appendChild(threadRow(thread));
        tree.appendChild(group);
      }
      if (!experiments.size || runsUnavailable) {
        const empty = document.createElement("p");
        empty.textContent = runsUnavailable
          ? "部分实验暂时无法读取，请稍后重试。"
          : "创建实验后，可以在这里查看相关对话。";
        tree.appendChild(empty);
      }
      if (!threads.length) {
        const empty = document.createElement("p");
        empty.textContent = "开始对话后，记录会显示在这里。";
        recent.appendChild(empty);
      }
      content.replaceChildren(tree, recent);
    }

    async function refresh() {
      const request = ++generation;
      notice.textContent = "正在读取对话…";
      try {
        const data = await onAction("threads");
        if (!drawer.open || request !== generation) return;
        renderList(data);
        notice.textContent = "";
      } catch (error) {
        if (request === generation) notice.textContent = error.message;
      }
    }

    close.onclick = () => drawer.close();
    create.onclick = () => select("");
    drawer.addEventListener("click", (event) => {
      if (event.target === drawer && event.clientX > drawer.getBoundingClientRect().right) drawer.close();
    });
    const toggle = button("对话历史", "history", "secondary thread-toggle");
    toggle.setAttribute("aria-haspopup", "dialog");
    toggle.onclick = () => {
      content.replaceChildren();
      drawer.showModal();
      refresh();
    };
    return {
      toggle,
      update(id, disabled) {
        active = id;
        toggle.disabled = disabled;
      },
      close() {
        if (drawer.open) drawer.close();
      },
    };
  }

  window.createAgentView = (host, onAction) => {
    const shadow = host.attachShadow({ mode: "open" });

    const stylesheet = document.createElement("link");
    stylesheet.rel = "stylesheet";
    stylesheet.href = "./agent-view.css?v=20261229-tables";

    const shell = document.createElement("div");
    shell.className = "shell is-home";

    const sprite = createSprite();
    const historyDrawer = createThreadDrawer(shell, onAction);
    const homeTools = document.createElement("div");
    homeTools.className = "home-only home-tools";
    shell.appendChild(homeTools);

    // Main dual-mode workspace
    const main = document.createElement("main");

    // Stage section
    const stageSection = document.createElement("section");
    stageSection.className = "stage";
    stageSection.setAttribute("aria-label", "状态与方案画布");

    const stageBar = document.createElement("div");
    stageBar.className = "bar task-only";

    const barLeft = document.createElement("div");
    barLeft.className = "bar-left";
    const panelToggleBtn = button("对话", "panel", "panel-toggle");
    panelToggleBtn.setAttribute("aria-label", "展开或收起对话面板");
    panelToggleBtn.setAttribute("aria-pressed", "true");
    const statusPill = document.createElement("span");
    statusPill.className = "status-pill";
    statusPill.setAttribute("role", "status");
    barLeft.append(panelToggleBtn, statusPill);

    const barRight = document.createElement("div");
    barRight.className = "bar-right";
    const refreshBtn = button("刷新进度", "refresh", "secondary");
    barRight.appendChild(refreshBtn);
    stageBar.append(barLeft, barRight);
    const timeline = document.createElement("section");
    timeline.className = "run-timeline";
    timeline.hidden = true;
    const roundNav = document.createElement("nav");
    roundNav.setAttribute("aria-label", "优化轮次与最终评测");
    const roundNote = document.createElement("p");
    roundNote.setAttribute("role", "status");
    timeline.append(roundNav, roundNote);

    const engine = document.createElement("div");
    engine.className = "engine";
    const engineOrb = document.createElement("div");
    engineOrb.className = "engine-orb";
    const ringCanvas = document.createElement("canvas");
    ringCanvas.className = "ring";
    ringCanvas.setAttribute("aria-hidden", "true");
    const core = document.createElement("div");
    core.className = "core";
    const inspectRun = button("查看运行进度", null, "inspect-run");
    inspectRun.setAttribute("aria-haspopup", "dialog");
    inspectRun.hidden = true;
    engineOrb.append(ringCanvas, core, inspectRun);

    const monitor = document.createElement("dialog");
    monitor.className = "case-guide run-monitor";
    monitor.setAttribute("aria-labelledby", "monitorTitle");
    const monitorTitle = document.createElement("h2");
    monitorTitle.id = "monitorTitle";
    const summaryLine = document.createElement("p");
    const warning = document.createElement("p");
    warning.className = "monitor-warning";
    const stageList = document.createElement("ul");
    const eventTitle = document.createElement("strong");
    eventTitle.textContent = "最近事件";
    const eventList = document.createElement("ol");
    const monitorActions = document.createElement("div");
    const dismiss = button("关闭");
    const update = button("刷新进度");
    dismiss.onclick = () => monitor.close();
    update.onclick = () => onAction("monitor-refresh");
    monitorActions.append(dismiss, update);
    const facts = document.createElement("dl");
    facts.className = "orbit-facts";
    const evidence = document.createElement("section");
    evidence.className = "stage-evidence";
    monitor.append(
      monitorTitle,
      summaryLine,
      warning,
      evidence,
      facts,
      stageList,
      eventTitle,
      eventList,
      monitorActions,
    );
    let focusKey = "";
    function inspect(key = "") {
      focusKey = key;
      renderMonitor(currentModel, currentModel.monitor);
      if (!monitor.open) monitor.showModal();
      onAction("monitor-refresh");
    }
    inspectRun.onclick = () => inspect();
    monitor.addEventListener("close", () => {
      if (!monitor.open) focusKey = "";
    });

    const evolutionSteps = [
      ["select", "选择版本"],
      ["rollout", "执行采样"],
      ["diagnose", "诊断归因"],
      ["optimize", "生成候选"],
      ["filter", "候选筛选"],
      ["gate", "验证准入"],
    ];
    const evolutionSockets = [
      ["编排策略", "swarm", [0]],
      ["评测基准", "lab", [1, 5]],
      ["修改范围", "sliders", [3, 4]],
      ["优化执行器", "versions", [2, 3]],
    ];
    const graph = document.createElement("div");
    graph.className = "orbit-graph";
    const wires = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    wires.setAttribute("viewBox", "0 0 100 100");
    wires.setAttribute("aria-hidden", "true");
    engineOrb.append(graph);
    const links = document.createElement("div");
    links.className = "orbit-links";
    engine.append(links);
    const evaluationSockets = [
      ["评测模式", "swarm", [0]],
      ["评测基准", "lab", [0, 1]],
      ["用量统计", "sliders", [2]],
      ["评测版本", "versions", [1]],
    ];
    let sockets;
    let stepDefs = [];
    let nodes = [];
    let cards = [];

    function configureOrbit(model, evaluationOnly) {
      const layout = evaluationOnly ? evaluationSockets : evolutionSockets;
      if (layout === sockets) return;
      sockets = layout;
      stepDefs = evaluationOnly ? model.stages.map(({ stage, label }) => [stage, label]) : evolutionSteps;
      focusKey = "";
      graph.replaceChildren(wires);
      wires.replaceChildren();
      links.replaceChildren();
      nodes = stepDefs.map(([key, label], i) => {
        const node = document.createElement("button");
        node.type = "button";
        node.className = "orbit-step";
        node.dataset.stage = key;
        node.setAttribute("aria-haspopup", "dialog");
        const x = 50 + Math.sin((i * 2 * Math.PI) / stepDefs.length) * 43;
        const y = 50 - Math.cos((i * 2 * Math.PI) / stepDefs.length) * 43;
        node.style.left = `${x}%`;
        node.style.top = `${y}%`;
        const state = document.createElement("small");
        node.append(document.createTextNode(label), state);
        node.onclick = () => inspect(key);
        graph.append(node);
        return { node, state, x, y };
      });
      cards = sockets.map(([label, icon, indices], i) => {
        const card = document.createElement("button");
        card.type = "button";
        card.className = "orbit-port";
        card.setAttribute("aria-haspopup", "dialog");
        const value = document.createElement("strong");
        card.append(iconSvg(icon), document.createTextNode(label), value);
        card.onclick = () => inspect(label);
        links.append(card);
        const paths = indices.map((index) => {
          const path = document.createElementNS(wires.namespaceURI, "path");
          const { x, y } = nodes[index];
          const start = i % 2 ? 106 : -6;
          const top = i < 2 ? 19 : 81;
          const bend = i % 2 ? 98 : 2;
          path.setAttribute("d", `M${start} ${top} C${bend} ${top} ${bend} ${y} ${x} ${y}`);
          wires.append(path);
          return path;
        });
        return { card, value, paths };
      });
    }

    function renderTimeline(history) {
      timeline.hidden = !history?.tabs.length;
      if (timeline.hidden) return;
      const { tabs, key, liveKey, historical, round, notice, executionNote } = history;
      const signature = JSON.stringify([tabs, key]);
      if (roundNav.dataset.signature !== signature) {
        roundNav.dataset.signature = signature;
        roundNav.replaceChildren(
          ...tabs.map((tab) => {
            const item = button(tab.label);
            const state = document.createElement("small");
            state.textContent = tab.status;
            item.append(state);
            item.setAttribute("aria-label", tab.label + "，" + tab.status);
            item.setAttribute("aria-pressed", String(!tab.inherited && tab.key === key));
            item.disabled = !!tab.inherited;
            if (tab.inherited) item.title = "来自检查点，本实验没有该轮独立调用记录";
            item.dataset.tone = tab.failed ? "bad" : tab.status === "已晋级" ? "ok" : "";
            item.onclick = () =>
              sockets === evaluationSockets
                ? inspect("evaluate")
                : onAction("round", tab.key === liveKey ? null : tab.key);
            return item;
          }),
        );
        const selected = roundNav.querySelector('[aria-pressed="true"]');
        if (selected) roundNav.scrollLeft = selected.offsetLeft - (roundNav.clientWidth - selected.offsetWidth) / 2;
      }
      const context = historical
        ? `正在回看第 ${key} 轮，运行状态和控制按钮仍对应当前实验。`
        : key === "test" && round
          ? `下方节点显示第 ${round.round} 轮。`
          : "";
      roundNote.textContent = [historical ? "" : notice, historical ? "" : executionNote, context]
        .filter(Boolean)
        .join(" ");
      roundNote.hidden = !roundNote.textContent;
      roundNote.classList.toggle(
        "has-issue",
        !historical && (!!executionNote || tabs.some((t) => t.failed && t.key === round?.round)),
      );
    }

    function renderOrbit(model) {
      const orbit = model.monitor?.orbit;
      const show = Boolean(model.runName && orbit?.enabled);
      engine.classList.toggle("has-orbit", show);
      graph.hidden = !show;
      links.hidden = !show;
      renderTimeline(show ? orbit.history : null);
      if (!show) return;
      const plan = model.summary || {};
      configureOrbit(model, orbit.evaluationOnly);
      const values = orbit.evaluationOnly
        ? ["仅评测", plan.dataset, orbit.tokens, orbit.snapshot]
        : [orbit.method || plan.method, plan.dataset, plan.scope, plan.worker];
      const tones = stepDefs.map(([key, label], i) => {
        const step = model.stages.find((item) => item.stage === key);
        const { node, state } = nodes[i];
        const tone = step?.tone || "";
        node.dataset.tone = tone;
        state.textContent =
          step?.caption ||
          (step?.activity ? step.activity + "中" : "") ||
          { active: "▶ 执行中", done: "✓ 已完成", failed: "! 失败" }[tone] ||
          (step ? (step.status === "由编排处理" ? "编排处理" : "暂无调用") : "未配置");
        node.title = [label, step?.operator, step?.status].filter(Boolean).join(" · ");
        return tone;
      });
      cards.forEach(({ card, value, paths }, i) => {
        value.textContent = values[i] || (model.monitor ? "暂无记录" : "读取中");
        card.title = `${sockets[i][0]}：${value.textContent}`;
        const active = sockets[i][2].map((index, j) => {
          const live = tones[index] === "active";
          paths[j].classList.toggle("live", live);
          return live;
        });
        card.classList.toggle("live", active.includes(true));
      });
    }

    function monitorRows(list, rows) {
      list.replaceChildren(
        ...rows.map((text) => {
          const li = document.createElement("li");
          li.textContent = text;
          return li;
        }),
      );
    }

    function renderEvidence(issue, run, round) {
      evidence.hidden = !issue;
      const signature = JSON.stringify([run, round, focusKey, issue?.reason, issue?.calls.map((c) => c.call_id)]);
      if (signature === evidence.dataset.signature) return;
      evidence.dataset.signature = signature;
      evidence.replaceChildren();
      if (!issue) return;
      if (issue.reason) {
        const raw = document.createElement("details");
        const title = document.createElement("summary");
        title.textContent = "查看原始错误";
        const text = document.createElement("pre");
        text.textContent = issue.reason;
        raw.append(title, text);
        evidence.append(raw);
      }
      for (const call of issue.calls) {
        const actions = document.createElement("div");
        const output = document.createElement("pre");
        const next = button("下一段");
        output.hidden = true;
        next.hidden = true;
        let request = 0;
        async function load(part, offset = 0) {
          const token = ++request;
          next.hidden = true;
          output.hidden = false;
          output.textContent = "读取中…";
          try {
            const page = await onAction("record", { callId: call.call_id, part, offset });
            if (token !== request || !output.isConnected) return;
            output.textContent = page?.text || "暂无记录";
            next.hidden = !page?.has_more;
            next.onclick = () => load(part, page.next_offset);
          } catch (error) {
            if (token === request) output.textContent = error.message;
          }
        }
        if (issue.calls.length > 1) actions.append(call.call_id);
        for (const [part, label] of [
          ["input", "算子输入"],
          ["result", "结果归档"],
          ["logs", "Agent 日志"],
        ]) {
          const action = button(label);
          action.onclick = () => load(part);
          actions.append(action);
        }
        evidence.append(actions, output, next);
      }
    }

    function renderMonitor(model, data) {
      if (monitor.open && monitor.dataset.run !== model.runName) monitor.close();
      inspectRun.hidden = !model.runName;
      if (!model.runName) return;
      monitor.dataset.run = model.runName;
      inspectRun.querySelector(".btn-text").textContent = model.canStop ? "监看进度" : "查看记录";
      update.disabled = model.controlBusy || model.disabled;
      const panel = data?.orbit?.panels[focusKey];
      renderEvidence(panel?.issue, model.runName, data?.orbit?.history?.key);
      facts.hidden = !panel;
      facts.replaceChildren();
      if (panel) {
        const step = model.stages.find((item) => item.stage === focusKey);
        const label = stepDefs.find(([key]) => key === focusKey)?.[1];
        monitorTitle.textContent = (label || focusKey) + (panel.issue ? " · " + step.caption : "");
        summaryLine.textContent = panel.issue?.text || panel.intro;
        warning.textContent = model.notice || (step?.tone === "failed" && data?.reason) || "";
        warning.hidden = !warning.textContent;
        const fields = [...panel.fields];
        if (panel.issue) fields.unshift(["影响范围", panel.issue.impact], ["处理建议", panel.issue.advice]);
        if (label) fields.push(["阶段状态", step?.status || "未配置"]);
        if (step?.operator) fields.push(["算子", step.operator]);
        for (const [name, value] of fields) {
          const term = document.createElement("dt");
          const definition = document.createElement("dd");
          term.textContent = name;
          definition.textContent = value === "" || value == null ? "暂无记录" : value;
          facts.append(term, definition);
        }
        for (const { label, value, total } of panel.progress || []) {
          const term = document.createElement("dt");
          const row = document.createElement("dd");
          const bar = document.createElement("progress");
          bar.setAttribute("aria-label", label);
          bar.max = total;
          bar.value = value;
          term.textContent = label;
          row.append(`${value} / ${total} 题`, bar);
          facts.append(term, row);
        }
        stageList.hidden = true;
        stageList.replaceChildren();
        eventTitle.textContent = panel.heading;
        const rows = [...(data.orbit.byStage[focusKey] || []), ...panel.records];
        monitorRows(eventList, rows.length ? rows : [label ? "本阶段暂无执行记录" : "暂无相关记录"]);
        return;
      }
      monitorTitle.textContent = `${model.runStatus} · ${model.summary?.dataset || model.runName}`;
      summaryLine.textContent = [
        model.stage,
        ...model.metrics.map((m) => `${m.label} ${m.value}`),
        data?.updated && `记录更新 ${data.updated}`,
        model.canStop && "自动刷新中",
      ]
        .filter(Boolean)
        .join(" · ");
      warning.textContent = [model.notice, data?.reason].filter(Boolean).join(" · ");
      warning.hidden = !warning.textContent;
      monitorRows(
        stageList,
        model.stages.map((step) => [step.label, step.operator, step.status].filter(Boolean).join(" · ")),
      );
      stageList.hidden = !model.stages.length;
      eventTitle.textContent = "最近事件";
      monitorRows(eventList, data?.events.length ? data.events : [data ? "暂无执行事件" : "正在读取运行记录…"]);
    }

    const enginePorts = document.createElement("div");
    enginePorts.className = "engine-ports";
    const portDefs = [
      { icon: "swarm", roleKey: "target", roleTitle: "Target" },
      { icon: "lab", roleKey: "", roleTitle: "Benchmark" },
      { icon: "sliders", roleKey: "", roleTitle: "Scope" },
      { icon: "versions", roleKey: "worker", roleTitle: "Worker" },
    ];
    const ports = portDefs.map(({ icon, roleKey, roleTitle }) => {
      const port = document.createElement(roleKey ? "button" : "div");
      if (roleKey) {
        port.type = "button";
        port.className = "port port-role";
        port.dataset.role = roleKey;
      } else {
        port.className = "port";
      }
      const head = document.createElement("span");
      head.className = "port-head";
      const label = document.createElement("span");
      label.className = "port-label";
      const editTag = document.createElement("span");
      editTag.className = "port-edit-tag";
      editTag.hidden = true;
      editTag.append(iconSvg("edit"), document.createTextNode("调整"));
      head.append(label, editTag);
      const value = document.createElement("strong");
      const meta = document.createElement("span");
      meta.className = "port-meta";
      meta.hidden = true;
      port.append(iconSvg(icon), head, value, meta);
      if (roleKey) {
        port.addEventListener("click", () => {
          if (canEditRole(currentModel, roleKey)) {
            openRoleModal(roleKey, port);
          }
        });
      }
      enginePorts.append(port);
      return { port, label, editTag, value, meta, roleKey, roleTitle };
    });
    engine.append(engineOrb, enginePorts);

    function canEditRole(model, roleKey) {
      if (!roleKey || model.home || model.disabled || model.busy) return false;
      if (model.status !== "review") return false;
      return Boolean(model.roles?.[roleKey]?.editable);
    }

    function renderPorts(model) {
      const plan = model.summary;
      const targetRole = model.roles?.target || null;
      const workerRole = model.roles?.worker || null;
      const bindings = [
        ["Target", plan?.target || plan?.backend || plan?.optimization_object || targetRole?.backend],
        ["Benchmark", plan?.dataset],
        ["Scope", plan?.scope],
        ["Worker", plan?.worker || workerRole?.backend],
      ];
      let visibleCount = 0;
      ports.forEach(({ port, label, editTag, value, meta, roleKey, roleTitle }, i) => {
        const roleObj = roleKey ? model.roles?.[roleKey] || null : null;
        const hasContent = Boolean(bindings[i][1]) || Boolean(roleObj);
        port.hidden = !model.home && !hasContent;
        if (!port.hidden) visibleCount += 1;

        label.textContent = model.home ? ["评估", "分析", "验证", "优化"][i] : bindings[i][0];
        if (!model.home && roleKey && roleObj?.backend) {
          value.textContent = backendDisplayLabel(roleObj.backend, roleObj, model.harnesses);
        } else {
          value.textContent = model.home ? "" : bindings[i][1] || "";
        }

        if (roleKey) {
          const editable = canEditRole(model, roleKey);
          const lockedInReview = !model.home && model.status === "review" && Boolean(roleObj) && !roleObj.editable;
          const roleBackendMissing = Boolean(
            !model.home &&
              model.status === "review" &&
              editable &&
              model.hasHarnessesMode &&
              roleObj?.backend &&
              !isHarnessReadyForRole(model.harnesses, roleObj.backend, roleKey),
          );
          port.disabled = !editable;
          port.classList.toggle("is-editable", editable);
          port.classList.toggle("is-locked-role", lockedInReview);
          port.classList.toggle("is-unavailable-role", roleBackendMissing);
          editTag.hidden = !editable;

          const metaText =
            !model.home && roleObj
              ? lockedInReview && roleObj.reason
                ? roleObj.reason
                : roleBackendMissing
                  ? `不可用（${harnessUnavailableReason(model.harnesses, roleObj.backend, roleKey)}）`
                  : formatRolePortMeta(roleObj, model.profiles, model.harnesses)
              : "";
          meta.hidden = !metaText;
          meta.textContent = metaText;
          meta.dataset.tone = (lockedInReview && roleObj?.reason) || roleBackendMissing ? "warn" : "normal";

          if (editable) {
            port.setAttribute("aria-label", `调整 ${roleTitle} 覆盖设置`);
            port.title = [value.textContent, metaText, roleObj?.reason, "点击调整本次实验覆盖"]
              .filter(Boolean)
              .join(" · ");
          } else if (lockedInReview && roleObj?.reason) {
            port.setAttribute("aria-label", `${roleTitle}（不可修改：${roleObj.reason}）`);
            port.title = [value.textContent, roleObj.reason].filter(Boolean).join(" · ");
          } else {
            port.removeAttribute("aria-label");
            port.title = [value.textContent, metaText].filter(Boolean).join(" · ");
          }
        } else {
          editTag.hidden = true;
          meta.hidden = true;
          port.title = value.textContent;
        }
      });
      enginePorts.hidden = !model.home && visibleCount === 0;
    }

    const heroTitle = document.createElement("h1");
    heroTitle.className = "home-only";
    heroTitle.textContent = "今天，你想让什么变得更好？";

    const stageStack = document.createElement("div");
    stageStack.className = "stage-stack task-only";

    const noticeBanner = document.createElement("div");
    noticeBanner.className = "notice-banner";
    noticeBanner.setAttribute("role", "status");
    noticeBanner.setAttribute("aria-live", "polite");
    noticeBanner.hidden = true;
    const noticeText = document.createElement("span");
    noticeText.className = "notice-text";
    const noticeActionBtn = button("前往接入 Harness", "", "notice-action");
    noticeActionBtn.hidden = true;
    noticeActionBtn.addEventListener("click", () => {
      onAction("connect-harness", textarea.value);
    });
    noticeBanner.append(noticeText, noticeActionBtn);

    // Review Card
    const reviewCard = document.createElement("section");
    reviewCard.className = "stage-card review-card";
    reviewCard.setAttribute("aria-label", "完整实验方案审查");
    reviewCard.hidden = true;

    const reviewHead = document.createElement("div");
    reviewHead.className = "card-head";
    const reviewTitle = document.createElement("h2");
    reviewTitle.textContent = "实验方案审查";
    const reviewSub = document.createElement("span");
    reviewSub.className = "card-sub";
    reviewSub.textContent = "请完整核对配置、数据划分与预算上限后再启动";
    reviewHead.append(reviewTitle, reviewSub);

    const summaryList = document.createElement("dl");
    summaryList.className = "summary-grid";

    const yamlDetails = document.createElement("details");
    yamlDetails.className = "yaml-details";
    const yamlSummary = document.createElement("summary");
    yamlSummary.textContent = "展开查看完整配置 YAML";
    const yamlPre = document.createElement("pre");
    yamlPre.className = "yaml-code";
    yamlDetails.append(yamlSummary, yamlPre);

    const reviewActions = document.createElement("div");
    reviewActions.className = "actions";
    const reviewNote = document.createElement("span");
    reviewNote.className = "actions-note";
    reviewNote.textContent = "如需调整，可在左侧对话输入修改意见。";
    const startBtn = button("确认调用真实模型并运行", "play", "primary");
    const undoBtn = button("撤回上一版本", "", "ghost");
    undoBtn.addEventListener("click", () => onAction("undo"));
    reviewActions.append(reviewNote, undoBtn, startBtn);
    reviewCard.append(reviewHead, summaryList, yamlDetails, reviewActions);

    // Run Progress Card
    const runCard = document.createElement("section");
    runCard.className = "stage-card run-card";
    runCard.setAttribute("aria-label", "真实实验运行状态");
    runCard.hidden = true;

    const runHead = document.createElement("div");
    runHead.className = "card-head";
    const runNameEl = document.createElement("span");
    runNameEl.className = "run-tag";
    const runStatusEl = document.createElement("span");
    runStatusEl.className = "status-pill";
    runHead.append(runNameEl, runStatusEl);

    const runStageLine = document.createElement("p");
    runStageLine.className = "run-stage-line";

    const statsGrid = document.createElement("div");
    statsGrid.className = "stats-grid";
    const emptyMetrics = document.createElement("p");
    emptyMetrics.className = "empty-metrics";
    emptyMetrics.textContent = "等待同步实验阶段与指标…";

    const recent = document.createElement("section");
    recent.className = "run-recent";
    const recentTitle = document.createElement("strong");
    recentTitle.textContent = "最近事件";
    const updated = document.createElement("small");
    const moreEvents = button("查看记录", "", "secondary");
    moreEvents.onclick = () => inspect();
    const recentList = document.createElement("ol");
    const failure = document.createElement("p");
    failure.className = "run-failure";
    recent.append(recentTitle, updated, moreEvents, recentList);

    const runActions = document.createElement("div");
    runActions.className = "actions";
    const stopBtn = button("停止运行", "stop", "danger-btn");
    const resumeBtn = button("恢复运行", "play", "secondary");
    runActions.append(stopBtn, resumeBtn);
    const pipeline = document.createElement("ol");
    pipeline.className = "pipeline";
    pipeline.setAttribute("aria-label", "实验阶段与调用情况");
    runCard.append(runHead, runStageLine, failure, pipeline, statsGrid, emptyMetrics, recent, runActions);

    // Non-review / non-run fallback actions
    const stateActions = document.createElement("div");
    stateActions.className = "state-actions";
    const fallbackRefreshBtn = button("刷新状态", "refresh", "secondary");
    const fallbackNewBtn = button("新对话", "plus", "secondary");
    stateActions.append(fallbackRefreshBtn, fallbackNewBtn);

    stageStack.append(noticeBanner, reviewCard, runCard, stateActions);
    stageSection.append(stageBar, timeline, engine, heroTitle, stageStack);

    // Conversation section
    const convSection = document.createElement("section");
    convSection.className = "conversation";
    convSection.setAttribute("aria-label", "Co-RSI 对话");

    const chatHead = document.createElement("div");
    chatHead.className = "chat-head task-only";
    const chatTitle = document.createElement("strong");
    chatTitle.textContent = "任务对话";
    const experimentTag = document.createElement("small");
    experimentTag.className = "conversation-experiment";
    const newBtn = button("新对话", "plus", "new-conversation");
    chatHead.append(chatTitle, experimentTag, newBtn);

    const messageLog = document.createElement("div");
    messageLog.className = "messages task-only";
    messageLog.setAttribute("role", "log");
    messageLog.setAttribute("aria-label", "对话记录");

    const pendingCard = document.createElement("section");
    pendingCard.className = "pending-continue-card task-only";
    pendingCard.setAttribute("aria-label", "待接入后继续的实验需求");
    pendingCard.hidden = true;
    const pendingHead = document.createElement("div");
    pendingHead.className = "pending-continue-head";
    const pendingBadge = document.createElement("span");
    pendingBadge.className = "pending-continue-badge";
    const pendingDismissBtn = button("", "close", "pending-dismiss");
    pendingDismissBtn.setAttribute("aria-label", "取消保留需求");
    pendingHead.append(pendingBadge, pendingDismissBtn);
    const pendingPrompt = document.createElement("p");
    pendingPrompt.className = "pending-continue-prompt";
    const pendingGuide = document.createElement("p");
    pendingGuide.className = "pending-continue-guide";
    pendingGuide.hidden = true;
    const pendingActions = document.createElement("div");
    pendingActions.className = "pending-continue-actions";
    const pendingPrimaryBtn = button("一键继续", "play", "primary pending-primary");
    const pendingEditBtn = button("填回编辑", "edit", "secondary pending-edit");
    pendingActions.append(pendingPrimaryBtn, pendingEditBtn);
    pendingCard.append(pendingHead, pendingPrompt, pendingGuide, pendingActions);

    const composerForm = document.createElement("form");
    composerForm.className = "composer";
    const textarea = document.createElement("textarea");
    textarea.rows = 2;
    textarea.maxLength = 6000;
    textarea.setAttribute("aria-label", "描述实验优化目标或修改意见");
    textarea.placeholder = "描述你的优化目标、评测基准与预算，或直接选择下方案例…";

    const plannerToggle = button("", "swarm", "planner-toggle");
    const plannerName = document.createElement("span");
    plannerToggle.append(plannerName, iconSvg("down", "planner-chevron"));
    plannerToggle.setAttribute("aria-expanded", "false");
    plannerToggle.setAttribute("aria-controls", "planner-options");
    const composerControls = document.createElement("div");
    composerControls.id = "planner-options";
    composerControls.className = "composer-controls";
    composerControls.hidden = true;
    const plannerHeading = document.createElement("strong");
    plannerHeading.textContent = "本次对话的规划助手";

    const runtimePicker = document.createElement("div");
    runtimePicker.className = "runtime-picker";
    runtimePicker.setAttribute("role", "group");
    runtimePicker.setAttribute("aria-label", "选择规划助手");

    const runtimeEmpty = document.createElement("p");
    runtimeEmpty.className = "runtime-empty";
    runtimeEmpty.textContent = "暂无已接入且就绪的规划助手";
    runtimeEmpty.hidden = true;

    const connectHarnessBtn = button("＋ 接入其他 Harness", "", "connect-harness");
    connectHarnessBtn.setAttribute("aria-label", "接入其他 Harness");
    connectHarnessBtn.hidden = true;

    const profileField = document.createElement("label");
    profileField.className = "profile-field";
    profileField.hidden = true;
    const profileLabel = document.createElement("span");
    profileLabel.className = "model-label";
    profileLabel.textContent = "模型连接";
    const profileSelect = document.createElement("select");
    profileSelect.className = "profile-select";
    profileSelect.setAttribute("aria-label", "本次对话模型连接");
    profileField.append(profileLabel, profileSelect);

    const modelField = document.createElement("label");
    modelField.className = "model-field";
    const modelLabel = document.createElement("span");
    modelLabel.className = "model-label";
    modelLabel.textContent = "模型";
    const modelInput = document.createElement("input");
    modelInput.type = "text";
    modelInput.className = "model-input";
    modelInput.spellcheck = false;
    modelInput.autocomplete = "off";
    modelInput.setAttribute("aria-label", "规划模型，留空沿用 Lab");
    modelInput.placeholder = "留空沿用 Lab";
    modelField.append(modelLabel, modelInput);

    const runtimeCliNote = document.createElement("span");
    runtimeCliNote.className = "runtime-cli-note";
    runtimeCliNote.textContent = "Codex 使用本地 CLI 配置";
    runtimeCliNote.hidden = true;

    const runtimeNote = document.createElement("p");
    runtimeNote.className = "runtime-note";
    runtimeNote.hidden = true;

    const switchChat = button("新建对话并切换", "plus", "switch-chat");
    composerControls.append(
      plannerHeading,
      runtimePicker,
      runtimeEmpty,
      connectHarnessBtn,
      profileField,
      modelField,
      runtimeCliNote,
      runtimeNote,
      switchChat,
    );

    const tools = document.createElement("div");
    tools.className = "tools";
    const settingsBtn = button("环境配置", "sliders", "composer-settings");
    settingsBtn.setAttribute("aria-label", "环境配置");
    const sendBtn = document.createElement("button");
    sendBtn.type = "submit";
    sendBtn.className = "send";
    sendBtn.setAttribute("aria-label", "发送");
    sendBtn.appendChild(iconSvg("arrow"));
    const cancelBtn = button("停止生成", "stop", "secondary cancel-reply");
    cancelBtn.addEventListener("click", () => onAction("cancel"));
    tools.append(plannerToggle, composerControls, settingsBtn, sendBtn, cancelBtn);
    composerForm.append(textarea, tools);

    const proposalCard = document.createElement("section");
    proposalCard.className = "pending-continue-card task-only";
    proposalCard.hidden = true;
    const proposalText = document.createElement("span");
    proposalText.className = "pending-continue-badge";
    proposalText.textContent = "Agent 提议 · 等待你确认，尚未执行";
    const proposalActions = document.createElement("div");
    proposalActions.className = "pending-continue-actions";
    const confirmProposal = button("核对操作", "check", "primary pending-primary");
    const dismissProposal = button("暂不执行", "close", "secondary pending-edit");
    const approvalSummary = document.createElement("div");
    approvalSummary.className = "approval-summary";
    const risk = document.createElement("label");
    const ack = document.createElement("input");
    ack.type = "checkbox";
    risk.className = "approval-risk";
    risk.append(ack, "我知悉将复用宿主机登录态计费，平台无法精确限制费用。");
    function proposalActionLabel(model) {
      const proposed = model?.proposal?.action;
      return proposed === "start" && model.canStart
        ? "启动实验"
        : proposed === "stop" && model.canStop
          ? "停止实验"
          : proposed === "resume" && model.canResume
            ? "恢复实验"
            : "";
    }

    function syncApprovalButtons(model) {
      const label = proposalActionLabel(model);
      const executing = model?.proposalResult?.status === "executing";
      const ackBlocked = !risk.hidden && !ack.checked;
      confirmProposal.hidden = !label;
      confirmProposal.disabled = !label || ackBlocked || executing;
      startBtn.disabled = !model?.canStart || ackBlocked || executing;
      return label;
    }

    ack.addEventListener("change", () => {
      syncApprovalButtons(currentModel);
    });
    confirmProposal.addEventListener("click", () =>
      onAction("proposal", { ...currentModel.proposal, ack: ack.checked }),
    );
    dismissProposal.addEventListener("click", () => onAction("dismiss-proposal", currentModel.proposal));
    proposalActions.append(confirmProposal, dismissProposal);
    proposalCard.append(proposalText, approvalSummary, risk, proposalActions);
    convSection.append(chatHead, messageLog, pendingCard, proposalCard, composerForm);

    const homeNotice = document.createElement("div");
    homeNotice.className = "home-notice home-only";
    homeNotice.setAttribute("role", "status");
    homeNotice.setAttribute("aria-live", "polite");
    homeNotice.hidden = true;

    // Workspace recommendations
    const caseShelf = document.createElement("section");
    caseShelf.className = "case-shelf home-only";
    caseShelf.setAttribute("aria-label", "典型案例与环境预检");

    let expanded = false;
    let caseKey;
    const more = document.createElement("button");
    more.className = "case-more home-only";
    caseShelf.id = "case-shelf";
    more.setAttribute("aria-controls", caseShelf.id);
    more.onclick = () => {
      expanded = !expanded;
      updateCases();
    };
    let recommendations = [];
    let casesDisabled = false;
    function createCard(item) {
      const artStyle = Object.hasOwn(CASE_ART, item.benchmark) ? CASE_ART[item.benchmark] : CASE_ART.generic;
      const card = document.createElement("button");
      card.type = "button";
      card.className = "case-card";
      card.dataset.tone = artStyle.tone || "blue";

      const art = svgEl("svg", { class: "case-art", viewBox: "0 0 80 56", "aria-hidden": "true" });
      for (const [tag, attrs] of artStyle.art) art.appendChild(svgEl(tag, attrs));

      const meta = document.createElement("span");
      meta.className = "case-meta";
      const metaText = document.createElement("span");
      metaText.textContent = item.meta;
      meta.append(iconSvg(artStyle.icon), metaText);

      const title = document.createElement("strong");
      title.textContent = item.title;

      const foot = document.createElement("span");
      foot.className = "case-foot";
      const strat = document.createElement("span");
      strat.textContent = item.strategy;
      const actionTag = document.createElement("span");
      actionTag.className = "case-status";
      strat.className = "case-strategy";
      const link = document.createElement("span");
      const verb = document.createTextNode("");
      link.append(verb, iconSvg("arrow"));
      foot.append(actionTag, link);

      card.append(art, meta, title, strat, foot);
      card.addEventListener("click", () => {
        if (!currentModel.disabled && !currentModel.busy) {
          flushModelInput();
          onAction("case", item.path);
        }
      });
      actionTag.textContent = item.label;
      actionTag.dataset.ready = String(!!item.ready);
      verb.textContent = item.ready ? "生成方案" : "配置指引";
      card.title = item.path;
      card.setAttribute("aria-label", [item.title, item.meta, item.strategy, item.label, verb.textContent].join("，"));
      return card;
    }

    function updateCases() {
      const visible = expanded ? recommendations : recommendations.slice(0, 3);
      const key = JSON.stringify(visible);
      if (key !== caseKey) {
        caseKey = key;
        caseShelf.replaceChildren(...visible.map(createCard));
      }
      for (const card of caseShelf.children) card.disabled = casesDisabled;
      caseShelf.hidden = !visible.length;
      more.hidden = recommendations.length <= 3;
      more.setAttribute("aria-expanded", String(expanded));
      more.textContent = expanded ? "收起案例" : `更多案例（${recommendations.length - 3}）`;
      more.setAttribute("aria-expanded", String(expanded));
    }

    const guide = document.createElement("dialog");
    guide.className = "case-guide";
    guide.setAttribute("aria-labelledby", "caseTitle");
    const guideTitle = document.createElement("h2");
    guideTitle.id = "caseTitle";
    const guideInfo = document.createElement("p");
    guideInfo.setAttribute("role", "status");
    const modePicker = document.createElement("select");
    modePicker.className = "role-select";
    modePicker.setAttribute("aria-label", "运行方式");
    modePicker.onchange = () => onAction("case-mode", modePicker.value);
    const planCase = document.createElement("button");
    planCase.textContent = "确认并生成方案";
    planCase.onclick = () => onAction("case-plan");
    const guideList = document.createElement("ul");
    const guideNotices = document.createElement("ul");
    guideNotices.className = "case-notices";
    guideNotices.hidden = true;
    const actions = document.createElement("div");
    const closeGuide = document.createElement("button");
    closeGuide.textContent = "关闭";
    closeGuide.onclick = () => guide.close();
    const configure = document.createElement("button");
    configure.onclick = () => {
      guide.close();
      onAction(configure.dataset.action);
    };
    const retry = document.createElement("button");
    retry.onclick = () => onAction("case-refresh");
    const setupBox = document.createElement("div");
    setupBox.className = "case-setup-command";
    setupBox.hidden = true;
    const setupCode = document.createElement("code");
    const copySetup = document.createElement("button");
    copySetup.type = "button";
    copySetup.textContent = "复制命令";
    copySetup.onclick = async () => {
      const command = setupCode.textContent;
      if (!command) return;
      try {
        await navigator.clipboard.writeText(command);
        copySetup.textContent = "已复制";
        setTimeout(() => {
          copySetup.textContent = "复制命令";
        }, 1500);
      } catch {
        copySetup.textContent = "请手动复制";
      }
    };
    setupBox.append(setupCode, copySetup);
    actions.append(closeGuide, configure, retry, planCase);
    guide.append(guideTitle, modePicker, guideInfo, guideNotices, guideList, setupBox, actions);
    guide.addEventListener("close", () => onAction("case-close"));

    const caseEmpty = document.createElement("div");
    caseEmpty.className = "case-empty home-only";
    const emptyText = document.createElement("span");
    const reload = document.createElement("button");
    reload.textContent = "重新检查";
    reload.onclick = () => onAction("case-refresh");
    caseEmpty.append(emptyText, reload);
    main.append(stageSection, convSection, homeNotice, caseShelf, more, caseEmpty);

    const footer = document.createElement("footer");
    footer.className = "home-only";
    footer.textContent = "本地预检不验证模型连通性。点击案例先查看运行前检查，确认后再调用规划模型生成方案。";

    // Role override modal (Target / Worker in review state)
    const roleBackdrop = document.createElement("div");
    roleBackdrop.className = "role-modal-backdrop";
    roleBackdrop.hidden = true;

    const roleModal = document.createElement("div");
    roleModal.className = "role-modal";
    roleModal.setAttribute("role", "dialog");
    roleModal.setAttribute("aria-modal", "true");
    roleModal.setAttribute("aria-labelledby", "roleModalTitle");
    roleModal.tabIndex = -1;

    const roleModalHead = document.createElement("div");
    roleModalHead.className = "role-modal-head";
    const roleModalTitles = document.createElement("div");
    roleModalTitles.className = "role-modal-titles";
    const roleModalEyebrow = document.createElement("span");
    roleModalEyebrow.className = "role-modal-eyebrow";
    roleModalEyebrow.textContent = "本次实验覆盖";
    const roleModalTitle = document.createElement("h2");
    roleModalTitle.id = "roleModalTitle";
    roleModalTitles.append(roleModalEyebrow, roleModalTitle);
    const roleModalClose = button("", "close", "role-modal-close");
    roleModalClose.setAttribute("aria-label", "关闭");
    roleModalHead.append(roleModalTitles, roleModalClose);

    const roleCurrentBox = document.createElement("dl");
    roleCurrentBox.className = "role-current-grid";
    const roleCurrentItems = [
      ["实际后端", false],
      ["当前模型", true],
      ["连接来源", false],
    ].map(([labelText, mono]) => {
      const item = document.createElement("div");
      item.className = mono ? "role-current-item is-mono" : "role-current-item";
      const dt = document.createElement("dt");
      dt.textContent = labelText;
      const dd = document.createElement("dd");
      dd.textContent = "—";
      item.append(dt, dd);
      roleCurrentBox.append(item);
      return dd;
    });
    const [roleCurrentBackend, roleCurrentModel, roleCurrentSource] = roleCurrentItems;

    const roleAlert = document.createElement("div");
    roleAlert.className = "role-alert";
    roleAlert.setAttribute("role", "note");
    roleAlert.hidden = true;
    const roleAlertBody = document.createElement("div");
    roleAlertBody.className = "role-alert-body";
    const roleAlertText = document.createElement("span");
    const roleAlertAction = button("前往接入 Harness", "", "role-alert-action");
    roleAlertAction.hidden = true;
    roleAlertAction.addEventListener("click", () => {
      closeRoleModal(false);
      onAction("connect-harness", textarea.value);
    });
    roleAlertBody.append(roleAlertText, roleAlertAction);
    roleAlert.append(iconSvg("alert"), roleAlertBody);

    const roleForm = document.createElement("form");
    roleForm.className = "role-form";

    const roleBackendField = document.createElement("label");
    roleBackendField.className = "role-field";
    const roleBackendLabel = document.createElement("span");
    roleBackendLabel.className = "role-field-label";
    roleBackendLabel.textContent = "执行后端";
    const roleBackendSelect = document.createElement("select");
    roleBackendSelect.className = "role-select";
    const roleBackendStatic = document.createElement("span");
    roleBackendStatic.className = "role-static-val";
    roleBackendStatic.hidden = true;
    roleBackendField.append(roleBackendLabel, roleBackendSelect, roleBackendStatic);

    const roleProfileField = document.createElement("label");
    roleProfileField.className = "role-field";
    const roleProfileLabel = document.createElement("span");
    roleProfileLabel.className = "role-field-label";
    roleProfileLabel.textContent = "模型连接";
    const roleProfileSelect = document.createElement("select");
    roleProfileSelect.className = "role-select";
    roleProfileField.append(roleProfileLabel, roleProfileSelect);

    const roleCliNote = document.createElement("div");
    roleCliNote.className = "role-cli-note";
    roleCliNote.hidden = true;
    roleCliNote.textContent = "模型由 CLI 管理（Codex / WorkSwarm 使用本地 CLI 配置）";

    const roleModalFoot = document.createElement("div");
    roleModalFoot.className = "role-modal-foot";
    const roleModalNote = document.createElement("p");
    roleModalNote.className = "role-modal-note";
    roleModalNote.textContent = "应用仅提交方案修订，不会直接启动实验。";
    const roleModalActions = document.createElement("div");
    roleModalActions.className = "role-modal-actions";
    const roleCancelBtn = button("取消", "", "secondary");
    const roleConfirmBtn = document.createElement("button");
    roleConfirmBtn.type = "submit";
    roleConfirmBtn.className = "primary";
    roleConfirmBtn.textContent = "确认更改";
    roleModalActions.append(roleCancelBtn, roleConfirmBtn);
    roleModalFoot.append(roleModalNote, roleModalActions);

    roleForm.append(roleBackendField, roleProfileField, roleCliNote, roleModalFoot);
    roleModal.append(roleModalHead, roleCurrentBox, roleAlert, roleForm);
    roleBackdrop.append(roleModal);

    shell.append(sprite, main, footer, roleBackdrop, guide, monitor);
    // Avoid exposing unstyled controls and SVGs while the shadow stylesheet is in flight.
    shell.hidden = true;
    const loading = document.createElement("p");
    loading.setAttribute("role", "status");
    loading.textContent = "正在加载 Co-RSI Agent…";
    loading.style.textAlign = "center";
    const styleRetry = document.createElement("button");
    styleRetry.hidden = true;
    styleRetry.textContent = "样式加载失败，点击重试";
    styleRetry.addEventListener("click", () => {
      styleRetry.hidden = true;
      loading.hidden = false;
      stylesheet.href = "./agent-view.css?v=20261229-tables&retry=" + Date.now();
    });
    stylesheet.addEventListener("error", () => {
      loading.hidden = true;
      styleRetry.hidden = false;
    });

    const ring = createRingController(ringCanvas);
    stylesheet.addEventListener("load", () => {
      loading.hidden = true;
      shell.hidden = false;
      styleRetry.hidden = true;
      ring.resize();
    });
    shadow.append(stylesheet, loading, shell, styleRetry);

    let currentModel = {
      dark: false,
      disabled: false,
      busy: false,
      home: true,
      messages: [],
      draft: "",
      pendingContinue: null,
      harnessGuidance: null,
      status: "idle",
      notice: "",
      summary: null,
      preview: "",
      runName: "",
      runStatus: "",
      stage: "",
      metrics: [],
      stages: [],
      canStart: false,
      canStop: false,
      canResume: false,
      runtimes: [],
      runtime: "",
      staleRuntime: "",
      staleRuntimeLabel: "",
      staleReason: "",
      hasHarnessesMode: false,
      harnesses: null,
      plannerModel: "",
      defaultModel: "",
      defaultProfileId: "",
      defaultProfileSource: "",
      modelConfigRoles: {},
      runtimeLocked: false,
      profiles: [],
      plannerProfile: "",
      roles: { target: null, worker: null },
      events: [],
    };
    let collapsed = false;
    let renderedMessages = [];
    let renderedRuntimeKey = "";
    let renderedProfileKey = "";
    let runtimeChips = [];
    let lastEmittedModel = "";
    let modelComposing = false;
    let lastPreviewKey = "";
    let activeRoleKey = "";
    let roleTriggerEl = null;
    let roleDraftBackend = "";
    let roleDraftProfile = "";
    let destroyed = false;

    function autoResizeTextarea() {
      textarea.style.height = "auto";
      textarea.style.height = `${Math.min(160, Math.max(44, textarea.scrollHeight))}px`;
    }

    function emitModel(rawValue) {
      if (currentModel.canSwitch) return;
      const nextValue = String(rawValue ?? "").trim();
      if (nextValue === lastEmittedModel) return;
      lastEmittedModel = nextValue;
      onAction("model", nextValue);
    }

    function flushModelInput() {
      if (destroyed || plannerToggle.hidden || modelField.hidden || modelInput.disabled) return;
      modelComposing = false;
      emitModel(modelInput.value);
    }

    function submitComposer() {
      if (destroyed || currentModel.disabled || currentModel.busy) return;
      flushModelInput();
      const text = textarea.value.trim();
      if (!text) {
        textarea.focus();
        return;
      }
      const accepted = onAction("send", text);
      if (accepted !== false) {
        textarea.value = "";
        textarea.style.height = "";
      }
    }

    modelInput.addEventListener("compositionstart", () => {
      modelComposing = true;
    });
    modelInput.addEventListener("compositionend", () => {
      modelComposing = false;
      emitModel(modelInput.value);
    });
    modelInput.addEventListener("input", () => {
      if (!modelComposing) emitModel(modelInput.value);
    });
    modelInput.addEventListener("change", () => {
      modelComposing = false;
      if (currentModel.canSwitch) return onAction("switch-model", modelInput.value);
      emitModel(modelInput.value);
    });
    function setPlannerOpen(open, restoreFocus = false) {
      composerControls.hidden = !open;
      plannerToggle.setAttribute("aria-expanded", String(open));
      if (open) {
        const rect = plannerToggle.getBoundingClientRect();
        const below = rect.top < 300 && window.innerHeight - rect.bottom > rect.top;
        composerControls.classList.toggle("opens-below", below);
        const space = below ? window.innerHeight - rect.bottom : rect.top;
        composerControls.style.maxHeight = `${Math.max(120, space - 18)}px`;
      } else if (restoreFocus) {
        plannerToggle.focus();
      }
    }

    plannerToggle.addEventListener("click", () => setPlannerOpen(composerControls.hidden));
    connectHarnessBtn.addEventListener("click", () => {
      setPlannerOpen(false);
      onAction("connect-harness", textarea.value);
    });
    pendingPrimaryBtn.addEventListener("click", () => {
      if (destroyed || currentModel.busy) return;
      onAction("continue-pending");
    });
    pendingEditBtn.addEventListener("click", () => {
      if (destroyed || currentModel.busy) return;
      onAction("edit-pending");
      textarea.focus();
    });
    pendingDismissBtn.addEventListener("click", () => {
      if (destroyed || currentModel.busy) return;
      onAction("dismiss-pending");
    });
    switchChat.addEventListener("click", () => {
      onAction("new");
      plannerToggle.focus();
    });
    function dismissPlanner(event) {
      if (composerControls.hidden || composerControls.contains(event.target) || plannerToggle.contains(event.target))
        return;
      setPlannerOpen(false);
    }
    shadow.addEventListener("pointerdown", dismissPlanner, true);
    shadow.addEventListener("focusin", dismissPlanner);
    tools.addEventListener("keydown", (event) => {
      if (composerControls.hidden || event.isComposing) return;
      if (event.key === "Escape" || (event.key === "Enter" && event.target === modelInput)) {
        event.preventDefault();
        setPlannerOpen(false, true);
      }
    });

    profileSelect.addEventListener("change", () => {
      if (destroyed || currentModel.disabled || currentModel.busy || currentModel.runtimeLocked) {
        return;
      }
      onAction("planner-profile", profileSelect.value);
      setPlannerOpen(false, true);
    });

    function fillProfileOptions(selectEl, profiles, selectedId, defaultLabel, missingSuffix) {
      const options = [];
      const defOpt = document.createElement("option");
      defOpt.value = "";
      defOpt.textContent = defaultLabel;
      options.push(defOpt);
      for (const p of profiles) {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = formatProfileOption(p);
        options.push(opt);
      }
      if (selectedId && !profiles.some((p) => p.id === selectedId)) {
        const extra = document.createElement("option");
        extra.value = selectedId;
        extra.textContent = `${selectedId}${missingSuffix}`;
        options.push(extra);
      }
      selectEl.replaceChildren(...options);
      selectEl.value = selectedId;
    }

    function syncRoleModalFields(roleObj) {
      if (!roleObj) return;
      const harnesses = currentModel.hasHarnessesMode ? currentModel.harnesses : null;
      const roleLabel = activeRoleKey === "target" ? "Target（优化目标）" : "Worker（优化执行器）";
      roleModalTitle.textContent = `${roleLabel} · 模型与后端`;

      roleCurrentBackend.textContent = backendDisplayLabel(roleObj.backend, roleObj, harnesses);
      roleCurrentModel.textContent = isCliManagedBackend(roleObj.backend, roleObj)
        ? roleObj.model
          ? `${roleObj.model}（CLI 管理）`
          : "由 CLI 管理"
        : roleObj.model || "—";
      roleCurrentSource.textContent = roleObj.source || "—";

      const hasBackends = roleObj.backends.length > 0;
      const recipeBackends = roleObj.backends.map((b) => ({
        id: b.id,
        label: backendDisplayLabel(b.id, roleObj, harnesses),
        ready: !harnesses || isHarnessReadyForRole(harnesses, b.id, activeRoleKey),
      }));
      const availableBackends = recipeBackends.filter((b) => b.ready);
      let selectedBackendReady = true;

      roleBackendSelect.hidden = !hasBackends;
      roleBackendStatic.hidden = hasBackends;
      if (hasBackends) {
        if (!roleDraftBackend || !recipeBackends.some((b) => b.id === roleDraftBackend)) {
          roleDraftBackend = recipeBackends.some((b) => b.id === roleObj.backend)
            ? roleObj.backend
            : availableBackends[0]?.id || roleObj.backend || recipeBackends[0].id;
        }
        selectedBackendReady = availableBackends.some((b) => b.id === roleDraftBackend);
        const options = [];
        if (!selectedBackendReady && roleDraftBackend) {
          const staleOpt = document.createElement("option");
          staleOpt.value = roleDraftBackend;
          staleOpt.textContent = `${backendDisplayLabel(roleDraftBackend, roleObj, harnesses)}（当前选择 · 不可用）`;
          staleOpt.disabled = true;
          options.push(staleOpt);
        }
        for (const b of availableBackends) {
          const opt = document.createElement("option");
          opt.value = b.id;
          opt.textContent = b.label;
          options.push(opt);
        }
        roleBackendSelect.replaceChildren(...options);
        roleBackendSelect.value = roleDraftBackend;
        roleBackendSelect.disabled = availableBackends.length === 0;
      } else {
        selectedBackendReady =
          !harnesses || !roleObj.backend || isHarnessReadyForRole(harnesses, roleObj.backend, activeRoleKey);
        const staticLabel = backendDisplayLabel(roleObj.backend, roleObj, harnesses);
        roleBackendStatic.textContent = selectedBackendReady ? staticLabel : `${staticLabel}（不可用）`;
      }

      const filteredCount = harnesses ? recipeBackends.length - availableBackends.length : 0;
      let alertMessage = roleObj.reason || "";
      if (!selectedBackendReady && roleDraftBackend) {
        const reason = harnessUnavailableReason(harnesses, roleDraftBackend, activeRoleKey);
        const label = backendDisplayLabel(roleDraftBackend, roleObj, harnesses);
        alertMessage =
          availableBackends.length > 0
            ? `当前后端「${label}」不可用：${reason}。请改选其他可用后端，或前往接入后使用。`
            : `当前后端「${label}」不可用：${reason}，且暂无其他可用后端。请先前往接入。`;
      } else if (!alertMessage && filteredCount > 0) {
        alertMessage = "部分配方支持的后端尚未接入或未就绪，已从可选项中过滤。";
      }
      roleAlert.hidden = !alertMessage;
      roleAlertText.textContent = alertMessage;
      roleAlertAction.hidden = !(harnesses && (!selectedBackendReady || filteredCount > 0));

      const cliManaged = isCliManagedBackend(roleDraftBackend, roleObj);
      roleProfileField.hidden = cliManaged;
      roleCliNote.hidden = !cliManaged;
      if (!cliManaged) {
        const roleBindingProfile = currentModel.modelConfigRoles?.[activeRoleKey]?.profile || "";
        const draftHarnessProfile = harnesses ? harnessItemFor(harnesses, roleDraftBackend)?.profile || "" : "";
        const resolvedDefault = resolveDefaultRoleProfile(
          currentModel.profiles,
          roleBindingProfile,
          draftHarnessProfile,
          currentModel.defaultProfileId,
        );
        const defaultLabel = resolvedDefault ? `沿用默认 (${formatProfileOption(resolvedDefault)})` : "沿用默认";
        fillProfileOptions(roleProfileSelect, currentModel.profiles, roleDraftProfile, defaultLabel, " (当前覆盖)");
      }
      const canSubmit = canEditRole(currentModel, activeRoleKey) && Boolean(roleDraftBackend) && selectedBackendReady;
      roleConfirmBtn.disabled = !canSubmit;
    }

    function openRoleModal(roleKey, triggerEl) {
      const roleObj = currentModel.roles?.[roleKey];
      if (!roleObj || !canEditRole(currentModel, roleKey)) return;
      activeRoleKey = roleKey;
      roleTriggerEl = triggerEl || null;
      // Preserve the current backend on open without silently swapping unavailable choices.
      roleDraftBackend = roleObj.backend || roleObj.backends[0]?.id || "";
      roleDraftProfile = isCliManagedBackend(roleDraftBackend, roleObj) ? "" : roleObj.profile;
      syncRoleModalFields(roleObj);
      roleBackdrop.hidden = false;
      const focusTarget =
        !roleBackendSelect.hidden && !roleBackendSelect.disabled
          ? roleBackendSelect
          : !roleProfileSelect.hidden && !roleProfileSelect.disabled
            ? roleProfileSelect
            : roleCancelBtn;
      focusTarget.focus();
    }

    function closeRoleModal(restoreFocus = true) {
      if (roleBackdrop.hidden) return;
      const trigger = roleTriggerEl;
      activeRoleKey = "";
      roleTriggerEl = null;
      roleBackdrop.hidden = true;
      if (restoreFocus && trigger && !trigger.disabled && !trigger.hidden && trigger.isConnected) {
        trigger.focus();
      }
    }

    roleBackendSelect.addEventListener("change", () => {
      const roleObj = currentModel.roles?.[activeRoleKey];
      if (!roleObj) return;
      roleDraftBackend = roleBackendSelect.value;
      if (isCliManagedBackend(roleDraftBackend, roleObj)) {
        roleDraftProfile = "";
      } else if (!roleDraftProfile && roleObj.profile) {
        roleDraftProfile = roleObj.profile;
      }
      syncRoleModalFields(roleObj);
    });

    roleProfileSelect.addEventListener("change", () => {
      roleDraftProfile = roleProfileSelect.value;
    });

    roleModalClose.addEventListener("click", () => closeRoleModal(true));
    roleCancelBtn.addEventListener("click", () => closeRoleModal(true));
    roleBackdrop.addEventListener("click", (event) => {
      if (event.target === roleBackdrop) closeRoleModal(true);
    });

    roleModal.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        closeRoleModal(true);
        return;
      }
      if (event.key === "Tab") {
        const focusables = Array.from(
          roleModal.querySelectorAll("button, select, input, [tabindex]:not([tabindex='-1'])"),
        ).filter((el) => !el.disabled && !el.hidden && !el.closest("[hidden]"));
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = shadow.activeElement;
        if (event.shiftKey && (active === first || !roleModal.contains(active))) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && active === last) {
          event.preventDefault();
          first.focus();
        }
      }
    });

    roleForm.addEventListener("submit", (event) => {
      event.preventDefault();
      if (!activeRoleKey || !canEditRole(currentModel, activeRoleKey)) return;
      const roleObj = currentModel.roles?.[activeRoleKey];
      if (!roleObj) return;
      const outBackend = roleObj.backends.length > 0 ? roleBackendSelect.value : roleObj.backend;
      if (!outBackend) return;
      if (currentModel.hasHarnessesMode && !isHarnessReadyForRole(currentModel.harnesses, outBackend, activeRoleKey)) {
        return;
      }
      const outProfile = isCliManagedBackend(outBackend, roleObj) ? "" : roleProfileSelect.value;
      const targetRole = activeRoleKey;
      closeRoleModal(false);
      onAction("role", {
        role: targetRole,
        backend: outBackend,
        profile: outProfile,
      });
    });

    textarea.addEventListener("input", () => {
      autoResizeTextarea();
      onAction("draft", textarea.value);
    });
    textarea.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        submitComposer();
      }
    });
    composerForm.addEventListener("submit", (event) => {
      event.preventDefault();
      submitComposer();
    });

    newBtn.addEventListener("click", () => {
      if (currentModel.runName) onAction("discuss", { name: currentModel.runName });
      else onAction("new");
    });
    fallbackNewBtn.addEventListener("click", () => onAction("new"));
    settingsBtn.addEventListener("click", () => onAction("settings"));

    refreshBtn.addEventListener("click", () => onAction("refresh"));
    fallbackRefreshBtn.addEventListener("click", () => onAction("refresh"));
    startBtn.addEventListener("click", () => {
      if (currentModel.status === "review" && !currentModel.busy && !currentModel.disabled) {
        onAction("start", { ack: ack.checked });
      }
    });
    stopBtn.addEventListener("click", () => {
      if (currentModel.canStop && !currentModel.controlBusy && !currentModel.disabled) {
        onAction("stop");
      }
    });
    resumeBtn.addEventListener("click", () => {
      if (currentModel.canResume && !currentModel.controlBusy && !currentModel.disabled) {
        onAction("resume");
      }
    });
    panelToggleBtn.addEventListener("click", () => {
      collapsed = !collapsed;
      shell.classList.toggle("is-collapsed", collapsed);
      panelToggleBtn.setAttribute("aria-pressed", String(!collapsed));
      ring.resize();
      if (!collapsed) messageLog.scrollTop = messageLog.scrollHeight;
    });

    function summarizeSteps(steps, streaming) {
      if (!steps.length) return "";
      if (streaming) {
        const running = steps.findLast((item) => item.status === "running");
        return running ? `正在处理 · ${steps.length} 步` : `执行中 · ${steps.length} 步`;
      }
      const skillStep = steps.find((item) => item.kind === "skill" || item.label.includes("技能"));
      if (steps.length === 1) return steps[0].label;
      if (skillStep) return `${skillStep.label} 等 ${steps.length} 步`;
      return `已完成 ${steps.length} 步`;
    }

    function normalizeMsgSteps(msg) {
      if (!Array.isArray(msg?.steps)) return [];
      return msg.steps
        .filter((item) => item && typeof item === "object" && item.label)
        .map((item) => ({
          id: String(item.id || ""),
          kind: String(item.kind || "tool"),
          label: String(item.label),
          status: String(item.status || "done"),
        }));
    }

    function createMessageNode(msg) {
      const el = document.createElement("div");
      if (msg.role === "harness_switched") {
        el.className = "handoff-note";
        el.textContent = msg.text;
        return { el, user: false, handoff: true, text: msg.text };
      }
      if (msg.user) {
        el.className = "message user";
        el.appendChild(document.createTextNode(String(msg.text ?? "")));
        return {
          el,
          user: true,
          text: String(msg.text ?? ""),
          stepsKey: "",
          reasoning: "",
          streaming: false,
          statusHint: "",
        };
      }
      el.className = "message assistant";
      el.appendChild(iconSvg("mark", "logo"));

      const traceDetails = document.createElement("details");
      traceDetails.className = "msg-trace";
      traceDetails.hidden = true;
      const traceSummary = document.createElement("summary");
      traceSummary.className = "msg-trace-summary";
      const traceDot = document.createElement("span");
      traceDot.className = "msg-trace-dot";
      traceDot.setAttribute("aria-hidden", "true");
      const traceLabel = document.createElement("span");
      traceLabel.className = "msg-trace-label";
      const traceChevron = iconSvg("down", "msg-trace-chevron");
      traceSummary.append(traceDot, traceLabel, traceChevron);
      const traceList = document.createElement("ul");
      traceList.className = "msg-trace-list";
      traceDetails.append(traceSummary, traceList);

      const thinkingDetails = document.createElement("details");
      thinkingDetails.className = "msg-thinking";
      thinkingDetails.hidden = true;
      const thinkingSummary = document.createElement("summary");
      thinkingSummary.className = "msg-thinking-summary";
      const thinkingLabel = document.createElement("span");
      thinkingLabel.textContent = "思考过程";
      thinkingSummary.append(thinkingLabel, iconSvg("down", "msg-trace-chevron"));
      const thinkingBody = document.createElement("div");
      thinkingBody.className = "msg-thinking-body";
      thinkingDetails.append(thinkingSummary, thinkingBody);

      const bodyWrap = document.createElement("div");
      bodyWrap.className = "msg-body";
      const bodyText = document.createElement("div");
      const cursorEl = document.createElement("span");
      cursorEl.className = "stream-cursor";
      cursorEl.setAttribute("aria-hidden", "true");
      cursorEl.hidden = true;
      bodyWrap.append(bodyText, cursorEl);

      const hintWrap = document.createElement("div");
      hintWrap.className = "msg-status-hint";
      hintWrap.hidden = true;
      const hintDots = document.createElement("span");
      hintDots.className = "stream-dots";
      hintDots.setAttribute("aria-hidden", "true");
      const hintText = document.createElement("span");
      hintWrap.append(hintDots, hintText);

      el.append(traceDetails, thinkingDetails, bodyWrap, hintWrap);
      if (msg.highlight) {
        const item = msg.highlight;
        el.classList.add("run-highlight");
        if (item.failed) el.classList.add("is-anomaly");
        const link = button(
          item.failed && item.stage ? "查看失败详情" : item.key === "test" ? "查看评测记录" : "查看本轮",
        );
        link.onclick = () => {
          onAction("round", item.key === "test" ? null : item.key);
          if (item.stage) inspect(item.stage);
          else if (item.key === "test") inspect("评测基准");
          else timeline.scrollIntoView({ block: "nearest" });
        };
        el.append(link);
      }

      const record = {
        el,
        user: false,
        text: "",
        stepsKey: "",
        stepCount: 0,
        reasoning: "",
        streaming: false,
        statusHint: "",
        traceDetails,
        traceLabel,
        traceList,
        thinkingDetails,
        thinkingBody,
        bodyWrap,
        bodyText,
        cursorEl,
        hintWrap,
        hintText,
      };
      patchAssistantNode(record, msg, true);
      return record;
    }

    function patchAssistantNode(record, msg, isNew) {
      const streaming = Boolean(msg.streaming);
      const text = String(msg.text ?? "");
      const reasoning = String(msg.reasoning ?? "");
      const statusHint = String(msg.statusHint ?? "");
      const steps = normalizeMsgSteps(msg);
      const stepsKey = JSON.stringify(steps);
      const finishedJustNow = record.streaming && !streaming;

      record.el.dataset.streaming = streaming ? "true" : "false";

      if (stepsKey !== record.stepsKey || streaming !== record.streaming) {
        record.traceDetails.hidden = steps.length === 0;
        record.traceDetails.classList.toggle("is-live", streaming && steps.some((s) => s.status === "running"));
        if (steps.length > 0) {
          record.traceLabel.textContent = summarizeSteps(steps, streaming);
          record.traceList.replaceChildren(
            ...steps.map((step) => {
              const li = document.createElement("li");
              li.className = "msg-trace-item";
              li.dataset.status = step.status;
              const marker = document.createElement("span");
              marker.className = "msg-step-marker";
              marker.setAttribute("aria-hidden", "true");
              const span = document.createElement("span");
              span.textContent = step.label;
              li.append(marker, span);
              return li;
            }),
          );
          if (isNew) {
            record.traceDetails.open = streaming;
          } else if (finishedJustNow) {
            record.traceDetails.open = false;
          } else if (record.stepCount === 0 && streaming) {
            record.traceDetails.open = true;
          }
        }
        record.stepsKey = stepsKey;
        record.stepCount = steps.length;
      }

      if (reasoning !== record.reasoning || streaming !== record.streaming) {
        record.thinkingDetails.hidden = !reasoning;
        if (reasoning) {
          record.thinkingBody.textContent = reasoning;
          if (isNew) {
            record.thinkingDetails.open = streaming && !text;
          } else if (finishedJustNow || (streaming && !record.text && text)) {
            record.thinkingDetails.open = false;
          } else if (!record.reasoning && streaming && !text) {
            record.thinkingDetails.open = true;
          }
          if (record.thinkingDetails.open) {
            record.thinkingBody.scrollTop = record.thinkingBody.scrollHeight;
          }
        }
        record.reasoning = reasoning;
      }

      if (text !== record.text || streaming !== record.streaming) {
        if (window.rsiAssistantStore?.renderMarkdown) window.rsiAssistantStore.renderMarkdown(record.bodyText, text);
        else record.bodyText.textContent = text;
        record.bodyWrap.hidden = !text && !streaming;
        record.cursorEl.hidden = !(streaming && Boolean(text));
        record.text = text;
      }

      if (statusHint !== record.statusHint || streaming !== record.streaming) {
        record.hintWrap.hidden = !(streaming && Boolean(statusHint));
        record.hintText.textContent = statusHint;
        record.statusHint = statusHint;
      }

      record.streaming = streaming;
    }

    function syncMessages(nextMessages) {
      const wasNearBottom = messageLog.scrollHeight - messageLog.clientHeight - messageLog.scrollTop <= 48;
      let prefixLen = 0;
      while (
        prefixLen < renderedMessages.length &&
        prefixLen < nextMessages.length &&
        renderedMessages[prefixLen].user === Boolean(nextMessages[prefixLen].user)
      ) {
        const prev = renderedMessages[prefixLen];
        const next = nextMessages[prefixLen];
        if (prev.user) {
          if (prev.text !== String(next.text ?? "")) break;
        } else if (
          prev.text !== String(next.text ?? "") &&
          !(prefixLen === nextMessages.length - 1 && (prev.streaming || Boolean(next.streaming)))
        ) {
          break;
        }
        prefixLen += 1;
      }

      if (prefixLen === renderedMessages.length && nextMessages.length >= renderedMessages.length) {
        if (prefixLen > 0 && !renderedMessages[prefixLen - 1].user && !renderedMessages[prefixLen - 1].handoff) {
          patchAssistantNode(renderedMessages[prefixLen - 1], nextMessages[prefixLen - 1], false);
        }
        for (let i = renderedMessages.length; i < nextMessages.length; i += 1) {
          const rec = createMessageNode(nextMessages[i]);
          renderedMessages.push(rec);
          messageLog.appendChild(rec.el);
        }
      } else {
        renderedMessages = nextMessages.map((msg) => createMessageNode(msg));
        messageLog.replaceChildren(...renderedMessages.map((rec) => rec.el));
      }

      if (wasNearBottom || prefixLen < nextMessages.length) {
        messageLog.scrollTop = messageLog.scrollHeight;
      }
    }

    function renderCore(model) {
      core.replaceChildren();
      if (model.home) {
        core.appendChild(iconSvg("mark", "logo"));
        return;
      }
      const eyebrow = document.createElement("span");
      eyebrow.className = "core-eyebrow";
      const title = document.createElement("span");
      title.className = "core-title";
      const sub = document.createElement("span");
      sub.className = "core-sub";

      if (model.runName && model.monitor?.orbit?.enabled) {
        const orbit = model.monitor.orbit;
        const active = stepDefs.filter(([key]) => model.stages.some((s) => s.stage === key && s.tone === "active"));
        const history = orbit.history;
        const tab = history.tabs.find((t) => t.key === history.key && !t.inherited);
        eyebrow.textContent = history.historical
          ? `第 ${history.key} 轮 · 回看`
          : history.testing
            ? "Target · 最终评测"
            : history.key === "test"
              ? "Target"
              : history.round?.round
                ? `Target · 第 ${history.round.round} 轮`
                : "Target";
        title.textContent = model.summary?.target || model.summary?.backend || "暂无记录";
        sub.textContent =
          history.testing && !history.historical && history.hasProgress
            ? `已评 ${history.audit.evaluated_questions ?? "—"}/${history.audit.question_count ?? "—"} 题`
            : history.historical
              ? tab?.status
              : active
                  .map(([key, label]) => model.stages.find((s) => s.stage === key)?.activity || label)
                  .join(" / ") ||
                (orbit.baseline
                  ? "初始验证"
                  : tab
                    ? (tab.key === "test" ? tab.label + " · " : "") + tab.status
                    : model.runStatus);
        if (history.testing && !history.historical && history.hasProgress && history.audit.question_count > 0) {
          const bar = document.createElement("progress");
          bar.setAttribute("aria-label", "最终评测进度");
          bar.max = history.audit.question_count;
          bar.value = history.audit.evaluated_questions || 0;
          sub.append(bar);
        } else if (history.complete && !history.historical && history.hasProgress && history.audit.question_count > 0) {
          const line = document.createElement("small");
          line.textContent = `已评 ${history.audit.evaluated_questions ?? "—"}/${history.audit.question_count} 题`;
          sub.append(line);
        } else if (orbit.progress && !history.testing) {
          const line = document.createElement("small");
          line.textContent = orbit.progress.replace(/^.*? · 已评 /, "已评 ");
          sub.append(line);
        }
      } else if (model.runName) {
        eyebrow.textContent = model.runStatus || "实验运行";
        title.textContent = model.summary?.dataset || model.runName;
        sub.textContent = model.stage || model.runName;
      } else if (model.status === "review") {
        eyebrow.textContent = "方案待确认";
        title.textContent = model.summary?.dataset || model.summary?.template || "已生成配置";
        sub.textContent = model.summary?.method ? String(model.summary.method).toUpperCase() : "请核对方案";
      } else if (model.status === "planning" || model.busy) {
        eyebrow.textContent = "Agent 规划中";
        title.textContent = "正在解析需求";
        sub.textContent = "请稍候或刷新状态";
      } else if (model.status === "clarify") {
        eyebrow.textContent = "需要补充";
        title.textContent = "请回答问题";
        sub.textContent = "在左侧对话继续";
      } else if (model.status === "failed") {
        eyebrow.textContent = "规划未完成";
        title.textContent = "请调整或重试";
        sub.textContent = "可修改描述或新建";
      } else {
        core.appendChild(iconSvg("mark", "logo"));
        return;
      }
      core.append(eyebrow, title, sub);
    }

    function renderComposerControls(model) {
      const hasRuntimes = model.runtimes.length > 0;
      const showPlanner =
        (!model.runName || model.discussion || model.canSwitch) && (model.hasHarnessesMode || hasRuntimes);
      const hasProfiles = model.profiles.length > 0;
      const isCodex = model.runtime && !["liteagent", "jiuwenswarm"].includes(model.runtime.toLowerCase());
      plannerToggle.hidden = !showPlanner;
      plannerToggle.disabled = model.disabled || model.busy;
      if (!showPlanner || plannerToggle.disabled) setPlannerOpen(false);
      if (!showPlanner) return;
      const activeRuntime = model.runtimes.find((item) => item.id === model.runtime);
      plannerName.textContent = activeRuntime?.label || (hasRuntimes ? "选择助手" : "未接入助手");
      const connection = model.profiles.find((item) => item.id === model.plannerProfile);
      const activeModel = !model.runtime
        ? ""
        : isCodex
          ? "本地 CLI"
          : model.plannerModel || connection?.model || model.defaultModel;
      plannerToggle.title = [
        plannerName.textContent,
        activeModel,
        model.runtimeLocked ? "新建对话可切换" : "切换规划助手与模型",
      ]
        .filter(Boolean)
        .join(" · ");
      plannerToggle.setAttribute("aria-label", `规划助手：${plannerName.textContent}，查看或切换`);
      switchChat.hidden = !model.runtimeLocked;
      runtimeEmpty.hidden = !(model.hasHarnessesMode && !model.runtimeLocked && !hasRuntimes);
      connectHarnessBtn.hidden = !model.hasHarnessesMode;
      connectHarnessBtn.disabled = model.disabled || model.busy;

      const nextKey = [
        model.hasHarnessesMode ? "1" : "0",
        model.runtimeLocked ? "1" : "0",
        ...model.runtimes.map((r) => r.id),
      ].join("\0");
      if (nextKey !== renderedRuntimeKey) {
        renderedRuntimeKey = nextKey;
        runtimeChips = model.runtimes.map(({ id }) => {
          const chip = button("", "", "runtime-chip");
          const textEl = document.createElement("span");
          const reason = document.createElement("small");
          chip.append(textEl, reason, iconSvg("check"));
          chip.addEventListener("click", () => {
            if (destroyed || chip.disabled) return;
            if (id !== currentModel.runtime) {
              flushModelInput();
              onAction("runtime", id);
            }
            setPlannerOpen(false, true);
          });
          return { chip, reason, textEl };
        });
        runtimePicker.replaceChildren(...runtimeChips.map(({ chip }) => chip));
      }
      runtimePicker.hidden = !hasRuntimes;
      model.runtimes.forEach((item, index) => {
        const { chip, reason, textEl } = runtimeChips[index];
        const active = item.id === model.runtime;
        textEl.textContent = item.label;
        reason.textContent = item.available ? "" : item.reason || "不可用";
        reason.hidden = item.available;
        chip.classList.toggle("is-active", active);
        chip.classList.toggle("is-unavailable", !item.available);
        chip.setAttribute("aria-pressed", String(active));
        chip.disabled = plannerToggle.disabled || model.runtimeLocked || !item.available;
      });
      if (model.runtimeLocked) {
        const unavailableLocked = Boolean(activeRuntime && !activeRuntime.available);
        runtimeNote.hidden = false;
        runtimeNote.textContent = unavailableLocked
          ? `原会话助手当前不可用（${activeRuntime.reason || "尚未接入"}），锁定会话不可切换。`
          : "已发送的对话沿用原助手和模型。";
        runtimeNote.dataset.tone = unavailableLocked ? "warn" : "locked";
      } else if (model.canSwitch) {
        runtimeNote.hidden = false;
        runtimeNote.textContent = "切换后会把方案、运行概况和最近三轮对话摘要交给新助手。";
        runtimeNote.dataset.tone = "locked";
      } else if (model.staleRuntimeLabel) {
        runtimeNote.hidden = false;
        runtimeNote.textContent = `原配置「${model.staleRuntimeLabel}」不可用（${model.staleReason || "尚未接入"}），请切换或前往接入。`;
        runtimeNote.dataset.tone = "warn";
      } else if (model.hasHarnessesMode && !hasRuntimes) {
        runtimeNote.hidden = false;
        runtimeNote.textContent = "请先接入支持规划的 Harness 后使用。";
        runtimeNote.dataset.tone = "warn";
      } else {
        runtimeNote.hidden = Boolean(activeRuntime?.available);
        runtimeNote.textContent = "请切换到可用的规划助手。";
        runtimeNote.dataset.tone = "warn";
      }

      const noRuntime = !model.runtime;
      profileField.hidden = noRuntime || isCodex || !hasProfiles;
      modelField.hidden = noRuntime || isCodex || hasProfiles;
      runtimeCliNote.hidden = noRuntime || !isCodex;

      if (!noRuntime && !isCodex && hasProfiles) {
        const defaultHint =
          !model.plannerProfile && model.plannerModel
            ? `沿用默认 (${model.plannerModel})`
            : model.defaultModel
              ? `沿用默认 (${model.defaultModel})`
              : "沿用默认";
        const nextProfileKey = [
          defaultHint,
          model.plannerProfile,
          ...model.profiles.map((p) => `${p.id}\0${p.name}\0${p.model}`),
        ].join("\n");
        if (nextProfileKey !== renderedProfileKey) {
          renderedProfileKey = nextProfileKey;
          fillProfileOptions(profileSelect, model.profiles, model.plannerProfile, defaultHint, " (已保存)");
        } else if (profileSelect.value !== model.plannerProfile) {
          profileSelect.value = model.plannerProfile;
        }
        profileSelect.disabled = model.disabled || model.runtimeLocked || model.busy;
        profileField.classList.toggle("is-locked", model.runtimeLocked);
        profileSelect.title = model.runtimeLocked ? "当前对话已锁定连接，新建对话可切换" : "选择本次对话使用的模型连接";
      } else if (!noRuntime && !isCodex) {
        modelInput.disabled = model.disabled || model.runtimeLocked || model.busy;
        modelInput.placeholder = model.defaultModel ? `沿用 Lab（${model.defaultModel}）` : "留空沿用 Lab";
        modelInput.title = model.defaultModel
          ? `留空表示沿用 Lab 默认模型：${model.defaultModel}`
          : "留空表示沿用 Lab 默认模型";
        if (shadow.activeElement !== modelInput && !modelComposing) {
          if (modelInput.value !== model.plannerModel) {
            modelInput.value = model.plannerModel;
          }
          lastEmittedModel = model.plannerModel;
        }
      }
    }

    function render(rawModel) {
      if (destroyed) return;
      const runtimes = Array.isArray(rawModel?.runtimes)
        ? rawModel.runtimes
            .filter((item) => item && typeof item === "object" && typeof item.id === "string" && item.id)
            .map((item) => ({
              id: item.id,
              label: typeof item.label === "string" && item.label ? item.label : item.id,
              available: item.available !== false,
              reason: typeof item.reason === "string" ? item.reason : "",
            }))
        : [];
      const model = {
        dark: Boolean(rawModel?.dark),
        disabled: Boolean(rawModel?.disabled),
        busy: Boolean(rawModel?.busy),
        controlBusy: Boolean(rawModel?.controlBusy),
        canCancel: Boolean(rawModel?.canCancel),
        home: Boolean(rawModel?.home),
        messages: Array.isArray(rawModel?.messages) ? rawModel.messages : [],
        draft: typeof rawModel?.draft === "string" ? rawModel.draft : "",
        pendingContinue:
          rawModel?.pendingContinue && typeof rawModel.pendingContinue === "object" ? rawModel.pendingContinue : null,
        harnessGuidance:
          rawModel?.harnessGuidance && typeof rawModel.harnessGuidance === "object" ? rawModel.harnessGuidance : null,
        status: typeof rawModel?.status === "string" && rawModel.status ? rawModel.status : "idle",
        notice: typeof rawModel?.notice === "string" ? rawModel.notice : "",
        summary: rawModel?.summary && typeof rawModel?.summary === "object" ? rawModel.summary : null,
        preview: rawModel?.status === "review" && typeof rawModel?.preview === "string" ? rawModel.preview : "",
        runName: typeof rawModel?.runName === "string" ? rawModel.runName : "",
        runStatus: typeof rawModel?.runStatus === "string" ? rawModel.runStatus : "",
        stage: typeof rawModel?.stage === "string" ? rawModel.stage : "",
        metrics: Array.isArray(rawModel?.metrics) ? rawModel.metrics : [],
        monitor: rawModel?.monitor,
        stages: Array.isArray(rawModel?.stages) ? rawModel.stages : [],
        proposal: rawModel?.proposal,
        proposalResult: rawModel?.proposalResult,
        canUndo: Boolean(rawModel?.canUndo),
        changedLines: rawModel?.changedLines || [],
        canChat: Boolean(rawModel?.canChat),
        discussion: Boolean(rawModel?.discussion),
        canStart: Boolean(rawModel?.canStart),
        canStop: Boolean(rawModel?.canStop),
        canResume: Boolean(rawModel?.canResume),
        runtimes,
        runtime: typeof rawModel?.runtime === "string" ? rawModel.runtime : "",
        staleRuntime: typeof rawModel?.staleRuntime === "string" ? rawModel.staleRuntime : "",
        staleRuntimeLabel: typeof rawModel?.staleRuntimeLabel === "string" ? rawModel.staleRuntimeLabel : "",
        staleReason: typeof rawModel?.staleReason === "string" ? rawModel.staleReason : "",
        hasHarnessesMode: Boolean(rawModel?.hasHarnessesMode),
        harnesses: rawModel?.harnesses && typeof rawModel.harnesses === "object" ? rawModel.harnesses : null,
        plannerModel: typeof rawModel?.plannerModel === "string" ? rawModel.plannerModel : "",
        defaultModel: typeof rawModel?.defaultModel === "string" ? rawModel.defaultModel : "",
        defaultProfileId: typeof rawModel?.defaultProfileId === "string" ? rawModel.defaultProfileId : "",
        defaultProfileSource: typeof rawModel?.defaultProfileSource === "string" ? rawModel.defaultProfileSource : "",
        modelConfigRoles:
          rawModel?.modelConfigRoles && typeof rawModel.modelConfigRoles === "object" ? rawModel.modelConfigRoles : {},
        runtimeLocked: Boolean(rawModel?.runtimeLocked),
        canSwitch: Boolean(rawModel?.canSwitch),
        profiles: normalizeProfiles(rawModel?.profiles),
        plannerProfile: typeof rawModel?.plannerProfile === "string" ? rawModel.plannerProfile : "",
        roles: {
          target: normalizeRole(rawModel?.roles?.target),
          worker: normalizeRole(rawModel?.roles?.worker),
        },
        events: Array.isArray(rawModel?.events)
          ? rawModel.events.map((item) => String(item ?? "").trim()).filter(Boolean)
          : [],
      };
      currentModel = model;

      if (activeRoleKey) {
        if (!canEditRole(model, activeRoleKey)) {
          closeRoleModal(false);
        } else {
          syncRoleModalFields(model.roles[activeRoleKey]);
        }
      }

      host.classList.toggle("dark", model.dark);
      shell.classList.toggle("dark", model.dark);
      shell.classList.toggle("is-home", model.home);
      shell.classList.toggle("is-working", !model.home);
      if (model.home && collapsed) {
        collapsed = false;
        shell.classList.remove("is-collapsed");
        panelToggleBtn.setAttribute("aria-pressed", "true");
      }

      const tools = model.home ? homeTools : barLeft;
      if (historyDrawer.toggle.parentNode !== tools) tools.prepend(historyDrawer.toggle);
      historyDrawer.update(rawModel.threadId, model.disabled || model.busy);
      newBtn.disabled = model.disabled || model.busy || rawModel.discussion;
      const createLabel = model.runName ? "另开对话" : "新对话";
      newBtn.querySelector(".btn-text").textContent = createLabel;
      newBtn.setAttribute("aria-label", createLabel);
      // Ring state
      const ringActive = model.status === "planning" || model.busy || (Boolean(model.runName) && model.canStop);
      const ringStatic = model.status === "failed" && !model.busy;
      ring.setState(model.dark, ringActive ? "active" : ringStatic ? "static" : "ambient");
      renderOrbit(model);
      renderCore(model);
      renderMonitor(model, rawModel.monitor);
      renderPorts(model);

      // Composer & cases
      composerForm.hidden = rawModel.externalProposal && model.status === "review";
      experimentTag.hidden = !model.runName;
      experimentTag.textContent = model.runName;
      experimentTag.title = model.runName;
      renderComposerControls(model);
      if (textarea.value !== model.draft) {
        if (shadow.activeElement !== textarea || !textarea.value || model.draft === "") {
          textarea.value = model.draft;
          autoResizeTextarea();
        }
      }
      const sendDisabled = model.disabled || model.busy;
      sendBtn.disabled = sendDisabled;
      sendBtn.hidden = model.canCancel;
      cancelBtn.hidden = !model.canCancel;
      cancelBtn.disabled = model.disabled || model.controlBusy;
      textarea.placeholder = model.home
        ? "描述你的优化目标、评测基准与预算，或直接选择下方案例…"
        : model.status === "review"
          ? "输入修改意见（如：改成 2 轮、Token 预算 50000）…"
          : model.canChat && model.runName
            ? "继续追问实验进展、结果或失败原因…"
            : model.runName
              ? `输入“进度”${model.canStop ? "或“停止”" : model.canResume ? "或“恢复”" : ""}，也可以新建对话…`
              : "继续补充需求或修改意见…";
      textarea.title = model.disabled
        ? "请先连接工作区"
        : model.busy
          ? "正在处理请求…"
          : "Enter 发送 · Shift+Enter 换行";
      recommendations = rawModel.caseChecks || [];
      casesDisabled = sendDisabled;
      updateCases();
      caseEmpty.hidden = recommendations.length > 0;
      emptyText.textContent = rawModel.caseLoading
        ? "正在读取工作区模板…"
        : rawModel.caseError
          ? "未取得最新模板清单。"
          : "当前工作区暂无可演进模板，请在手动配置中检查。";
      reload.hidden = rawModel.caseLoading;
      reload.disabled = sendDisabled;
      const check = rawModel.guide;
      if (model.home && check) {
        guideTitle.textContent = `${check.title} · ${check.label}`;
        modePicker.hidden = !check.modes?.length;
        modePicker.disabled = sendDisabled;
        modePicker.replaceChildren(
          ...(check.modes || []).map((mode) => {
            const option = document.createElement("option");
            option.value = mode;
            option.textContent = mode === "os_light" ? "本机运行" : "Docker 容器";
            option.selected = mode === check.mode;
            return option;
          }),
        );
        planCase.hidden = !check.ready;
        planCase.disabled = sendDisabled || !check.ready;
        guideInfo.textContent = model.busy
          ? "正在重新检查，未调用模型…"
          : check.ready
            ? "本地环境已就绪。点「确认并生成方案」仅调用规划模型生成草案，不会下载数据或启动实验。"
            : "未调用模型。补齐下方依赖后请点击「重新检查」。";
        const notices = Array.isArray(check.notices) ? check.notices.filter(Boolean) : [];
        guideNotices.hidden = !notices.length;
        guideNotices.replaceChildren(
          ...notices.map((notice) => {
            const li = document.createElement("li");
            li.textContent = notice;
            return li;
          }),
        );
        setupCode.textContent = check.setupCommand || "";
        setupBox.hidden = !check.setupCommand;
        guideList.replaceChildren(
          ...(check.issues || []).map((issue) => {
            const li = document.createElement("li");
            li.textContent = issue;
            return li;
          }),
        );
        configure.hidden = !check.action;
        configure.disabled = sendDisabled;
        retry.disabled = sendDisabled;
        configure.dataset.action = check.action || "";
        configure.textContent = check.action === "manual" ? "手动配置" : "环境配置";
        retry.textContent = model.busy ? "检查中…" : "重新检查";
        if (!guide.open) guide.showModal();
      } else if (guide.open) guide.close();

      // Home notice
      homeNotice.hidden = !(model.home && model.notice);
      if (!homeNotice.hidden) {
        homeNotice.textContent = model.notice;
        homeNotice.dataset.tone = noticeTone(model) === "bad" ? "bad" : "warn";
      }

      // Working view details
      if (!model.home) {
        syncMessages(model.messages);
        const proposed = model.proposal?.action;
        const card = model.proposalResult;
        if (ack.dataset.id !== card?.proposal_id) {
          ack.dataset.id = card?.proposal_id || "";
          ack.checked = false;
        }
        const outcome = {
          failed: card?.failure_reason || "操作未完成，请检查实验状态。",
          superseded: "方案已变化，原操作已失效。",
          rejected: "已取消，未执行此操作。",
          executing: "已确认，正在执行…",
        }[card?.status];
        proposalCard.hidden = (!model.proposal && !outcome) || model.busy || model.disabled;
        const source = rawModel.externalProposal ? "外部 MCP" : "Agent";
        proposalText.textContent = outcome || `${source} 提议 · 等待你确认，尚未执行`;
        proposalActions.hidden = !model.proposal;
        risk.hidden = !model.proposal?.requires_host_auth_ack;
        const label = syncApprovalButtons(model);
        const plan = card?.plan_summary || {};
        const parts = [
          plan.dataset || plan.template || card?.experiment_id,
          plan.max_attempts != null && `${plan.round_limit ?? plan.max_attempts} 轮`,
          plan.execution && (plan.execution === "host" ? "宿主机" : "容器"),
          plan.token_limit == null && plan.cost_limit == null && proposed !== "stop" && "未设预算上限",
          plan.token_limit != null && `${plan.token_limit} Token`,
          plan.cost_limit != null && `费用上限 ${plan.cost_limit}`,
          card?.config_sha256 && `SHA-256 ${card.config_sha256.slice(0, 12)}`,
        ];
        approvalSummary.title = card?.config_sha256 || "";
        approvalSummary.textContent = parts.filter(Boolean).join(" · ");
        if (proposed === "stop") approvalSummary.textContent += " · 停止后可能无法恢复";
        if (proposed === "resume") approvalSummary.textContent += " · 续跑可能产生费用";
        if (label) {
          confirmProposal.querySelector(".btn-text").textContent = label;
          confirmProposal.setAttribute("aria-label", label);
        }

        const pending = model.pendingContinue;
        pendingCard.hidden = !pending;
        if (!pendingCard.hidden) {
          const connected = Boolean(pending.connected);
          pendingCard.dataset.state = connected ? "ready" : "pending";
          pendingBadge.textContent = connected
            ? `${pending.harnessLabel || "Harness"} 已接入 · 可一键继续`
            : `${pending.harnessLabel || "Harness"}${pending.role ? " · " + pending.role : ""} 待配置`;
          pendingPrompt.textContent = pending.prompt || "";
          const guideText = !connected ? pending.reason || pending.guide || "" : "";
          pendingGuide.hidden = !guideText;
          pendingGuide.textContent = guideText;
          pendingPrimaryBtn.disabled = model.disabled || model.busy;
          pendingEditBtn.disabled = model.disabled || model.busy;
          pendingDismissBtn.disabled = model.disabled || model.busy;
          const primaryText = connected ? "一键继续" : `前往接入 ${pending.harnessLabel || "Harness"}`;
          pendingPrimaryBtn.querySelector(".btn-text").textContent = primaryText;
          pendingPrimaryBtn.setAttribute("aria-label", primaryText);
        }

        const pillText = model.runName
          ? `${model.runStatus || STATUS_LABELS[model.status] || "已启动"}`
          : STATUS_LABELS[model.status] || model.status;
        statusPill.textContent = pillText;
        const tone = noticeTone(model);
        statusPill.dataset.tone = tone;

        refreshBtn.disabled = model.disabled;

        noticeBanner.hidden = !model.notice;
        if (!noticeBanner.hidden) {
          noticeText.textContent = model.notice;
          noticeBanner.dataset.tone = tone;
          const guidance = model.harnessGuidance;
          noticeActionBtn.hidden = !guidance;
          if (guidance) {
            const actionText = guidance.harnessId
              ? `前往接入 ${guidance.label || guidance.harnessId}`
              : "前往接入 Harness";
            noticeActionBtn.querySelector(".btn-text").textContent = actionText;
            noticeActionBtn.setAttribute("aria-label", actionText);
          }
        }

        const showReview = model.status === "review";
        const showRun =
          !showReview && (Boolean(model.runName) || model.metrics.length > 0 || model.status === "started");
        shell.classList.toggle("has-panel", showReview || showRun);

        reviewCard.hidden = !showReview;
        if (showReview) {
          const rows = summaryRows(model.summary, model.roles, model.harnesses);
          summaryList.replaceChildren(
            ...rows.map((item) => {
              const wrap = document.createElement("div");
              wrap.className = item.mono ? "summary-item is-mono" : "summary-item";
              const dt = document.createElement("dt");
              dt.textContent = item.label;
              const dd = document.createElement("dd");
              dd.textContent = String(item.value);
              wrap.append(dt, dd);
              return wrap;
            }),
          );
          yamlDetails.hidden = !model.preview;
          if (model.preview) {
            if (lastPreviewKey !== model.preview) {
              const changed = new Set(model.changedLines);
              yamlSummary.textContent = changed.size ? "查看配置 YAML · 已标出改动" : "展开查看完整配置 YAML";
              const lines = model.preview.split("\n");
              yamlPre.replaceChildren(
                ...lines.map((line, index) => {
                  const row = document.createElement(changed.has(index + 1) ? "mark" : "span");
                  row.textContent = line + (index < lines.length - 1 ? "\n" : "");
                  return row;
                }),
              );
              yamlDetails.open = false;
              lastPreviewKey = model.preview;
            }
          } else {
            yamlPre.textContent = "";
            lastPreviewKey = "";
          }
          const hasEditableRole = canEditRole(model, "target") || canEditRole(model, "worker");
          reviewNote.textContent = hasEditableRole
            ? "点击环上 Target / Worker 可调整覆盖，或在左侧对话输入修改意见。"
            : "如需调整，可在左侧对话输入修改意见。";
          if (rawModel.externalProposal) reviewNote.textContent = "如需调整，请在 IDE 中修改源配置并重新提交。";
          undoBtn.hidden = !model.canUndo;
          undoBtn.disabled = !model.canStart || card?.status === "executing";
          syncApprovalButtons(model);
          const startLabel = model.proposal ? "确认调用真实模型并运行" : "申请启动实验";
          startBtn.querySelector(".btn-text").textContent = startLabel;
          startBtn.setAttribute("aria-label", startLabel);
        } else {
          lastPreviewKey = "";
        }

        runCard.hidden = !showRun;
        if (showRun) {
          runNameEl.textContent = "运行摘要";
          runStatusEl.textContent = model.runStatus || STATUS_LABELS[model.status] || "运行中";
          runStatusEl.dataset.tone = model.canStop ? "info" : model.canResume ? "warn" : tone;

          runStageLine.hidden =
            !model.stage ||
            model.stage === model.runStatus ||
            model.stage === model.monitor?.orbit?.history?.executionNote;
          runActions.hidden = !model.canStop && !model.canResume;
          runStageLine.textContent = rawModel.recoveryGuide
            ? model.stage
            : model.stage
              ? `当前阶段：${model.stage}`
              : "";
          pipeline.hidden = !model.stages.length || Boolean(model.monitor?.orbit?.enabled);
          pipeline.replaceChildren(
            ...model.stages.map(({ label, operator, tone, status }) => {
              const step = document.createElement("li");
              step.className = tone;
              const title = document.createElement("strong");
              title.textContent = label;
              step.title = [label, operator, status].filter(Boolean).join(" · ");
              step.append(title, document.createTextNode(status));
              return step;
            }),
          );

          const data = model.monitor;
          recent.hidden = !data;
          failure.textContent = data?.reason || "";
          failure.hidden = !failure.textContent || model.stage === data?.reason;
          updated.textContent = data?.updated ? "记录更新 " + data.updated : "";
          monitorRows(
            recentList,
            data?.events.length ? data.events.slice(0, 3) : [model.canStop ? "等待运行事件回传…" : "暂无执行事件"],
          );
          statsGrid.hidden = model.metrics.length === 0;
          emptyMetrics.hidden = model.metrics.length > 0;
          if (model.metrics.length > 0) {
            statsGrid.replaceChildren(
              ...model.metrics.map((m) => {
                const box = document.createElement("div");
                box.className = "stat-box";
                const label = document.createElement("span");
                label.textContent = String(m?.label ?? "");
                const val = document.createElement("strong");
                val.textContent = String(m?.value ?? "-");
                box.append(label, val);
                if (m.copy) {
                  const copy = button(m.value + "…");
                  copy.title = m.copy;
                  copy.setAttribute("aria-label", "复制完整版本号 " + m.copy);
                  copy.onclick = async () => {
                    try {
                      await navigator.clipboard.writeText(m.copy);
                      copy.textContent = "已复制";
                      setTimeout(() => {
                        copy.textContent = m.value + "…";
                      }, 1500);
                    } catch {
                      window.prompt("请复制完整版本号", m.copy);
                    }
                  };
                  val.replaceChildren(copy);
                }
                return box;
              }),
            );
          }

          stopBtn.hidden = !model.canStop;
          stopBtn.disabled = !model.canStop || model.controlBusy || model.disabled;
          resumeBtn.hidden = !model.canResume;
          resumeBtn.querySelector(".btn-text").textContent = rawModel.recoveryGuide ? "查看恢复方案" : "恢复运行";
          resumeBtn.disabled = !model.canResume || model.controlBusy || model.disabled;
        }

        stateActions.hidden = showReview || showRun;
        fallbackRefreshBtn.disabled = model.disabled;
        fallbackNewBtn.disabled = model.disabled;
      } else {
        shell.classList.remove("has-panel");
      }

      ring.resize();
    }

    function suspend() {
      ring.pause();
      historyDrawer.close();
      setPlannerOpen(false);
      closeRoleModal(false);
      if (monitor.open) monitor.close();
      if (guide.open) guide.close();
    }

    function destroy() {
      destroyed = true;
      suspend();
      ring.destroy();
    }

    return { render, suspend, destroy };
  };
})();
