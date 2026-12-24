// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Interactive assistant page backed exclusively by /api/interactive/*.
window.rsiAgent = (() => {
  const API_BASE = "/api/interactive";
  const BOOLEAN_ATTRS = new Set(["disabled", "checked", "selected", "readonly", "hidden"]);
  let mounted = null;
  let currentRoot = "";
  let sessionState = {
    active: false,
    sessionId: null,
    activeRunId: null,
    busy: false,
    savingRecipe: false,
    hostManaged: false,
    harness: "liteagent",
    messages: [],
    recipe: { attached: false, path: "", sha256: "", content: "", draft: "" },
    recipeConflict: "",
    switchDraft: "",
    runDirDraft: "",
    chatDraft: "",
    error: "",
    records: null,
  };

  async function requestJson(method, path, body) {
    const init = { method, headers: {} };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    try {
      const resp = await fetch(`${API_BASE}${path}`, init);
      let data = {};
      try {
        data = await resp.json();
      } catch {
        data = { success: false, error: `HTTP ${resp.status}` };
      }
      return { status: resp.status, ok: resp.ok && data.success !== false, data };
    } catch (error) {
      return {
        status: 0,
        ok: false,
        data: { success: false, error: (error && error.message) || "网络请求失败" },
      };
    }
  }

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [key, value] of Object.entries(attrs)) {
        if (key === "className") node.className = value;
        else if (key === "textContent") node.textContent = value;
        else if (key.startsWith("on") && typeof value === "function") {
          node.addEventListener(key.slice(2).toLowerCase(), value);
        } else if (BOOLEAN_ATTRS.has(key) || typeof value === "boolean") {
          if (key === "readonly") node.readOnly = Boolean(value);
          else node[key] = Boolean(value);
        } else if (value !== undefined && value !== null) {
          node.setAttribute(key, String(value));
        }
      }
    }
    for (const child of children) {
      if (child == null) continue;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  async function syncStatus() {
    const res = await requestJson("GET", "/status");
    if (!res.ok) {
      sessionState.error = res.data.error || "无法获取会话状态";
      render();
      return;
    }
    sessionState.active = Boolean(res.data.active);
    sessionState.sessionId = res.data.session_id || null;
    sessionState.activeRunId = res.data.active_run_id || null;
    sessionState.busy = Boolean(res.data.busy);
    sessionState.hostManaged = Boolean(res.data.host_managed);
    sessionState.harness = res.data.harness || "liteagent";
    if (res.data.recipe?.attached) {
      sessionState.recipe.attached = true;
      sessionState.recipe.path = res.data.recipe.path || "";
      sessionState.recipe.sha256 = res.data.recipe.sha256 || "";
    }
    render();
  }

  async function ensureStarted(recipePath) {
    if (sessionState.active) return true;
    const payload = { inject_corsi_mcp: true };
    if (recipePath) payload.recipe_path = recipePath;
    const res = await requestJson("POST", "/start", payload);
    if (res.status === 409) {
      sessionState.error = "当前会话正在处理上一条请求，请稍候。";
      render();
      return false;
    }
    if (!res.ok) {
      sessionState.error = res.data.error || "启动交互会话失败";
      render();
      return false;
    }
    sessionState.active = true;
    sessionState.sessionId = res.data.session_id || null;
    sessionState.activeRunId = res.data.active_run_id || null;
    sessionState.hostManaged = Boolean(res.data.host_managed ?? sessionState.hostManaged);
    sessionState.harness = res.data.harness || sessionState.harness;
    if (res.data.recipe) {
      sessionState.recipe.attached = true;
      sessionState.recipe.path = res.data.recipe.path || "";
      sessionState.recipe.sha256 = res.data.recipe.sha256 || "";
    }
    return true;
  }

  async function sendTurn(text) {
    const prompt = String(text || "").trim();
    if (!prompt || sessionState.busy) return;
    sessionState.busy = true;
    sessionState.error = "";
    sessionState.messages.push({ role: "user", text: prompt, events: [] });
    render();
    try {
      const ready = await ensureStarted();
      if (!ready) return;
      const res = await requestJson("POST", "/turn", { text: prompt });
      if (res.status === 409) {
        sessionState.error = "当前会话繁忙，请等待上一轮完成。";
        return;
      }
      if (!res.ok) {
        sessionState.error = res.data.error || "对话请求失败";
        return;
      }
      sessionState.sessionId = res.data.session_id || sessionState.sessionId;
      sessionState.activeRunId = res.data.active_run_id || sessionState.activeRunId;
      sessionState.messages.push({
        role: "assistant",
        text: res.data.output_text || "",
        events: Array.isArray(res.data.events) ? res.data.events : [],
        stopReason: res.data.stop_reason || "end_turn",
      });
      if (res.data.recipe_changed) {
        await loadRecipe();
      } else if (res.data.recipe_sha256) {
        sessionState.recipe.sha256 = res.data.recipe_sha256;
      }
    } finally {
      sessionState.busy = false;
      render();
    }
  }

  async function switchHarness(commandText) {
    if (sessionState.hostManaged) return;
    const raw = String(commandText || "").trim();
    if (!raw || sessionState.busy) return;
    const command = raw.split(/\s+/).filter(Boolean);
    sessionState.busy = true;
    sessionState.error = "";
    render();
    try {
      const res = await requestJson("POST", "/switch", {
        command,
        harness: command[0],
        inject_corsi_mcp: true,
      });
      if (!res.ok) {
        sessionState.error = res.data.error || "切换 Harness 失败";
        return;
      }
      sessionState.active = true;
      sessionState.sessionId = res.data.session_id || null;
      sessionState.harness = res.data.harness || command[0];
    } finally {
      sessionState.busy = false;
      render();
    }
  }

  async function loadRecipe(attachPath) {
    sessionState.error = "";
    sessionState.recipeConflict = "";
    if (attachPath) {
      const attached = await requestJson("POST", "/recipe", { recipe_path: attachPath });
      if (!attached.ok) {
        sessionState.error = attached.data.error || "绑定 recipe.yaml 失败";
        render();
        return;
      }
      sessionState.recipe = {
        attached: true,
        path: attached.data.path || attachPath,
        sha256: attached.data.sha256 || "",
        content: attached.data.content || "",
        draft: attached.data.content || "",
      };
      render();
      return;
    }
    const res = await requestJson("GET", "/recipe");
    if (!res.ok) {
      sessionState.error = res.data.error || "读取 recipe.yaml 失败";
      render();
      return;
    }
    if (!res.data.attached) {
      sessionState.recipe = { attached: false, path: "", sha256: "", content: "", draft: "" };
    } else {
      const nextContent = res.data.content || "";
      sessionState.recipe = {
        attached: true,
        path: res.data.path || "",
        sha256: res.data.sha256 || "",
        content: nextContent,
        draft: nextContent,
      };
    }
    render();
  }

  async function saveRecipe(content) {
    if (!sessionState.recipe.attached || !sessionState.recipe.sha256 || sessionState.savingRecipe) return;
    sessionState.savingRecipe = true;
    sessionState.error = "";
    sessionState.recipeConflict = "";
    render();
    try {
      const res = await requestJson("POST", "/recipe", {
        expected_sha256: sessionState.recipe.sha256,
        content,
      });
      if (res.status === 409) {
        sessionState.recipeConflict = "配方文件已被外部修改（哈希冲突），请点击「重新加载」合并后再保存。";
        return;
      }
      if (!res.ok) {
        sessionState.error = res.data.error || "保存 recipe.yaml 失败";
        return;
      }
      sessionState.recipe.sha256 = res.data.sha256 || "";
      const savedText = res.data.content ?? content;
      sessionState.recipe.content = savedText;
      sessionState.recipe.draft = savedText;
    } finally {
      sessionState.savingRecipe = false;
      render();
    }
  }

  async function loadRecords(runDir) {
    const target = String(runDir || "").trim();
    if (!target) return;
    sessionState.error = "";
    const res = await requestJson("GET", `/records?run_dir=${encodeURIComponent(target)}&limit=50`);
    if (!res.ok) {
      sessionState.error = res.data.error || "读取运行记录失败";
      render();
      return;
    }
    sessionState.records = res.data;
    render();
  }

  async function closeSession() {
    if (!sessionState.active && !sessionState.busy) return;
    sessionState.busy = true;
    render();
    try {
      const res = await requestJson("POST", "/close", {});
      if (!res.ok) {
        sessionState.error = res.data.error || "关闭会话失败";
        return;
      }
      sessionState.active = false;
      sessionState.sessionId = null;
      sessionState.error = "";
    } finally {
      sessionState.busy = false;
      render();
    }
  }

  function render() {
    if (!mounted) return;
    const idleHint = sessionState.hostManaged
      ? "未启动（发送首条消息连接 JiuwenSwarm 原生助手）"
      : "未启动（发送首条消息自动启动 LiteAgent ACP）";
    const statusLabel = sessionState.busy
      ? "处理中…"
      : sessionState.active
        ? `已连接 (${sessionState.harness})`
        : idleHint;

    const header = el(
      "div",
      { className: "interactive-header" },
      el("h2", { textContent: sessionState.hostManaged ? "CO-RSI 交互助手 (JiuwenSwarm)" : "CO-RSI 交互助手 (ACP)" }),
      el("span", { className: "meta", textContent: statusLabel }),
      el(
        "button",
        { type: "button", className: "btn ghost small", disabled: !sessionState.active && !sessionState.busy, onClick: closeSession },
        "关闭会话",
      ),
    );

    const errorBanner = sessionState.error
      ? el("p", { className: "meta", role: "alert", textContent: sessionState.error })
      : null;

    const transcript = el("div", { className: "interactive-transcript" });
    for (const msg of sessionState.messages) {
      const bubble = el("article", { className: `interactive-msg interactive-${msg.role}` });
      bubble.appendChild(el("strong", { textContent: msg.role === "user" ? "你" : "助手" }));
      bubble.appendChild(el("pre", { textContent: msg.text }));
      if (Array.isArray(msg.events) && msg.events.length) {
        const details = el("details", null, el("summary", { textContent: `执行事件 (${msg.events.length})` }));
        const list = el("pre", {
          textContent: msg.events.map((ev) => `[${ev.kind}] ${JSON.stringify(ev.payload)}`).join("\n"),
        });
        details.appendChild(list);
        bubble.appendChild(details);
      }
      transcript.appendChild(bubble);
    }

    const input = el("textarea", {
      rows: 3,
      placeholder: "输入自然语言需求，例如：检查当前工作区并帮我规划 SearchQA 实验。",
      disabled: sessionState.busy,
      onInput: (ev) => {
        sessionState.chatDraft = ev.target.value;
      },
    });
    input.value = sessionState.chatDraft;
    const chatForm = el(
      "form",
      {
        className: "interactive-form",
        onSubmit: (ev) => {
          ev.preventDefault();
          const text = input.value;
          sessionState.chatDraft = "";
          sendTurn(text);
        },
      },
      input,
      el(
        "button",
        { type: "submit", className: "btn primary", disabled: sessionState.busy },
        sessionState.busy ? "发送中…" : "发送",
      ),
    );

    let switchRow = null;
    if (!sessionState.hostManaged) {
      const switchInput = el("input", {
        type: "text",
        placeholder: "可选：外部 ACP 命令（如 codex-acp）",
        onInput: (ev) => {
          sessionState.switchDraft = ev.target.value;
        },
      });
      switchInput.value = sessionState.switchDraft;
      switchRow = el(
        "div",
        { className: "interactive-switch" },
        switchInput,
        el(
          "button",
          { type: "button", className: "btn ghost small", disabled: sessionState.busy, onClick: () => switchHarness(switchInput.value) },
          "切换 Harness",
        ),
      );
    }

    const recipePathInput = el("input", {
      type: "text",
      value: sessionState.recipe.path,
      placeholder: "工作区内 recipe.yaml 路径",
      onInput: (ev) => {
        sessionState.recipe.path = ev.target.value;
      },
    });
    recipePathInput.value = sessionState.recipe.path;
    const recipeEditor = el("textarea", {
      rows: 8,
      placeholder: "绑定 recipe.yaml 后可在此手动编辑（expected_sha256 CAS 防覆盖）。",
      onInput: (ev) => {
        sessionState.recipe.draft = ev.target.value;
      },
    });
    recipeEditor.value = sessionState.recipe.draft;

    const recipeSection = el(
      "section",
      { className: "interactive-recipe" },
      el("h3", { textContent: "Recipe 双模编辑 (CAS)" }),
      el(
        "div",
        null,
        recipePathInput,
        el("button", { type: "button", className: "btn ghost small", onClick: () => loadRecipe(recipePathInput.value) }, "绑定/加载"),
        el("button", { type: "button", className: "btn ghost small", disabled: !sessionState.recipe.attached, onClick: () => loadRecipe() }, "重新加载"),
        el(
          "button",
          {
            type: "button",
            className: "btn primary small",
            disabled: !sessionState.recipe.attached || sessionState.savingRecipe,
            onClick: () => saveRecipe(recipeEditor.value),
          },
          sessionState.savingRecipe ? "保存中…" : "保存",
        ),
      ),
      sessionState.recipe.sha256
        ? el("p", { className: "meta", textContent: `sha256: ${sessionState.recipe.sha256.slice(0, 12)}` })
        : null,
      sessionState.recipeConflict
        ? el("p", { className: "meta", role: "alert", textContent: sessionState.recipeConflict })
        : null,
      recipeEditor,
    );

    const runDirInput = el("input", {
      type: "text",
      placeholder: "工作区内运行目录（如 local_runs/...）",
      onInput: (ev) => {
        sessionState.runDirDraft = ev.target.value;
      },
    });
    runDirInput.value = sessionState.runDirDraft;
    const recordsSection = el(
      "section",
      { className: "interactive-records" },
      el("h3", { textContent: "运行归档切片查询" }),
      el(
        "div",
        null,
        runDirInput,
        el("button", { type: "button", className: "btn ghost small", onClick: () => loadRecords(runDirInput.value) }, "查询"),
      ),
      sessionState.records
        ? el("pre", { textContent: JSON.stringify(sessionState.records, null, 2) })
        : null,
    );

    mounted.replaceChildren(
      header,
      ...(errorBanner ? [errorBanner] : []),
      transcript,
      chatForm,
      ...(switchRow ? [switchRow] : []),
      recipeSection,
      recordsSection,
    );
  }

  function enter(root) {
    currentRoot = root || "";
    const page = document.getElementById("agentPage");
    if (!page) return;
    if (!mounted) {
      mounted = document.createElement("div");
      mounted.className = "interactive-shell";
      page.replaceChildren(mounted);
    }
    void currentRoot;
    render();
    syncStatus();
  }

  function leave() {
    mounted = null;
  }

  return { enter, leave };
})();
