// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Standalone environment configuration page: model connections, harnesses, and role bindings.
// Mounted into section#modelSettingsPage via window.rsiModelSettings.mount(host, options).
(() => {
  const SVG_NS = "http://www.w3.org/2000/svg";
  let mountSeq = 0;

  const ROLE_KEYS = ["planner", "target", "worker"];
  const ROLE_META = {
    planner: {
      title: "规划助手",
      tag: "Planner",
      aria: "规划助手角色配置",
      backendLabel: "规划后端",
    },
    target: {
      title: "优化目标",
      tag: "Target",
      aria: "优化目标角色配置",
      backendLabel: "Target 后端",
      note: "切换后端将匹配对应底座模板；产物型 Target 不使用 Agent 后端。",
    },
    worker: {
      title: "优化执行器",
      tag: "Worker",
      aria: "优化执行器角色配置",
      backendLabel: "Worker 后端",
      note: "原生 Worker 需与模板兼容。CLI 后端仅用于 agentic_mutator，模型由 CLI 管理。",
    },
  };

  const TAB_ITEMS = [
    { id: "models", label: "模型管理", icon: "layers" },
    { id: "harness", label: "Harness 管理", icon: "plug" },
    { id: "roles", label: "角色配置", icon: "sliders" },
  ];
  const VALID_TABS = new Set(TAB_ITEMS.map((t) => t.id));

  const TARGET_BACKENDS = [
    { id: "", label: "跟随配方" },
    { id: "liteagent", label: "LiteAgent" },
    { id: "jiuwenswarm", label: "JiuwenSwarm" },
    { id: "codex", label: "Codex（Harness）" },
  ];

  const WORKER_BACKENDS = [
    { id: "", label: "跟随配方" },
    { id: "liteagent", label: "LiteAgent" },
    { id: "jiuwenswarm", label: "JiuwenSwarm" },
    { id: "codex", label: "Codex（CLI · 仅 agentic_mutator）" },
    { id: "workswarm", label: "WorkSwarm（CLI · 仅 agentic_mutator）" },
  ];

  function isPlannerCliBackend(backend) {
    return String(backend || "").trim().toLowerCase() === "codex";
  }

  function isWorkerCliBackend(backend) {
    const norm = String(backend || "").trim().toLowerCase();
    return norm === "codex" || norm === "workswarm";
  }

  function generateProfileId(existingIds) {
    const letters = "abcdefghijklmnopqrstuvwxyz";
    const chars = "abcdefghijklmnopqrstuvwxyz0123456789";
    for (let attempt = 0; attempt < 32; attempt += 1) {
      let id = letters[Math.floor(Math.random() * letters.length)];
      for (let i = 0; i < 6; i += 1) {
        id += chars[Math.floor(Math.random() * chars.length)];
      }
      if (!existingIds.has(id)) return id;
    }
    return `p${Date.now().toString(36).slice(-6)}`;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgIcon(kind) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", "ms-icon");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    const add = (tag, attrs) => {
      const node = document.createElementNS(SVG_NS, tag);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, String(v));
      svg.appendChild(node);
    };
    if (kind === "plus") {
      add("path", { d: "M5 12h14M12 5v14" });
    } else if (kind === "alert") {
      add("circle", { cx: "12", cy: "12", r: "9" });
      add("path", { d: "M12 8v5M12 16h.01" });
    } else if (kind === "trash") {
      add("path", { d: "M4 7h16M10 11v6M14 11v6M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12M9 7V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v3" });
    } else if (kind === "star") {
      add("path", { d: "m12 3 2.7 5.5 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.8 1-6.1-4.4-4.3 6.1-.9Z" });
    } else if (kind === "close") {
      add("path", { d: "M6 6l12 12M18 6 6 18" });
    } else if (kind === "check") {
      add("path", { d: "M5 12.5 9.5 17 19 7.5" });
    } else if (kind === "refresh") {
      add("path", { d: "M20 11a8 8 0 0 0-14.5-4.5M4 4v5h5M4 13a8 8 0 0 0 14.5 4.5M20 20v-5h-5" });
    } else if (kind === "plug") {
      add("path", { d: "M12 22v-5M9 7V2M15 7V2M7 7h10v5a5 5 0 0 1-10 0V7Z" });
    } else if (kind === "layers") {
      add("path", { d: "m12 3 9 4.5-9 4.5-9-4.5L12 3ZM3 12l9 4.5 9-4.5M3 16.5 12 21l9-4.5" });
    } else if (kind === "sliders") {
      add("path", { d: "M4 6h16M4 12h16M4 18h16M9 4v4M15 10v4M11 16v4" });
    } else if (kind === "chevron") {
      add("path", { d: "m6 9 6 6 6-6" });
    }
    return svg;
  }

  function normalizeRuntimes(rawRuntimes) {
    if (!Array.isArray(rawRuntimes) || rawRuntimes.length === 0) return [];
    return rawRuntimes
      .filter((item) => item && typeof item === "object" && typeof item.id === "string" && item.id.trim())
      .map((item) => ({
        id: item.id.trim(),
        label: typeof item.label === "string" && item.label.trim() ? item.label.trim() : item.id.trim(),
        available: item.available !== false,
        reason: typeof item.reason === "string" ? item.reason.trim() : "",
      }));
  }

  function normalizeHarnesses(rawHarnesses) {
    const src = rawHarnesses && typeof rawHarnesses === "object" ? rawHarnesses : {};
    const revision = typeof src.revision === "string" ? src.revision : "";
    const rawItems = Array.isArray(src.items) ? src.items : [];
    const seen = new Set();
    const items = [];
    for (const item of rawItems) {
      if (!item || typeof item !== "object" || typeof item.id !== "string" || !item.id.trim()) continue;
      const id = item.id.trim();
      if (seen.has(id)) continue;
      seen.add(id);
      const roles = Array.isArray(item.roles)
        ? [...new Set(item.roles.map((r) => String(r || "").trim()).filter((r) => ROLE_KEYS.includes(r)))]
        : [];
      const ready = Array.isArray(item.ready)
        ? [...new Set(item.ready.map((r) => String(r || "").trim()).filter((r) => ROLE_KEYS.includes(r)))]
        : [];
      const reasons = {};
      if (item.reasons && typeof item.reasons === "object") {
        for (const rk of ROLE_KEYS) {
          if (typeof item.reasons[rk] === "string" && item.reasons[rk].trim()) {
            reasons[rk] = item.reasons[rk].trim();
          }
        }
      }
      items.push({
        id,
        label: typeof item.label === "string" && item.label.trim() ? item.label.trim() : id,
        builtin: Boolean(item.builtin),
        connected: Boolean(item.connected),
        version: typeof item.version === "string" ? item.version.trim() : "",
        roles,
        ready,
        reasons,
        guide: typeof item.guide === "string" ? item.guide.trim() : "",
        profile: typeof item.profile === "string" ? item.profile.trim() : "",
      });
    }
    return { revision, items };
  }

  function usableRolesForHarness(item) {
    if (!item) return [];
    return item.roles.filter((r) => item.ready.includes(r));
  }

  function normalizeProfile(raw, isNew = false) {
    const hasKeyKnown = typeof raw?.has_key === "boolean";
    return {
      id: typeof raw?.id === "string" ? raw.id.trim() : "",
      name: typeof raw?.name === "string" ? raw.name : "",
      base_url: typeof raw?.base_url === "string" ? raw.base_url : "",
      model: typeof raw?.model === "string" ? raw.model : "",
      hasKeyKnown,
      has_key: hasKeyKnown ? raw.has_key : undefined,
      api_key: "",
      isNew,
      showKey: false,
    };
  }

  function normalizeRoles(rawRoles, hasPlanner, harnessState = null) {
    const src = rawRoles && typeof rawRoles === "object" ? rawRoles : {};
    const pSrc = src.planner && typeof src.planner === "object" ? src.planner : {};
    const tSrc = src.target && typeof src.target === "object" ? src.target : {};
    const wSrc = src.worker && typeof src.worker === "object" ? src.worker : {};

    let plannerBackend = typeof pSrc.backend === "string" && pSrc.backend.trim()
      ? pSrc.backend.trim()
      : "";
    if (!plannerBackend) {
      if (!harnessState) {
        plannerBackend = "liteagent";
      } else {
        const readyLite = harnessState.items.some(
          (h) => h.id === "liteagent" && h.connected && h.roles.includes("planner") && h.ready.includes("planner"),
        );
        plannerBackend = readyLite ? "liteagent" : "";
      }
    }

    const plannerProfile = hasPlanner && isPlannerCliBackend(plannerBackend)
      ? ""
      : (typeof pSrc.profile === "string" ? pSrc.profile.trim() : "");

    const targetBackend = typeof tSrc.backend === "string" ? tSrc.backend.trim() : "";
    const targetProfile = typeof tSrc.profile === "string" ? tSrc.profile.trim() : "";

    const workerBackend = typeof wSrc.backend === "string" ? wSrc.backend.trim() : "";
    const workerProfile = isWorkerCliBackend(workerBackend)
      ? ""
      : (typeof wSrc.profile === "string" ? wSrc.profile.trim() : "");

    return {
      planner: { backend: plannerBackend, profile: plannerProfile },
      target: { backend: targetBackend, profile: targetProfile },
      worker: { backend: workerBackend, profile: workerProfile },
    };
  }

  function isBlankNewDraft(profile) {
    return (
      profile.isNew &&
      !profile.name.trim() &&
      !profile.base_url.trim() &&
      !profile.model.trim() &&
      !profile.api_key.trim()
    );
  }

  function canonicalSnapshot(profiles, defaultId, roles, hasPlanner, seededEmptyDraft) {
    const effectiveProfiles =
      seededEmptyDraft && profiles.length === 1 && isBlankNewDraft(profiles[0])
        ? []
        : profiles.map((p) => ({
            id: p.id,
            name: p.name.trim(),
            base_url: p.base_url.trim(),
            model: p.model.trim(),
            has_key_input: Boolean(p.api_key.trim()),
            isNew: Boolean(p.isNew),
          }));

    const effectiveDefaultId = effectiveProfiles.length === 0 ? "" : defaultId;
    const effectiveRoles = {
      planner: hasPlanner
        ? {
            backend: roles.planner.backend,
            profile: isPlannerCliBackend(roles.planner.backend) ? "" : roles.planner.profile,
          }
        : {
            backend: roles.planner.backend,
            profile: roles.planner.profile,
          },
      target: {
        backend: roles.target.backend,
        profile: roles.target.profile,
      },
      worker: {
        backend: roles.worker.backend,
        profile: isWorkerCliBackend(roles.worker.backend) ? "" : roles.worker.profile,
      },
    };

    return JSON.stringify({
      profiles: effectiveProfiles,
      default_id: effectiveDefaultId,
      roles: effectiveRoles,
    });
  }

  function shortUrlLabel(rawUrl) {
    const trimmed = String(rawUrl || "").trim();
    if (!trimmed) return "";
    try {
      const parsed = new URL(trimmed);
      return `${parsed.host}${parsed.pathname === "/" ? "" : parsed.pathname}`;
    } catch {
      return trimmed;
    }
  }

  function validateHttpUrl(value) {
    const trimmed = String(value || "").trim();
    if (!trimmed) return "请填写服务地址 BASE_URL";
    try {
      const url = new URL(trimmed);
      if (url.protocol !== "http:" && url.protocol !== "https:") {
        return "服务地址必须使用 http:// 或 https://";
      }
      if (!url.host) return "服务地址格式不正确";
      return "";
    } catch {
      return "服务地址格式不正确（示例：https://api.deepseek.com/v1）";
    }
  }

  function formatVersionTag(version) {
    const trimmed = String(version || "").trim();
    if (!trimmed) return "";
    return /^v/i.test(trimmed) ? trimmed : `v${trimmed}`;
  }

  function mount(host, options = {}) {
    if (!host || typeof host.replaceChildren !== "function") {
      throw new TypeError("rsiModelSettings.mount: host must be a DOM Element");
    }

    const uid = ++mountSeq;
    const rawConfig = options?.config && typeof options.config === "object" ? options.config : {};
    const runtimes = normalizeRuntimes(options?.runtimes);
    const hasHarnesses = Boolean(options?.harnesses && typeof options.harnesses === "object");
    const hasPlanner = hasHarnesses ? true : runtimes.length > 0;
    const onSave = typeof options?.onSave === "function" ? options.onSave : async () => {};
    const onCancel = typeof options?.onCancel === "function" ? options.onCancel : () => {};
    const onHarness = typeof options?.onHarness === "function"
      ? options.onHarness
      : async () => {
          throw new Error("当前宿主未配置 Harness 操作回调 (onHarness)。");
        };

    const rawProfiles = Array.isArray(rawConfig.profiles) ? rawConfig.profiles : [];
    const usedIds = new Set();
    const initialProfiles = rawProfiles
      .filter((item) => item && typeof item === "object")
      .map((item) => {
        const p = normalizeProfile(item, false);
        if (!p.id || usedIds.has(p.id)) {
          p.id = generateProfileId(usedIds);
        }
        usedIds.add(p.id);
        return p;
      });

    // Persisted model profiles known by backend (used for Harness default model selection).
    let savedProfiles = initialProfiles.map((p) => ({
      id: p.id,
      name: p.name.trim(),
      model: p.model.trim(),
    }));

    let seededEmptyDraft = initialProfiles.length === 0;
    let profiles = initialProfiles.map((p) => ({ ...p }));
    let defaultId = typeof rawConfig.default_id === "string" ? rawConfig.default_id.trim() : "";

    if (seededEmptyDraft) {
      const draftId = generateProfileId(usedIds);
      usedIds.add(draftId);
      profiles = [
        normalizeProfile(
          { id: draftId, name: "", base_url: "", model: "" },
          true,
        ),
      ];
      defaultId = draftId;
    }

    let harnessState = hasHarnesses ? normalizeHarnesses(options.harnesses) : { revision: "", items: [] };
    const harnessDraftProfiles = new Map();
    for (const item of harnessState.items) {
      harnessDraftProfiles.set(item.id, item.profile);
    }

    let roles = normalizeRoles(rawConfig.roles, hasPlanner, hasHarnesses ? harnessState : null);
    let revision = typeof rawConfig.revision === "string" ? rawConfig.revision : "";
    let baseline = canonicalSnapshot(profiles, defaultId, roles, hasPlanner, seededEmptyDraft);

    let activeTab = VALID_TABS.has(options?.tab) ? options.tab : "models";
    let selectedId = profiles[0]?.id || "";
    let saving = false;
    let harnessBusy = false;
    let harnessBusyAction = ""; // e.g. "check" | "connect" | "update" | "disconnect"
    let harnessBusyId = ""; // harness id or "__all__"
    let catalogOpen = false;
    let confirmDisconnectId = "";
    let highlightedHarnessId = "";
    let destroyed = false;
    let alertState = null; // { tone: "bad" | "warn" | "ok", text: string }
    let fieldErrors = new Map(); // profileId -> { name?, base_url?, model?, api_key? }

    // ---------------------------------------------------------------- DOM skeleton
    const root = el("div", "ms-root");
    if (hasHarnesses) root.classList.add("ms-has-tabs");

    // Header
    const header = el("header", "ms-header");
    const titleGroup = el("div", "ms-title-group");
    const titleEl = el("h2", "ms-title", hasHarnesses ? "环境配置" : "模型连接与角色配置");
    const subtitleEl = el(
      "p",
      "ms-subtitle",
      hasHarnesses
        ? "统一管理模型连接、Harness 执行环境接入与各角色运行后端。"
        : "先配置推理服务连接，再按需为规划助手、Target 与 Worker 指定执行后端和模型连接。",
    );
    titleGroup.append(titleEl, subtitleEl);

    const headerMeta = el("div", "ms-header-meta");
    const dirtyPill = el("span", "ms-status-pill", "已同步");
    dirtyPill.setAttribute("role", "status");
    headerMeta.append(dirtyPill);
    header.append(titleGroup, headerMeta);

    // Tab bar (only when harnesses is provided)
    const tabButtons = new Map();
    const tabBadges = new Map();
    const tabPanels = new Map();
    let tabListEl = null;

    if (hasHarnesses) {
      tabListEl = el("div", "ms-tabs");
      tabListEl.setAttribute("role", "tablist");
      tabListEl.setAttribute("aria-label", "环境配置模块");

      for (const tabItem of TAB_ITEMS) {
        const tabId = `msTab_${uid}_${tabItem.id}`;
        const panelId = `msPanel_${uid}_${tabItem.id}`;
        const btn = el("button", "ms-tab");
        btn.type = "button";
        btn.id = tabId;
        btn.dataset.tab = tabItem.id;
        btn.setAttribute("role", "tab");
        btn.setAttribute("aria-controls", panelId);
        btn.setAttribute("aria-selected", String(tabItem.id === activeTab));
        btn.tabIndex = tabItem.id === activeTab ? 0 : -1;

        const badge = el("span", "ms-tab-badge");
        btn.append(svgIcon(tabItem.icon), el("span", "ms-tab-label", tabItem.label), badge);

        btn.addEventListener("click", () => {
          if (destroyed) return;
          switchTab(tabItem.id);
        });
        btn.addEventListener("keydown", (evt) => {
          if (destroyed) return;
          const idx = TAB_ITEMS.findIndex((t) => t.id === tabItem.id);
          let nextIdx = -1;
          if (evt.key === "ArrowRight") nextIdx = (idx + 1) % TAB_ITEMS.length;
          else if (evt.key === "ArrowLeft") nextIdx = (idx - 1 + TAB_ITEMS.length) % TAB_ITEMS.length;
          else if (evt.key === "Home") nextIdx = 0;
          else if (evt.key === "End") nextIdx = TAB_ITEMS.length - 1;
          if (nextIdx >= 0) {
            evt.preventDefault();
            switchTab(TAB_ITEMS[nextIdx].id, { focusTab: true });
          }
        });

        const panel = el("div", "ms-tabpanel");
        panel.id = panelId;
        panel.setAttribute("role", "tabpanel");
        panel.setAttribute("aria-labelledby", tabId);
        panel.hidden = tabItem.id !== activeTab;

        tabListEl.appendChild(btn);
        tabButtons.set(tabItem.id, btn);
        tabBadges.set(tabItem.id, badge);
        tabPanels.set(tabItem.id, panel);
      }
    }

    // Alert banner
    const alertBox = el("div", "ms-alert");
    alertBox.setAttribute("role", "alert");
    alertBox.hidden = true;
    const alertIconWrap = el("span", "ms-alert-icon");
    alertIconWrap.appendChild(svgIcon("alert"));
    const alertText = el("div", "ms-alert-text");
    const alertClose = el("button", "ms-alert-close");
    alertClose.type = "button";
    alertClose.setAttribute("aria-label", "关闭提示");
    alertClose.appendChild(svgIcon("close"));
    alertClose.addEventListener("click", () => {
      alertState = null;
      renderAlert();
    });
    alertBox.append(alertIconWrap, alertText, alertClose);

    // Card 1: Profiles (模型管理)
    const profilesCard = el("section", "ms-card ms-profiles-card");
    const profilesHeadingId = `msProfilesHeading_${uid}`;
    profilesCard.setAttribute("aria-labelledby", profilesHeadingId);
    const profilesHead = el("div", "ms-card-head");
    const profilesTitleWrap = el("div", "ms-card-title-wrap");
    const profilesTitle = el("h3", "ms-card-title", "模型连接");
    profilesTitle.id = profilesHeadingId;
    const profilesCount = el("span", "ms-count-chip", "0");
    const profilesSub = el("span", "ms-card-sub", "统一维护 API 地址、模型与服务端密钥");
    profilesTitleWrap.append(profilesTitle, profilesCount, profilesSub);

    const addProfileBtn = el("button", "ms-btn ms-btn-soft ms-btn-sm");
    addProfileBtn.type = "button";
    addProfileBtn.append(svgIcon("plus"), el("span", null, "新增连接"));
    profilesHead.append(profilesTitleWrap, addProfileBtn);

    const profilesBody = el("div", "ms-profiles-body");
    const listCol = el("div", "ms-profile-list-col");
    const profileList = el("ul", "ms-profile-list");
    profileList.setAttribute("aria-label", "已配置的模型连接");
    const emptyProfilesBox = el("div", "ms-empty-profiles");
    const emptyTitle = el("strong", null, "暂无模型连接");
    const emptyDesc = el(
      "p",
      null,
      hasHarnesses
        ? "可独立接入 Harness；若需模型推理，请新增一个默认模型连接。"
        : "若仅使用 CLI 后端可不配置连接；否则请新增一个默认模型连接。",
    );
    const emptyAddBtn = el("button", "ms-btn ms-btn-soft ms-btn-sm");
    emptyAddBtn.type = "button";
    emptyAddBtn.append(svgIcon("plus"), el("span", null, "新增模型连接"));
    emptyProfilesBox.append(emptyTitle, emptyDesc, emptyAddBtn);
    listCol.append(profileList, emptyProfilesBox);

    const editorCol = el("div", "ms-profile-editor");
    profilesBody.append(listCol, editorCol);
    profilesCard.append(profilesHead, profilesBody);

    // Card 2: Harness Management (Harness 管理)
    let harnessWrap = null;
    let connectedCard = null;
    let connectedCountChip = null;
    let checkAllBtn = null;
    let toggleCatalogBtn = null;
    let connectedGrid = null;
    let catalogCard = null;
    let catalogCountChip = null;
    let catalogGrid = null;

    if (hasHarnesses) {
      harnessWrap = el("div", "ms-stack");

      connectedCard = el("section", "ms-card ms-harness-card");
      const connectedHeadingId = `msHarnessHeading_${uid}`;
      connectedCard.setAttribute("aria-labelledby", connectedHeadingId);

      const connectedHead = el("div", "ms-card-head");
      const connectedTitleWrap = el("div", "ms-card-title-wrap");
      const connectedTitle = el("h3", "ms-card-title", "已接入 Harness");
      connectedTitle.id = connectedHeadingId;
      connectedCountChip = el("span", "ms-count-chip", "0");
      const connectedSub = el(
        "span",
        "ms-card-sub",
        "接入后，可为就绪的角色选择该 Harness。",
      );
      connectedTitleWrap.append(connectedTitle, connectedCountChip, connectedSub);

      const headActions = el("div", "ms-card-actions");
      checkAllBtn = el("button", "ms-btn ms-btn-ghost ms-btn-sm");
      checkAllBtn.type = "button";
      checkAllBtn.append(svgIcon("refresh"), el("span", null, "重新检测环境"));
      checkAllBtn.addEventListener("click", () => {
        runHarnessAction("check", "", "");
      });

      const catalogPanelId = `msHarnessCatalog_${uid}`;
      toggleCatalogBtn = el("button", "ms-btn ms-btn-soft ms-btn-sm");
      toggleCatalogBtn.type = "button";
      toggleCatalogBtn.setAttribute("aria-expanded", "false");
      toggleCatalogBtn.setAttribute("aria-controls", catalogPanelId);
      toggleCatalogBtn.addEventListener("click", () => {
        if (harnessBusy) return;
        catalogOpen = !catalogOpen;
        renderHarnesses();
        if (catalogOpen) catalogCard.scrollIntoView?.({block:"start"});
      });

      headActions.append(checkAllBtn, toggleCatalogBtn);
      connectedHead.append(connectedTitleWrap, headActions);

      connectedGrid = el("div", "ms-harness-body");
      connectedCard.append(connectedHead, connectedGrid);

      // Expandable Catalog
      catalogCard = el("section", "ms-card ms-catalog-card");
      catalogCard.id = catalogPanelId;
      catalogCard.hidden = true;
      const catalogHeadingId = `msCatalogHeading_${uid}`;
      catalogCard.setAttribute("aria-labelledby", catalogHeadingId);

      const catalogHead = el("div", "ms-card-head");
      const catalogTitleWrap = el("div", "ms-card-title-wrap");
      const catalogTitle = el("h3", "ms-card-title", "支持目录 · 接入新 Harness");
      catalogTitle.id = catalogHeadingId;
      catalogCountChip = el("span", "ms-count-chip", "0");
      const catalogSub = el(
        "span",
        "ms-card-sub",
        "检测只查看环境。点击「接入」后才会出现在选择器中。",
      );
      catalogTitleWrap.append(catalogTitle, catalogCountChip, catalogSub);

      const closeCatalogBtn = el("button", "ms-btn ms-btn-ghost ms-btn-sm", "收起目录");
      closeCatalogBtn.type = "button";
      closeCatalogBtn.addEventListener("click", () => {
        catalogOpen = false;
        renderHarnesses();
        toggleCatalogBtn.focus();
      });
      catalogHead.append(catalogTitleWrap, closeCatalogBtn);

      catalogGrid = el("div", "ms-harness-body");
      catalogCard.append(catalogHead, catalogGrid);

      harnessWrap.append(connectedCard, catalogCard);
    }

    // Card 3: Roles (角色配置)
    const rolesCard = el("section", "ms-card ms-roles-card");
    const rolesHeadingId = `msRolesHeading_${uid}`;
    rolesCard.setAttribute("aria-labelledby", rolesHeadingId);
    const rolesHead = el("div", "ms-card-head");
    const rolesTitleWrap = el("div", "ms-card-title-wrap");
    const rolesTitle = el("h3", "ms-card-title", "角色分配");
    rolesTitle.id = rolesHeadingId;
    const rolesStatusChip = el("span", "ms-badge ms-badge-warn", "存在过期配置");
    rolesStatusChip.hidden = true;
    const rolesSub = el(
      "span",
      "ms-card-sub",
      hasHarnesses
        ? "后端仅可选已接入且检测就绪的 Harness；过期配置将保留并引导修复"
        : "决定由谁执行任务，以及向哪个模型连接发出推理请求",
    );
    rolesTitleWrap.append(rolesTitle, rolesStatusChip, rolesSub);
    rolesHead.append(rolesTitleWrap);

    const rolesGrid = el("div", "ms-roles-grid");
    rolesCard.append(rolesHead, rolesGrid);

    // Assemble body
    const stack = el("div", "ms-stack");
    if (hasHarnesses) {
      tabPanels.get("models").appendChild(profilesCard);
      tabPanels.get("harness").appendChild(harnessWrap);
      tabPanels.get("roles").appendChild(rolesCard);
      stack.append(
        tabPanels.get("models"),
        tabPanels.get("harness"),
        tabPanels.get("roles"),
      );
    } else {
      stack.append(profilesCard, rolesCard);
    }

    // Footer
    const footer = el("footer", "ms-footer");
    const footerNote = el("span", "ms-footer-note", "密钥仅保存在服务端，不回显、不写入实验方案或浏览器存储。");
    const footerActions = el("div", "ms-footer-actions");
    const cancelBtn = el("button", "ms-btn ms-btn-ghost", "取消");
    cancelBtn.type = "button";
    const saveBtn = el("button", "ms-btn ms-btn-primary", "保存设置");
    saveBtn.type = "button";
    footerActions.append(cancelBtn, saveBtn);
    footer.append(footerNote, footerActions);

    if (hasHarnesses) {
      root.append(header, tabListEl, alertBox, stack, footer);
    } else {
      root.append(header, alertBox, stack, footer);
    }
    host.replaceChildren(root);

    // ---------------------------------------------------------------- state helpers
    function isDirty() {
      return canonicalSnapshot(profiles, defaultId, roles, hasPlanner, seededEmptyDraft) !== baseline;
    }

    function updateDirtyUI() {
      const dirty = isDirty();
      dirtyPill.textContent = saving ? "正在保存…" : dirty ? "有未保存更改" : "已同步";
      dirtyPill.classList.toggle("is-dirty", dirty && !saving);
    }

    function findProfile(id) {
      return profiles.find((p) => p.id === id) || null;
    }

    function findSavedProfile(id) {
      return savedProfiles.find((p) => p.id === id) || null;
    }

    function findHarness(id) {
      return harnessState.items.find((h) => h.id === id) || null;
    }

    function validHarnessesFor(roleKey) {
      return harnessState.items.filter(
        (h) => h.connected && h.roles.includes(roleKey) && h.ready.includes(roleKey),
      );
    }

    function roleBackendIssue(roleKey) {
      if (!hasHarnesses) return null;
      const backend = roles[roleKey].backend;
      if (!backend) {
        if (roleKey === "planner" && validHarnessesFor("planner").length > 0) {
          return {
            kind: "empty",
            message: "尚未选择规划助手后端，请选择一个已接入且就绪的 Harness。",
            harnessId: "",
          };
        }
        return null;
      }

      const item = findHarness(backend);
      if (!item) {
        return {
          kind: "missing",
          message: `原配置后端「${backend}」不在当前支持的 Harness 目录中，请切换为其他已就绪后端。`,
          harnessId: backend,
        };
      }
      if (!item.connected) {
        return {
          kind: "disconnected",
          message: `当前配置的「${item.label}」尚未接入（已断开），请切换后端或前往「Harness 管理」重新接入。`,
          harnessId: item.id,
        };
      }
      if (!item.roles.includes(roleKey)) {
        return {
          kind: "unsupported",
          message: `「${item.label}」不支持 ${ROLE_META[roleKey].title}（${ROLE_META[roleKey].tag}）角色，请切换后端。`,
          harnessId: item.id,
        };
      }
      if (!item.ready.includes(roleKey)) {
        const reason = item.reasons[roleKey] || "未通过环境检测";
        return {
          kind: "unready",
          message: `「${item.label}」当前未就绪（${reason}），请前往「Harness 管理」按引导修复并重检，或切换其他已就绪后端。`,
          harnessId: item.id,
        };
      }
      return null;
    }

    function roleProfileIssue(roleKey) {
      const backend = roles[roleKey].backend;
      if (roleKey === "planner" && isPlannerCliBackend(backend)) return null;
      if (roleKey === "worker" && isWorkerCliBackend(backend)) return null;
      const profId = roles[roleKey].profile;
      if (profId && !findProfile(profId)) {
        return {
          message: `引用的模型连接「${profId}」已不存在，请重新选择或改为沿用默认。`,
        };
      }
      return null;
    }

    function countRoleIssues() {
      let issues = 0;
      for (const rk of ROLE_KEYS) {
        if (rk === "planner" && !hasPlanner) continue;
        if (roleBackendIssue(rk) || roleProfileIssue(rk)) issues += 1;
      }
      return issues;
    }

    function roleReferencesFor(profileId) {
      const refs = [];
      if (hasPlanner && !isPlannerCliBackend(roles.planner.backend) && roles.planner.profile === profileId) {
        refs.push("规划助手 (Planner)");
      }
      if (roles.target.profile === profileId) {
        refs.push("优化目标 (Target)");
      }
      if (!isWorkerCliBackend(roles.worker.backend) && roles.worker.profile === profileId) {
        refs.push("优化执行器 (Worker)");
      }
      return refs;
    }

    function harnessReferencesFor(profileId) {
      if (!hasHarnesses) return [];
      return harnessState.items
        .filter((h) => h.connected && h.profile === profileId)
        .map((h) => h.label);
    }

    function shortRefsFor(profileId) {
      const refs = [];
      if (hasPlanner && !isPlannerCliBackend(roles.planner.backend) && roles.planner.profile === profileId) {
        refs.push("Planner");
      }
      if (roles.target.profile === profileId) {
        refs.push("Target");
      }
      if (!isWorkerCliBackend(roles.worker.backend) && roles.worker.profile === profileId) {
        refs.push("Worker");
      }
      for (const hLabel of harnessReferencesFor(profileId)) {
        refs.push(`Harness:${hLabel}`);
      }
      return refs;
    }

    function renderAlert() {
      if (!alertState || !alertState.text) {
        alertBox.hidden = true;
        alertText.textContent = "";
        return;
      }
      alertBox.hidden = false;
      alertBox.dataset.tone = alertState.tone || "bad";
      alertText.textContent = alertState.text;
    }

    function setAlert(text, tone = "bad") {
      alertState = text ? { text, tone } : null;
      renderAlert();
      if (alertState) {
        alertBox.scrollIntoView?.({ block: "nearest" });
      }
    }

    function getDefaultProfileLabel() {
      const def = findProfile(defaultId);
      if (!def) return "沿用默认（未设置默认连接）";
      const label = def.name.trim() || def.model.trim() || def.id;
      return `沿用默认（${label}）`;
    }

    function getRoleDefaultProfileLabel(roleBackend) {
      if (hasHarnesses && roleBackend) {
        const h = findHarness(roleBackend);
        if (h && h.connected && h.profile) {
          const hp = findProfile(h.profile);
          const label = hp ? (hp.name.trim() || hp.model.trim() || hp.id) : h.profile;
          return `沿用 ${h.label} 默认（${label}）`;
        }
      }
      return getDefaultProfileLabel();
    }

    function renderTabs() {
      if (!hasHarnesses) return;
      const effectiveProfilesCount =
        seededEmptyDraft && profiles.length === 1 && isBlankNewDraft(profiles[0]) ? 0 : profiles.length;
      const connectedCount = harnessState.items.filter((h) => h.connected).length;
      const roleIssues = countRoleIssues();

      for (const tabItem of TAB_ITEMS) {
        const btn = tabButtons.get(tabItem.id);
        const badge = tabBadges.get(tabItem.id);
        const panel = tabPanels.get(tabItem.id);
        const selected = tabItem.id === activeTab;

        btn.classList.toggle("is-active", selected);
        btn.setAttribute("aria-selected", String(selected));
        btn.tabIndex = selected ? 0 : -1;
        panel.hidden = !selected;

        badge.className = "ms-tab-badge";
        if (tabItem.id === "models") {
          badge.textContent = effectiveProfilesCount > 0 ? `${effectiveProfilesCount}` : "待配置";
          if (effectiveProfilesCount === 0) badge.classList.add("is-muted");
        } else if (tabItem.id === "harness") {
          badge.textContent = `${connectedCount} 已接入`;
          if (connectedCount === 0) badge.classList.add("is-warn");
        } else if (tabItem.id === "roles") {
          if (roleIssues > 0) {
            badge.textContent = `${roleIssues} 项需修复`;
            badge.classList.add("is-warn");
          } else {
            badge.textContent = "就绪";
            badge.classList.add("is-ok");
          }
        }
      }

      const managing = activeTab === "harness";
      saveBtn.hidden = managing && !isDirty();
      cancelBtn.textContent = managing ? "返回" : "取消";
      if (managing) {
        footerNote.textContent = "接入和断开立即生效。模型和角色的改动需另行保存。";
      } else {
        footerNote.textContent = "密钥仅保存在服务端，不回显、不写入实验方案或浏览器存储。";
      }
    }

    function switchTab(nextTab, { focusTab = false, openCatalog = false, highlightHarness = "" } = {}) {
      if (!hasHarnesses || !VALID_TABS.has(nextTab)) return;
      activeTab = nextTab;
      options.onTab?.(nextTab);
      confirmDisconnectId = "";
      if (openCatalog) catalogOpen = true;
      highlightedHarnessId = highlightHarness || "";
      renderTabs();
      if (nextTab === "harness") renderHarnesses();
      if (nextTab === "roles") renderRoles();
      if (focusTab) {
        tabButtons.get(nextTab)?.focus?.();
      }
    }

    // ---------------------------------------------------------------- render profiles list
    function renderProfileList() {
      const countText = seededEmptyDraft && profiles.length === 1 && isBlankNewDraft(profiles[0])
        ? "待新建"
        : `${profiles.length} 个`;
      profilesCount.textContent = countText;

      emptyProfilesBox.hidden = profiles.length > 0;
      profileList.hidden = profiles.length === 0;

      if (profiles.length === 0) {
        profileList.replaceChildren();
        return;
      }

      const nodes = profiles.map((p) => {
        const item = el("li", "ms-profile-item");
        const isSelected = p.id === selectedId;
        const isDefault = p.id === defaultId;
        if (isSelected) item.classList.add("is-selected");

        const selectBtn = el("button", "ms-profile-select-btn");
        selectBtn.type = "button";
        selectBtn.setAttribute("aria-pressed", String(isSelected));
        selectBtn.addEventListener("click", () => {
          if (saving) return;
          selectedId = p.id;
          renderProfileList();
          renderEditor();
        });

        const top = el("div", "ms-profile-top");
        const nameEl = el("strong", "ms-profile-name", p.name.trim() || (p.isNew ? "新建模型连接" : p.id));
        top.appendChild(nameEl);
        if (isDefault) {
          top.appendChild(el("span", "ms-badge ms-badge-default", "默认"));
        }
        if (p.api_key.trim()) {
          top.appendChild(el("span", "ms-badge ms-badge-ok", "已填新密钥"));
        } else if (p.has_key === true) {
          top.appendChild(el("span", "ms-badge ms-badge-ok", "已存密钥"));
        } else if (p.isNew || p.has_key === false) {
          top.appendChild(el("span", "ms-badge ms-badge-warn", "待填密钥"));
        } else {
          top.appendChild(el("span", "ms-badge", "密钥留空保留"));
        }

        const metaText = [p.model.trim() || "未填模型", shortUrlLabel(p.base_url) || "未填服务地址"].join(" · ");
        const metaEl = el("span", "ms-profile-meta", metaText);
        selectBtn.append(top, metaEl);

        const refs = shortRefsFor(p.id);
        if (refs.length > 0) {
          const refRow = el("div", "ms-profile-refs");
          for (const r of refs) {
            refRow.appendChild(el("span", "ms-badge ms-badge-ref", `引用: ${r}`));
          }
          selectBtn.appendChild(refRow);
        }

        const actions = el("div", "ms-profile-actions");
        if (!isDefault) {
          const setDefBtn = el("button", "ms-btn ms-btn-ghost ms-btn-sm", "设为默认");
          setDefBtn.type = "button";
          setDefBtn.disabled = saving;
          setDefBtn.addEventListener("click", () => setDefaultProfile(p.id));
          actions.appendChild(setDefBtn);
        }
        const delBtn = el("button", "ms-btn ms-btn-danger-ghost ms-btn-sm");
        delBtn.type = "button";
        delBtn.disabled = saving;
        delBtn.setAttribute("aria-label", `删除连接 ${p.name.trim() || p.id}`);
        delBtn.append(svgIcon("trash"), el("span", null, "删除"));
        delBtn.addEventListener("click", () => deleteProfile(p.id));
        actions.appendChild(delBtn);

        item.append(selectBtn, actions);
        return item;
      });

      profileList.replaceChildren(...nodes);
    }

    // ---------------------------------------------------------------- render profile editor
    let editorInputs = {};

    function renderEditor() {
      editorInputs = {};
      const profile = findProfile(selectedId);
      if (!profile) {
        const empty = el("div", "ms-editor-empty", "请选择左侧连接进行编辑，或点击右上角「新增连接」。");
        editorCol.replaceChildren(empty);
        return;
      }

      const errs = fieldErrors.get(profile.id) || {};
      const isDefault = profile.id === defaultId;

      const editorHead = el("div", "ms-editor-head");
      const titleRow = el("div", "ms-editor-title-row");
      titleRow.append(
        el("h4", "ms-editor-title", profile.isNew ? "新建连接" : "编辑连接"),
        el("span", "ms-id-tag", `ID: ${profile.id}`),
      );

      editorHead.appendChild(titleRow);
      if (isDefault) {
        editorHead.appendChild(el("span", "ms-badge ms-badge-default", "当前默认连接"));
      } else {
        const makeDefaultBtn = el("button", "ms-btn ms-btn-soft ms-btn-sm");
        makeDefaultBtn.type = "button";
        makeDefaultBtn.disabled = saving;
        makeDefaultBtn.append(svgIcon("star"), el("span", null, "设为默认"));
        makeDefaultBtn.addEventListener("click", () => setDefaultProfile(profile.id));
        editorHead.appendChild(makeDefaultBtn);
      }

      const formGrid = el("div", "ms-form-grid");

      function makeField({ key, label, required, value, placeholder, mono, span2, type = "text", hint }) {
        const wrap = el("div", span2 ? "ms-field is-span-2" : "ms-field");
        const labelRow = el("div", "ms-field-label-row");
        const labelEl = el("label", "ms-field-label");
        const inputId = `msField_${uid}_${profile.id}_${key}`;
        labelEl.setAttribute("for", inputId);
        labelEl.textContent = label;
        if (required) {
          labelEl.appendChild(el("span", "ms-req", "*"));
        }
        labelRow.appendChild(labelEl);
        wrap.appendChild(labelRow);

        const input = el("input", mono ? "ms-input is-mono" : "ms-input");
        input.id = inputId;
        input.type = key === "api_key" && !profile.showKey ? "password" : type;
        input.value = value;
        input.placeholder = placeholder;
        input.spellcheck = false;
        input.autocomplete = key === "api_key" ? "new-password" : "off";
        input.disabled = saving;
        if (errs[key]) input.classList.add("is-invalid");

        let errNode = null;
        input.addEventListener("input", () => {
          profile[key] = input.value;
          if (key !== "api_key" && errs[key]) {
            delete errs[key];
            input.classList.remove("is-invalid");
            if (errNode) errNode.hidden = true;
          }
          if (key === "api_key" && errs[key] && input.value.trim()) {
            delete errs[key];
            input.classList.remove("is-invalid");
            if (errNode) errNode.hidden = true;
          }
          renderProfileList();
          renderRoles();
          renderTabs();
          updateDirtyUI();
        });

        if (key === "api_key") {
          const inputWrap = el("div", "ms-input-wrap");
          const toggleBtn = el("button", "ms-input-toggle", profile.showKey ? "隐藏" : "显示");
          toggleBtn.type = "button";
          toggleBtn.setAttribute("aria-label", profile.showKey ? "隐藏 API Key" : "显示当前输入的 API Key");
          toggleBtn.disabled = saving;
          toggleBtn.addEventListener("click", () => {
            profile.showKey = !profile.showKey;
            input.type = profile.showKey ? "text" : "password";
            toggleBtn.textContent = profile.showKey ? "隐藏" : "显示";
            toggleBtn.setAttribute("aria-label", profile.showKey ? "隐藏 API Key" : "显示当前输入的 API Key");
          });
          inputWrap.append(input, toggleBtn);
          wrap.appendChild(inputWrap);
        } else {
          wrap.appendChild(input);
        }

        if (errs[key]) {
          errNode = el("p", "ms-field-error", errs[key]);
          wrap.appendChild(errNode);
        } else {
          errNode = el("p", "ms-field-error");
          errNode.hidden = true;
          wrap.appendChild(errNode);
        }

        if (hint) {
          wrap.appendChild(el("p", "ms-field-hint", hint));
        }

        editorInputs[key] = input;
        return wrap;
      }

      const keyRequired = profile.isNew;
      const keyPlaceholder = profile.isNew
        ? "输入服务端 API Key（新建必填）"
        : profile.has_key === true
          ? "已存密钥，留空保留；输入新密钥则替换"
          : profile.has_key === false
            ? "当前未存密钥，建议输入 API Key"
            : "留空保留已有密钥，或输入新密钥";
      const keyHint = profile.isNew
        ? "新建连接必须填写 API Key；提交后仅保存在服务端。"
        : profile.has_key === true
          ? "密钥已保存，留空保留。更换服务地址时需重新填写。"
          : "留空保留已有配置；填写后将更新服务端密钥。";

      formGrid.append(
        makeField({
          key: "name",
          label: "连接名称",
          required: true,
          value: profile.name,
          placeholder: "例如：DeepSeek 主力",
        }),
        makeField({
          key: "model",
          label: "模型名",
          required: true,
          value: profile.model,
          placeholder: "例如：deepseek-chat",
          mono: true,
        }),
        makeField({
          key: "base_url",
          label: "服务地址 BASE_URL",
          required: true,
          value: profile.base_url,
          placeholder: "https://api.deepseek.com/v1",
          mono: true,
          span2: true,
        }),
        makeField({
          key: "api_key",
          label: "服务端密钥 API_KEY",
          required: keyRequired,
          value: profile.api_key,
          placeholder: keyPlaceholder,
          mono: true,
          span2: true,
          hint: keyHint,
        }),
      );

      editorCol.replaceChildren(editorHead, formGrid);
    }

    // ---------------------------------------------------------------- harness actions & render
    async function runHarnessAction(action, id, profile = "") {
      if (harnessBusy || destroyed) return;
      if (action === "install" && !window.confirm(
        "使用 uv 联网下载 WorkSwarm 0.2.9b1 及其依赖，安装到用户目录下的独立 Python 环境？\n只安装规划 SDK，不更改当前 Python 环境，不构建 Docker 镜像。"
      )) return;
      setAlert(null);
      confirmDisconnectId = "";
      harnessBusy = true;
      harnessBusyAction = action;
      harnessBusyId = id || "__all__";
      renderHarnesses();

      try {
        const nextHarnesses = await Promise.resolve(
          onHarness({
            action,
            id,
            ...(action === "install" ? {confirm:true} : {}),
            revision: harnessState.revision,
            profile,
          }),
        );
        if (destroyed) return;
        if (nextHarnesses && typeof nextHarnesses === "object") {
          harnessState = normalizeHarnesses(nextHarnesses);
          for (const item of harnessState.items) {
            if (action === "connect" && item.id === id) {
              harnessDraftProfiles.set(item.id, item.profile);
            } else if (action === "update" && item.id === id) {
              harnessDraftProfiles.set(item.id, item.profile);
            } else if (action === "disconnect" && item.id === id) {
              harnessDraftProfiles.set(item.id, "");
            } else if (!harnessDraftProfiles.has(item.id)) {
              harnessDraftProfiles.set(item.id, item.profile);
            } else if (item.connected && !harnessDraftProfiles.get(item.id) && item.profile) {
              harnessDraftProfiles.set(item.id, item.profile);
            }
          }
        }

        const targetItem = id ? findHarness(id) : null;
        const label = targetItem ? targetItem.label : id;
        if (action === "install") {
          const ready = targetItem?.ready.includes("planner");
          setAlert(ready ? "规划 SDK 已通过检测。尚未接入时，请点击「接入」。" : "当前 Agent 服务未发现新环境，请重启服务后重检。", ready ? "ok" : "warn");
        } else if (action === "check") {
          if (targetItem) {
            const usable = usableRolesForHarness(targetItem);
            if (targetItem.connected) {
              setAlert(
                usable.length > 0
                  ? `已完成「${label}」环境检测：${usable.length}/${targetItem.roles.length} 个角色就绪。`
                  : `已完成「${label}」环境检测：暂未检测到可用角色，请查看原因与安装引导。`,
                usable.length > 0 ? "ok" : "warn",
              );
            } else {
              setAlert(
                usable.length > 0
                  ? `「${label}」环境检测通过（尚未接入），请点击「接入」完成注册。`
                  : `「${label}」暂未通过环境检测，请按外部安装引导准备环境后重检。`,
                usable.length > 0 ? "ok" : "warn",
              );
            }
          } else {
            setAlert("已完成全部 Harness 环境重检；未接入的条目需手动点击「接入」后方可在角色配置中选用。", "ok");
          }
        } else if (action === "connect") {
          catalogOpen = false;
          highlightedHarnessId = id;
          setAlert(`已接入「${label}」。可在「角色配置」中选用其就绪角色。`, "ok");
          alertBox.scrollIntoView?.({block:"nearest"});
        } else if (action === "update") {
          setAlert(`已更新「${label}」的默认模型配置。`, "ok");
        } else if (action === "disconnect") {
          setAlert(`已断开「${label}」的接入。`, "ok");
        }
      } catch (err) {
        if (destroyed) return;
        const msg = err && typeof err === "object" && "message" in err && err.message
          ? String(err.message)
          : String(err || "Harness 操作失败，请重试。");
        setAlert(msg, "bad");
      } finally {
        if (!destroyed) {
          harnessBusy = false;
          harnessBusyAction = "";
          harnessBusyId = "";
          renderHarnesses();
          renderProfileList();
          renderRoles();
          renderTabs();
        }
      }
    }

    function populateSavedModelSelect(selectEl, currentValue) {
      const opts = [];
      const noneOpt = el("option", null, savedProfiles.length > 0 ? "不指定（沿用全局默认）" : "不绑定模型（可独立使用）");
      noneOpt.value = "";
      opts.push(noneOpt);

      for (const sp of savedProfiles) {
        const namePart = sp.name || sp.id;
        const modelPart = sp.model ? ` · ${sp.model}` : "";
        const opt = el("option", null, `${namePart}${modelPart}`);
        opt.value = sp.id;
        opts.push(opt);
      }

      if (currentValue && !savedProfiles.some((sp) => sp.id === currentValue)) {
        const staleOpt = el("option", null, `已失效模型（${currentValue}）`);
        staleOpt.value = currentValue;
        opts.push(staleOpt);
      }

      selectEl.replaceChildren(...opts);
      selectEl.value = currentValue;
    }

    function buildHarnessItemCard(item, { isCatalog = false } = {}) {
      const usable = usableRolesForHarness(item);
      const isBusyThis = harnessBusy && harnessBusyId === item.id;
      const isBusyAll = harnessBusy && harnessBusyId === "__all__";
      const busyLocked = harnessBusy;
      const draftProfile = harnessDraftProfiles.has(item.id)
        ? harnessDraftProfiles.get(item.id)
        : item.profile;

      const card = el("article", isCatalog ? "ms-harness-item is-catalog" : "ms-harness-item");
      card.dataset.harnessId = item.id;
      if (highlightedHarnessId && highlightedHarnessId === item.id) {
        card.classList.add("is-highlighted");
      }

      // Card top: title + badges
      const top = el("div", "ms-harness-top");
      const titleBlock = el("div", "ms-harness-title-block");
      const nameRow = el("div", "ms-harness-name-row");
      nameRow.appendChild(el("h4", "ms-harness-name", item.label));
      if (item.version) {
        nameRow.appendChild(el("span", "ms-version-tag", formatVersionTag(item.version)));
      }
      if (item.builtin) {
        nameRow.appendChild(el("span", "ms-badge ms-badge-default", "内置"));
      }

      const statusRow = el("div", "ms-harness-status-row");
      if (item.connected) {
        if (item.roles.length > 0 && usable.length === item.roles.length) {
          statusRow.appendChild(el("span", "ms-badge ms-badge-ok", "已接入 · 全角色就绪"));
        } else if (usable.length > 0) {
          statusRow.appendChild(el("span", "ms-badge ms-badge-warn", `已接入 · ${usable.length}/${item.roles.length} 就绪`));
        } else {
          statusRow.appendChild(el("span", "ms-badge ms-badge-bad", "已接入 · 暂不可用"));
        }
      } else if (usable.length > 0) {
        statusRow.appendChild(el("span", "ms-badge ms-badge-info", "检测就绪 · 尚未接入"));
      } else {
        statusRow.appendChild(el("span", "ms-badge ms-badge-warn", "未就绪 · 不可接入"));
      }

      if (item.connected && draftProfile !== item.profile) {
        statusRow.appendChild(el("span", "ms-badge ms-badge-warn", "默认模型待更新"));
      }

      titleBlock.append(nameRow, statusRow);
      top.append(titleBlock);
      card.appendChild(top);

      // Roles matrix (supported roles vs ready intersection & failure reasons)
      const rolesWrap = el("div", "ms-harness-roles");
      if (item.roles.length === 0) {
        rolesWrap.appendChild(el("span", "ms-harness-empty-roles", "未声明支持角色"));
      } else {
        for (const rk of item.roles) {
          const isReady = item.ready.includes(rk);
          const roleChip = el("div", isReady ? "ms-role-chip is-ready" : "ms-role-chip is-unready");
          const chipIcon = svgIcon(isReady ? "check" : "alert");
          const chipTitle = el("span", "ms-role-chip-name", rk === "planner" ? "规划助手" : ROLE_META[rk].tag);
          const chipState = el("span", "ms-role-chip-state", isReady ? "就绪" : "未就绪");
          roleChip.append(chipIcon, chipTitle, chipState);
          rolesWrap.appendChild(roleChip);
        }
      }
      card.appendChild(rolesWrap);

      // Failure reasons callout (for roles in item.roles that are not ready)
      const unreadyDetails = item.roles
        .filter((rk) => !item.ready.includes(rk))
        .map((rk) => ({
          role: rk,
          label: `${ROLE_META[rk].title} (${ROLE_META[rk].tag})`,
          reason: item.reasons[rk] || "未通过环境检测，请按下方外部安装引导配置后重检",
        }));

      if (unreadyDetails.length > 0) {
        const issueBox = el("div", "ms-harness-issues");
        const issueList = el("ul", "ms-harness-issue-list");
        const reasons = new Map();
        for (const entry of unreadyDetails) {
          const labels = reasons.get(entry.reason) || [];
          labels.push(ROLE_META[entry.role].tag);
          reasons.set(entry.reason, labels);
        }
        for (const [reason, labels] of reasons) {
          const li = el("li");
          li.append(
            el("strong", null, `${labels.join(" / ")}：`),
            document.createTextNode(reason),
          );
          issueList.appendChild(li);
        }
        issueBox.appendChild(issueList);
        card.appendChild(issueBox);
      }

      if (item.guide) {
        const guideDetails = el("details", "ms-guide-box");
        const summary = el("summary", "ms-guide-summary", "查看环境要求与手动安装说明");
        const guideBody = el("div", "ms-guide-body");
        const guidePre = el("pre", "ms-guide-code", item.guide);
        const guideHint = el("p", "ms-field-hint", "安装或构建完成后，请点击下方「重检」刷新可用角色状态。");
        guideBody.append(guidePre, guideHint);
        guideDetails.append(summary, guideBody);
        card.appendChild(guideDetails);
      }

      // Default model connection binding (saved models only; empty allowed)
      const modelField = el("div", "ms-field ms-harness-model-field");
      const selectId = `msHarnessModel_${uid}_${isCatalog ? "cat" : "conn"}_${item.id}`;
      const modelLabel = el("label", "ms-field-label", "默认模型连接（仅可选已保存模型）");
      modelLabel.setAttribute("for", selectId);
      const modelSelect = el("select", "ms-select");
      modelSelect.id = selectId;
      modelSelect.disabled = busyLocked;
      populateSavedModelSelect(modelSelect, draftProfile);
      modelSelect.addEventListener("change", () => {
        harnessDraftProfiles.set(item.id, modelSelect.value);
        renderHarnesses();
      });
      modelField.append(modelLabel, modelSelect);

      if (savedProfiles.length === 0) {
        modelField.appendChild(
          el("p", "ms-field-hint", "当前尚无已保存的模型连接，可直接留空独立接入。"),
        );
      } else if (draftProfile && !findSavedProfile(draftProfile)) {
        modelField.appendChild(
          el("p", "ms-field-error", `当前绑定的模型「${draftProfile}」已不存在，请重新选择并更新。`),
        );
      }
      if (item.connected || usable.length) card.appendChild(modelField);

      // Action bar
      const actions = el("div", "ms-harness-actions");

      const checkBtn = el("button", "ms-btn ms-btn-ghost ms-btn-sm");
      checkBtn.type = "button";
      checkBtn.disabled = busyLocked;
      const checkingThis = (isBusyThis && harnessBusyAction === "check") || isBusyAll;
      checkBtn.append(
        svgIcon("refresh"),
        el("span", null, checkingThis ? "检测中…" : "重检"),
      );
      checkBtn.addEventListener("click", () => {
        runHarnessAction("check", item.id, draftProfile);
      });
      actions.appendChild(checkBtn);
      if (item.id === "jiuwenswarm" && !item.ready.includes("planner") && window.rsiLabHost?.capabilities?.assistant) {
        const install = el("button", "ms-btn ms-btn-soft ms-btn-sm",
          isBusyThis && harnessBusyAction === "install" ? "安装中，请稍候…" : "安装规划 SDK");
        install.type = "button";
        install.disabled = busyLocked;
        install.addEventListener("click", () => runHarnessAction("install", item.id));
        actions.appendChild(install);
      }

      if (item.connected) {
        const updateBtn = el("button", draftProfile !== item.profile ? "ms-btn ms-btn-soft ms-btn-sm" : "ms-btn ms-btn-ghost ms-btn-sm");
        updateBtn.type = "button";
        updateBtn.disabled = busyLocked || draftProfile === item.profile;
        updateBtn.textContent = isBusyThis && harnessBusyAction === "update" ? "更新中…" : "更新默认模型";
        updateBtn.addEventListener("click", () => {
          runHarnessAction("update", item.id, draftProfile);
        });
        actions.appendChild(updateBtn);

        if (item.builtin) {
          actions.appendChild(el("span", "ms-harness-builtin-note", "内置核心，不可断开"));
        } else {
          const disBtn = el("button", "ms-btn ms-btn-danger-ghost ms-btn-sm");
          disBtn.type = "button";
          disBtn.disabled = busyLocked;
          disBtn.append(svgIcon("close"), el("span", null, "断开"));
          disBtn.addEventListener("click", () => {
            if (busyLocked) return;
            confirmDisconnectId = confirmDisconnectId === item.id ? "" : item.id;
            renderHarnesses();
          });
          actions.appendChild(disBtn);
        }
      } else {
        const connectBtn = el("button", "ms-btn ms-btn-primary ms-btn-sm");
        connectBtn.type = "button";
        const canConnect = usable.length > 0 && !busyLocked;
        connectBtn.disabled = !canConnect;
        if (usable.length === 0) {
          connectBtn.title = "需至少一个角色通过环境检测后方可接入";
        }
        connectBtn.append(
          svgIcon("plus"),
          el("span", null, isBusyThis && harnessBusyAction === "connect" ? "接入中…" : "接入"),
        );
        connectBtn.addEventListener("click", () => {
          runHarnessAction("connect", item.id, draftProfile);
        });
        actions.appendChild(connectBtn);
      }

      card.appendChild(actions);

      // Inline disconnect confirmation bar (accessible, non-blocking)
      if (item.connected && !item.builtin && confirmDisconnectId === item.id) {
        const usedByRoles = ROLE_KEYS
          .filter((rk) => roles[rk]?.backend === item.id)
          .map((rk) => ROLE_META[rk].title);

        const confirmBar = el("div", "ms-confirm-bar");
        confirmBar.setAttribute("role", "region");
        confirmBar.setAttribute("aria-label", `确认断开 ${item.label}`);
        const msg = el(
          "p",
          "ms-confirm-text",
          usedByRoles.length > 0
            ? `「${item.label}」正被角色（${usedByRoles.join("、")}）引用，断开前请先在「角色配置」切换并保存。仍要尝试断开吗？`
            : `确定断开「${item.label}」的接入？断开后角色配置中将不可再选用，可随时从支持目录重新接入。`,
        );
        const confirmBtns = el("div", "ms-confirm-actions");
        const cancelConfirmBtn = el("button", "ms-btn ms-btn-ghost ms-btn-sm", "取消");
        cancelConfirmBtn.type = "button";
        cancelConfirmBtn.disabled = busyLocked;
        cancelConfirmBtn.addEventListener("click", () => {
          confirmDisconnectId = "";
          renderHarnesses();
        });

        const execDisconnectBtn = el("button", "ms-btn ms-btn-danger ms-btn-sm");
        execDisconnectBtn.type = "button";
        execDisconnectBtn.disabled = busyLocked;
        execDisconnectBtn.textContent = isBusyThis && harnessBusyAction === "disconnect" ? "断开中…" : "确认断开";
        execDisconnectBtn.addEventListener("click", () => {
          runHarnessAction("disconnect", item.id, "");
        });

        confirmBar.addEventListener("keydown", (evt) => {
          if (evt.key === "Escape" && !busyLocked) {
            evt.preventDefault();
            confirmDisconnectId = "";
            renderHarnesses();
          }
        });

        confirmBtns.append(cancelConfirmBtn, execDisconnectBtn);
        confirmBar.append(msg, confirmBtns);
        card.appendChild(confirmBar);
        queueMicrotask(() => {
          if (!destroyed && confirmDisconnectId === item.id) {
            cancelConfirmBtn.focus?.();
          }
        });
      }

      return card;
    }

    function renderHarnesses() {
      if (!hasHarnesses) return;

      const connectedItems = harnessState.items.filter((h) => h.connected);
      const catalogItems = harnessState.items.filter((h) => !h.connected);

      connectedCard.setAttribute("aria-busy", String(harnessBusy));
      catalogCard.setAttribute("aria-busy", String(harnessBusy));
      checkAllBtn.disabled = harnessBusy;
      const checkSpan = checkAllBtn.querySelector("span");
      if (checkSpan) {
        checkSpan.textContent = harnessBusy && harnessBusyId === "__all__" ? "检测中…" : "重新检测环境";
      }

      connectedCountChip.textContent = `${connectedItems.length} 个`;
      toggleCatalogBtn.disabled = harnessBusy;
      toggleCatalogBtn.setAttribute("aria-expanded", String(catalogOpen));
      toggleCatalogBtn.replaceChildren(
        svgIcon(catalogOpen ? "chevron" : "plus"),
        el("span", null, catalogOpen ? `收起目录 (${catalogItems.length})` : `接入 Harness (${catalogItems.length})`),
      );

      if (connectedItems.length === 0) {
        const empty = el("div", "ms-empty-profiles");
        empty.append(
          el("strong", null, "暂无已接入的 Harness"),
          el("p", null, "您可以先浏览支持目录并按安装引导完成检测后接入；模型为空也可独立接入。"),
        );
        const openBtn = el("button", "ms-btn ms-btn-soft ms-btn-sm");
        openBtn.type = "button";
        openBtn.disabled = harnessBusy;
        openBtn.append(svgIcon("plus"), el("span", null, "展开支持目录并接入"));
        openBtn.addEventListener("click", () => {
          catalogOpen = true;
          renderHarnesses();
        });
        empty.appendChild(openBtn);
        connectedGrid.replaceChildren(empty);
      } else {
        const grid = el("div", "ms-harness-grid");
        for (const item of connectedItems) {
          grid.appendChild(buildHarnessItemCard(item, { isCatalog: false }));
        }
        connectedGrid.replaceChildren(grid);
      }

      catalogCard.hidden = !catalogOpen;
      catalogCountChip.textContent = `${catalogItems.length} 项待接入`;
      if (catalogOpen) {
        if (catalogItems.length === 0) {
          const emptyCat = el("div", "ms-empty-profiles");
          emptyCat.append(
            el(
              "strong",
              null,
              harnessState.items.length === 0 ? "暂无可接入的 Harness 目录" : "所有支持的 Harness 均已接入",
            ),
            el(
              "p",
              null,
              harnessState.items.length === 0
                ? "当前宿主未返回可用的 Harness 条目，请点击「重新检测环境」或检查服务端配置。"
                : "如需调整默认模型或重检环境，请在上方已接入卡片中操作。",
            ),
          );
          catalogGrid.replaceChildren(emptyCat);
        } else {
          const grid = el("div", "ms-harness-grid");
          for (const item of catalogItems) {
            grid.appendChild(buildHarnessItemCard(item, { isCatalog: true }));
          }
          catalogGrid.replaceChildren(grid);
        }
      } else {
        catalogGrid.replaceChildren();
      }
    }

    // ---------------------------------------------------------------- render roles
    function populateProfileSelect(selectEl, currentValue, roleBackend = "") {
      const opts = [];
      const defOpt = el("option", null, getRoleDefaultProfileLabel(roleBackend));
      defOpt.value = "";
      opts.push(defOpt);

      for (const p of profiles) {
        const namePart = p.name.trim() || (p.isNew ? "新建连接" : p.id);
        const modelPart = p.model.trim() ? ` · ${p.model.trim()}` : "";
        const defTag = p.id === defaultId ? " [默认]" : "";
        const opt = el("option", null, `${namePart}${modelPart}${defTag}`);
        opt.value = p.id;
        opts.push(opt);
      }

      if (currentValue && !profiles.some((p) => p.id === currentValue)) {
        const staleOpt = el("option", null, `已失效连接（${currentValue} · 需修复）`);
        staleOpt.value = currentValue;
        opts.push(staleOpt);
      }

      selectEl.replaceChildren(...opts);
      selectEl.value = currentValue;
    }

    function appendRoleRepairBox(card, message, actionLabel, onAction) {
      const box = el("div", "ms-role-repair");
      const text = el("p", "ms-role-repair-text", message);
      box.appendChild(text);
      if (actionLabel && typeof onAction === "function") {
        const btn = el("button", "ms-btn ms-btn-soft ms-btn-sm", actionLabel);
        btn.type = "button";
        btn.disabled = saving;
        btn.addEventListener("click", onAction);
        box.appendChild(btn);
      }
      card.appendChild(box);
    }

    function buildRoleBackendSelect(roleKey, card) {
      const meta = ROLE_META[roleKey];
      const backendField = el("div", "ms-field");
      const backendId = `msRole${roleKey[0].toUpperCase()}${roleKey.slice(1)}Backend_${uid}`;
      const backendLabel = el("label", "ms-field-label", meta.backendLabel);
      backendLabel.setAttribute("for", backendId);
      const backendSelect = el("select", "ms-select");
      backendSelect.id = backendId;
      backendSelect.disabled = saving;

      const curBackend = roles[roleKey].backend;
      let backendOpts = [];
      let staleIssue = null;

      if (hasHarnesses) {
        const validHarnesses = validHarnessesFor(roleKey);
        if (roleKey === "target" || roleKey === "worker") {
          const inheritOpt = el("option", null, "跟随配方");
          inheritOpt.value = "";
          backendOpts.push(inheritOpt);
        } else if (curBackend === "") {
          const placeholderOpt = el(
            "option",
            null,
            validHarnesses.length > 0 ? "请选择已就绪后端…" : "暂无可用后端（请先接入并检测）",
          );
          placeholderOpt.value = "";
          backendOpts.push(placeholderOpt);
        }

        for (const h of validHarnesses) {
          const ver = h.version ? ` (${formatVersionTag(h.version)})` : "";
          const cliTag = roleKey === "worker" && isWorkerCliBackend(h.id) ? " · CLI 仅 agentic_mutator" : "";
          const opt = el("option", null, `${h.label}${ver}${cliTag}`);
          opt.value = h.id;
          backendOpts.push(opt);
        }

        staleIssue = roleBackendIssue(roleKey);
        if (curBackend && !validHarnesses.some((h) => h.id === curBackend)) {
          const item = findHarness(curBackend);
          const tag = !item
            ? "已失效"
            : !item.connected
              ? "未接入"
              : !item.roles.includes(roleKey)
                ? "不支持此角色"
                : "未就绪";
          const label = item ? item.label : curBackend;
          const staleOpt = el("option", null, `${label}（${tag} · 需修复）`);
          staleOpt.value = curBackend;
          staleOpt.disabled = true;
          backendOpts.push(staleOpt);
          backendSelect.classList.add("is-invalid");
        }
      } else {
        // Legacy host mode
        if (roleKey === "planner") {
          backendOpts = runtimes.map((rt) => {
            const opt = el("option", null, rt.available ? rt.label : `${rt.label}（不可用）`);
            opt.value = rt.id;
            opt.disabled = !rt.available && rt.id !== curBackend;
            return opt;
          });
          if (curBackend && !runtimes.some((rt) => rt.id === curBackend)) {
            const unknownOpt = el("option", null, curBackend);
            unknownOpt.value = curBackend;
            backendOpts.push(unknownOpt);
          }
        } else {
          const list = roleKey === "target" ? TARGET_BACKENDS : WORKER_BACKENDS;
          backendOpts = list.map((item) => {
            const opt = el("option", null, item.label);
            opt.value = item.id;
            return opt;
          });
          if (curBackend && !list.some((item) => item.id === curBackend)) {
            const customOpt = el("option", null, curBackend);
            customOpt.value = curBackend;
            backendOpts.push(customOpt);
          }
        }
      }

      backendSelect.replaceChildren(...backendOpts);
      backendSelect.value = curBackend;

      backendSelect.addEventListener("change", () => {
        roles[roleKey].backend = backendSelect.value;
        if (roleKey === "planner" && isPlannerCliBackend(roles.planner.backend)) {
          roles.planner.profile = "";
        }
        if (roleKey === "worker" && isWorkerCliBackend(roles.worker.backend)) {
          roles.worker.profile = "";
        }
        renderProfileList();
        renderRoles();
        renderTabs();
        updateDirtyUI();
      });

      backendField.append(backendLabel, backendSelect);
      card.appendChild(backendField);

      if (hasHarnesses && staleIssue) {
        const targetItem = staleIssue.harnessId ? findHarness(staleIssue.harnessId) : null;
        appendRoleRepairBox(
          card,
          staleIssue.message,
          "前往 Harness 管理",
          () => {
            switchTab("harness", {
              focusTab: true,
              openCatalog: Boolean(!targetItem || !targetItem.connected),
              highlightHarness: staleIssue.harnessId || "",
            });
          },
        );
      }
    }

    function renderRoles() {
      const cards = [];

      // 1. Planner
      if (hasPlanner) {
        const card = el("section", "ms-role-card");
        card.setAttribute("aria-label", ROLE_META.planner.aria);

        const head = el("div", "ms-role-head");
        head.append(
          el("h4", "ms-role-name", ROLE_META.planner.title),
          el("span", "ms-role-tag", ROLE_META.planner.tag),
        );
        card.appendChild(head);

        buildRoleBackendSelect("planner", card);

        if (isPlannerCliBackend(roles.planner.backend)) {
          const cliNote = el("div", "ms-cli-note");
          cliNote.append(
            el("strong", null, "CLI 管理模型："),
            document.createTextNode("Codex 使用本地 CLI 配置与凭据，不使用模型连接。"),
          );
          card.appendChild(cliNote);
        } else {
          const profField = el("div", "ms-field");
          const profId = `msRolePlannerProfile_${uid}`;
          const profLabel = el("label", "ms-field-label", "模型连接");
          profLabel.setAttribute("for", profId);
          const profSelect = el("select", "ms-select");
          profSelect.id = profId;
          profSelect.disabled = saving;
          populateProfileSelect(profSelect, roles.planner.profile, roles.planner.backend);
          const profIssue = roleProfileIssue("planner");
          if (profIssue) profSelect.classList.add("is-invalid");
          profSelect.addEventListener("change", () => {
            roles.planner.profile = profSelect.value;
            renderProfileList();
            renderRoles();
            renderTabs();
            updateDirtyUI();
          });
          profField.append(profLabel, profSelect);
          card.appendChild(profField);
          if (profIssue && hasHarnesses) {
            appendRoleRepairBox(card, profIssue.message, "前往模型管理", () => {
              switchTab("models", { focusTab: true });
            });
          }
        }

        if (!hasHarnesses) {
          const unavailableReasons = runtimes
            .filter((rt) => !rt.available && rt.reason)
            .map((rt) => `${rt.label} 不可用：${rt.reason}`);
          if (unavailableReasons.length > 0) {
            card.appendChild(el("p", "ms-role-note is-warn", unavailableReasons.join(" · ")));
          }
        }

        cards.push(card);
      }

      // 2. Target
      {
        const card = el("section", "ms-role-card");
        card.setAttribute("aria-label", ROLE_META.target.aria);

        const head = el("div", "ms-role-head");
        head.append(
          el("h4", "ms-role-name", ROLE_META.target.title),
          el("span", "ms-role-tag", ROLE_META.target.tag),
        );
        card.appendChild(head);

        buildRoleBackendSelect("target", card);

        const profField = el("div", "ms-field");
        const profId = `msRoleTargetProfile_${uid}`;
        const profLabel = el("label", "ms-field-label", "模型连接");
        profLabel.setAttribute("for", profId);
        const profSelect = el("select", "ms-select");
        profSelect.id = profId;
        profSelect.disabled = saving;
        populateProfileSelect(profSelect, roles.target.profile, roles.target.backend);
        const profIssue = roleProfileIssue("target");
        if (profIssue) profSelect.classList.add("is-invalid");
        profSelect.addEventListener("change", () => {
          roles.target.profile = profSelect.value;
          renderProfileList();
          renderRoles();
          renderTabs();
          updateDirtyUI();
        });
        profField.append(profLabel, profSelect);
        card.appendChild(profField);
        if (profIssue && hasHarnesses) {
          appendRoleRepairBox(card, profIssue.message, "前往模型管理", () => {
            switchTab("models", { focusTab: true });
          });
        }
        card.appendChild(el("p", "ms-role-note", ROLE_META.target.note));
        cards.push(card);
      }

      // 3. Worker
      {
        const card = el("section", "ms-role-card");
        card.setAttribute("aria-label", ROLE_META.worker.aria);

        const head = el("div", "ms-role-head");
        head.append(
          el("h4", "ms-role-name", ROLE_META.worker.title),
          el("span", "ms-role-tag", ROLE_META.worker.tag),
        );
        card.appendChild(head);

        buildRoleBackendSelect("worker", card);

        if (isWorkerCliBackend(roles.worker.backend)) {
          const norm = roles.worker.backend.toLowerCase();
          const cliTool = norm === "codex" ? "codex CLI" : "jiuwenswarm-process CLI";
          const cliNote = el("div", "ms-cli-note");
          cliNote.append(
            el("strong", null, "限制 · 仅 agentic_mutator 可用："),
            document.createTextNode(`由 ${cliTool} 管理模型，不使用模型连接；非 agentic_mutator 算子将按配方运行。`),
          );
          card.appendChild(cliNote);
        } else {
          const profField = el("div", "ms-field");
          const profId = `msRoleWorkerProfile_${uid}`;
          const profLabel = el("label", "ms-field-label", "模型连接");
          profLabel.setAttribute("for", profId);
          const profSelect = el("select", "ms-select");
          profSelect.id = profId;
          profSelect.disabled = saving;
          populateProfileSelect(profSelect, roles.worker.profile, roles.worker.backend);
          const profIssue = roleProfileIssue("worker");
          if (profIssue) profSelect.classList.add("is-invalid");
          profSelect.addEventListener("change", () => {
            roles.worker.profile = profSelect.value;
            renderProfileList();
            renderRoles();
            renderTabs();
            updateDirtyUI();
          });
          profField.append(profLabel, profSelect);
          card.appendChild(profField);
          if (profIssue && hasHarnesses) {
            appendRoleRepairBox(card, profIssue.message, "前往模型管理", () => {
              switchTab("models", { focusTab: true });
            });
          }
          card.appendChild(el("p", "ms-role-note", ROLE_META.worker.note));
        }

        cards.push(card);
      }

      if (hasHarnesses) {
        const issues = countRoleIssues();
        rolesStatusChip.hidden = issues === 0;
        rolesStatusChip.textContent = issues > 0 ? `${issues} 项过期配置待修复` : "";
      }

      rolesGrid.replaceChildren(...cards);
    }

    // ---------------------------------------------------------------- actions
    function addProfile() {
      if (saving) return;
      const existing = new Set(profiles.map((p) => p.id));
      const newId = generateProfileId(existing);
      const next = normalizeProfile({ id: newId, name: "", base_url: "", model: "" }, true);
      profiles.push(next);
      if (!defaultId || !profiles.some((p) => p.id === defaultId)) {
        defaultId = next.id;
      }
      seededEmptyDraft = false;
      selectedId = next.id;
      setAlert(null);
      renderProfileList();
      renderEditor();
      renderRoles();
      renderTabs();
      updateDirtyUI();
      editorInputs.name?.focus?.();
    }

    function setDefaultProfile(profileId) {
      if (saving) return;
      if (!findProfile(profileId)) return;
      defaultId = profileId;
      setAlert(null);
      renderProfileList();
      renderEditor();
      renderRoles();
      renderTabs();
      updateDirtyUI();
    }

    function deleteProfile(profileId) {
      if (saving) return;
      const target = findProfile(profileId);
      if (!target) return;

      const label = target.name.trim() || target.id;
      const roleRefs = roleReferencesFor(profileId);
      if (roleRefs.length > 0) {
        setAlert(
          `无法删除「${label}」：当前正被 ${roleRefs.join("、")} 引用，请先在「角色配置」中切换为其他连接或“沿用默认”。`,
          "warn",
        );
        return;
      }

      const harnessRefs = harnessReferencesFor(profileId);
      if (harnessRefs.length > 0) {
        setAlert(
          `无法删除「${label}」：当前正被已接入 Harness（${harnessRefs.join("、")}）设为默认模型，请先在「Harness 管理」中更换并更新。`,
          "warn",
        );
        return;
      }

      if (defaultId === profileId && profiles.length > 1) {
        setAlert(
          `无法删除「${label}」：该连接当前为默认连接，请先将其他连接设为默认后再删除。`,
          "warn",
        );
        return;
      }

      const idx = profiles.findIndex((p) => p.id === profileId);
      profiles.splice(idx, 1);
      fieldErrors.delete(profileId);

      if (defaultId === profileId) {
        defaultId = "";
      }
      if (profiles.length === 0) {
        seededEmptyDraft = false;
        selectedId = "";
      } else if (selectedId === profileId) {
        selectedId = profiles[Math.min(idx, profiles.length - 1)].id;
      }

      setAlert(null);
      renderProfileList();
      renderEditor();
      renderRoles();
      renderTabs();
      updateDirtyUI();

      if (profiles.length === 0) {
        emptyAddBtn.focus?.();
      }
    }

    function validateAll() {
      fieldErrors = new Map();
      if (!profiles.length) {
        if (hasHarnesses) switchTab("models");
        setAlert("请至少添加一个默认模型连接。仅使用 CLI 规划时，可取消并在新对话中选择后端。", "bad");
        emptyAddBtn.focus?.();
        return false;
      }

      if (seededEmptyDraft && profiles.length === 1 && isBlankNewDraft(profiles[0])) {
        const only = profiles[0];
        fieldErrors.set(only.id, {
          name: "请填写连接名称",
          base_url: "请填写服务地址 BASE_URL",
          model: "请填写模型名",
          api_key: "新建连接必须填写 API Key",
        });
        selectedId = only.id;
        if (hasHarnesses) switchTab("models");
        renderProfileList();
        renderEditor();
        setAlert("请完善默认模型连接信息后再保存。", "bad");
        editorInputs.name?.focus?.();
        return false;
      }

      let firstInvalidProfileId = "";
      let firstInvalidField = "";
      let firstErrorMessage = "";

      for (const p of profiles) {
        const errs = {};
        if (!p.name.trim()) {
          errs.name = "请填写连接名称";
        }
        const urlErr = validateHttpUrl(p.base_url);
        if (urlErr) {
          errs.base_url = urlErr;
        }
        if (!p.model.trim()) {
          errs.model = "请填写模型名";
        }
        if (p.isNew && !p.api_key.trim()) {
          errs.api_key = "新建连接必须填写 API Key";
        }

        if (Object.keys(errs).length > 0) {
          fieldErrors.set(p.id, errs);
          if (!firstInvalidProfileId) {
            firstInvalidProfileId = p.id;
            firstInvalidField = Object.keys(errs)[0];
            const label = p.name.trim() || (p.isNew ? "新建连接" : p.id);
            firstErrorMessage = `连接「${label}」存在未完成项：${errs[firstInvalidField]}`;
          }
        }
      }

      if (firstInvalidProfileId) {
        selectedId = firstInvalidProfileId;
        if (hasHarnesses) switchTab("models");
        renderProfileList();
        renderEditor();
        setAlert(firstErrorMessage, "bad");
        editorInputs[firstInvalidField]?.focus?.();
        return false;
      }

      if (profiles.length > 0 && (!defaultId || !findProfile(defaultId))) {
        if (hasHarnesses) switchTab("models");
        setAlert("请先将一个模型连接设为默认连接。", "bad");
        return false;
      }

      if (hasHarnesses) {
        for (const rk of ROLE_KEYS) {
          if (rk === "planner" && !hasPlanner) continue;
          const issue = roleBackendIssue(rk);
          if (issue) {
            switchTab("roles");
            renderRoles();
            setAlert(`${ROLE_META[rk].title} (${ROLE_META[rk].tag}) 配置需要修复：${issue.message}`, "bad");
            const domId = `msRole${rk[0].toUpperCase()}${rk.slice(1)}Backend_${uid}`;
            root.querySelector(`#${domId}`)?.focus?.();
            return false;
          }
        }
      }

      const roleChecks = [
        hasPlanner && !isPlannerCliBackend(roles.planner.backend)
          ? ["规划助手 (Planner)", roles.planner.profile, `msRolePlannerProfile_${uid}`]
          : null,
        ["优化目标 (Target)", roles.target.profile, `msRoleTargetProfile_${uid}`],
        !isWorkerCliBackend(roles.worker.backend)
          ? ["优化执行器 (Worker)", roles.worker.profile, `msRoleWorkerProfile_${uid}`]
          : null,
      ].filter(Boolean);

      for (const [roleLabel, profId, domId] of roleChecks) {
        if (profId && !findProfile(profId)) {
          if (hasHarnesses) switchTab("roles");
          setAlert(`${roleLabel} 引用了不存在的连接「${profId}」，请重新选择。`, "bad");
          root.querySelector(`#${domId}`)?.focus?.();
          return false;
        }
      }

      return true;
    }

    function buildPayload() {
      const outProfiles = profiles.map((p) => {
        const key = p.api_key.trim();
        const entry = {
          id: p.id,
          name: p.name.trim(),
          base_url: p.base_url.trim(),
          model: p.model.trim(),
        };
        if (p.hasKeyKnown) {
          entry.has_key = Boolean(p.has_key || key);
        }
        if (key) {
          entry.api_key = key;
        }
        return entry;
      });

      const outRoles = {
        planner: hasPlanner
          ? {
              backend: roles.planner.backend,
              profile: isPlannerCliBackend(roles.planner.backend) ? "" : roles.planner.profile,
            }
          : {
              backend: roles.planner.backend,
              profile: roles.planner.profile,
            },
        target: {
          backend: roles.target.backend,
          profile: roles.target.profile,
        },
        worker: {
          backend: roles.worker.backend,
          profile: isWorkerCliBackend(roles.worker.backend) ? "" : roles.worker.profile,
        },
      };

      return {
        profiles: outProfiles,
        default_id: outProfiles.length > 0 ? defaultId : "",
        roles: outRoles,
        revision,
      };
    }

    function setSavingState(nextSaving) {
      saving = nextSaving;
      saveBtn.disabled = saving;
      saveBtn.textContent = saving ? "正在保存…" : "保存设置";
      cancelBtn.disabled = saving;
      addProfileBtn.disabled = saving;
      emptyAddBtn.disabled = saving;
      root.setAttribute("aria-busy", String(saving));
      renderProfileList();
      renderEditor();
      renderRoles();
      renderTabs();
      updateDirtyUI();
    }

    async function handleSave() {
      if (saving || destroyed) return;
      setAlert(null);
      if (!validateAll()) return;

      const payload = buildPayload();
      setSavingState(true);
      try {
        const saved = await Promise.resolve(onSave(payload));
        if (destroyed) return;
        if (saved && typeof saved === "object" && typeof saved.revision === "string") {
          revision = saved.revision;
        }
        for (const p of profiles) {
          const hadInputKey = Boolean(p.api_key.trim());
          if (hadInputKey) {
            p.has_key = true;
            p.hasKeyKnown = true;
          }
          p.api_key = "";
          p.isNew = false;
          p.showKey = false;
        }
        savedProfiles = profiles.map((p) => ({
          id: p.id,
          name: p.name.trim(),
          model: p.model.trim(),
        }));
        seededEmptyDraft = false;
        baseline = canonicalSnapshot(profiles, defaultId, roles, hasPlanner, seededEmptyDraft);
        if (hasHarnesses) {
          renderHarnesses();
          setAlert("模型与角色设置已保存。", "ok");
        }
      } catch (err) {
        if (destroyed) return;
        const msg = err && typeof err === "object" && "message" in err && err.message
          ? String(err.message)
          : String(err || "保存失败，请检查配置后重试。");
        setAlert(msg, "bad");
      } finally {
        if (!destroyed) {
          setSavingState(false);
        }
      }
    }

    // ---------------------------------------------------------------- wire events
    addProfileBtn.addEventListener("click", addProfile);
    emptyAddBtn.addEventListener("click", addProfile);
    saveBtn.addEventListener("click", handleSave);
    cancelBtn.addEventListener("click", () => {
      if (saving || destroyed) return;
      onCancel();
    });

    // Initial render
    renderAlert();
    renderProfileList();
    renderEditor();
    if (hasHarnesses) renderHarnesses();
    renderRoles();
    renderTabs();
    updateDirtyUI();

    return {
      isDirty() {
        return isDirty();
      },
      destroy() {
        if (destroyed) return;
        destroyed = true;
        host.replaceChildren();
      },
    };
  }

  window.rsiModelSettings = { mount };
})();
