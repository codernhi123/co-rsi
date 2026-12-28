// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Floating bee shortcut wired to the shared window.rsiAssistantStore.
// Visible on non-agent pages whenever the assistant is enabled; shares the same session with #/agent.
(() => {
  const rt = () => (typeof window !== "undefined" && window.rsiLabApp) || globalThis;
  const $ = (...args) => rt().$(...args);
  const api = (...args) => rt().api(...args);
  const post = (...args) => rt().post(...args);
  const toast = (...args) => rt().toast(...args);
  const assistantEnabled = () => rt().assistantEnabled();
  const assistantJobKey = (root) => rt().assistantJobKey(root);
  const currentRoute = () => rt().currentRoute();
  const runRoute = (name) => rt().runRoute(name);
  const bee = $("experimentBee");
  const dialog = $("experimentAssistant");
  const form = $("assistantForm");
  const prompt = $("assistantPrompt");
  const status = $("assistantStatus");
  const review = $("assistantReview");
  const feedback = $("assistantFeedback");
  const reviseButton = $("assistantRevise");
  const planButton = $("assistantPlan");
  const runButton = $("assistantRun");
  const newButton = $("assistantNew");
  const openHomeLink = $("assistantOpenHome");
  const conversation = $("assistantConversation");
  const messagesList = $("assistantMessages");
  const anchorKey = "rsiLabExperimentBee";
  let position;
  let drag;
  let suppressPointerClick = false;
  let job;
  let timer;
  let pending = false;
  let restoring = false;
  let retryId = "";
  let activeRoot = "";
  let revision = 0;

  if (!bee || !dialog || !form || !prompt || !status) return;

  function store() {
    return typeof window !== "undefined" ? window.rsiAssistantStore : null;
  }

  function beeVisible() {
    const shared = store();
    if (shared && typeof shared.beeEnabled === "function") return shared.beeEnabled();
    return Boolean(assistantEnabled());
  }

  try {
    position = JSON.parse(rt().labStorage.getItem(anchorKey) || "null");
  } catch {
    position = null;
  }

  function moveBee(x, y) {
    const { width, height } = bee.getBoundingClientRect();
    const margin = 10;
    const left = Math.min(Math.max(x, margin), Math.max(margin, innerWidth - width - margin));
    const top = Math.min(Math.max(y, margin), Math.max(margin, innerHeight - height - margin));
    bee.style.left = left + "px";
    bee.style.top = top + "px";
    bee.style.right = "auto";
    bee.style.bottom = "auto";
    position = { left, top };
  }

  function updateRoute() {
    bee.hidden = !beeVisible() || currentRoute().page === "agent";
    if (bee.hidden && dialog.open) dialog.close();
    if (!bee.hidden && Number.isFinite(position?.left) && Number.isFinite(position?.top)) {
      moveBee(position.left, position.top);
    }
  }

  bee.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || drag) return;
    const bounds = bee.getBoundingClientRect();
    suppressPointerClick = false;
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY, left: bounds.left, top: bounds.top };
    bee.setPointerCapture(event.pointerId);
  });

  bee.addEventListener("pointermove", (event) => {
    if (drag?.id !== event.pointerId) return;
    const dx = event.clientX - drag.x;
    const dy = event.clientY - drag.y;
    if (!drag.moved && Math.hypot(dx, dy) < 5) return;
    drag.moved = true;
    moveBee(drag.left + dx, drag.top + dy);
  });

  function endDrag(event) {
    if (drag?.id !== event.pointerId) return;
    suppressPointerClick = Boolean(drag.moved);
    if (drag.moved) rt().labStorage.setItem(anchorKey, JSON.stringify(position));
    if (bee.hasPointerCapture(event.pointerId)) bee.releasePointerCapture(event.pointerId);
    drag = null;
  }

  bee.addEventListener("pointerup", endDrag);
  bee.addEventListener("pointercancel", endDrag);
  window.addEventListener("resize", updateRoute);
  window.addEventListener("hashchange", updateRoute);
  window.addEventListener("rsi-lab-ready", updateRoute);
  updateRoute();

  function setStatus(message, invalid = false) {
    status.hidden = !message;
    status.textContent = message || "";
    status.dataset.invalid = String(invalid);
  }

  function standalone() {
    return Boolean(store()?.isStandalone?.());
  }

  function updateButtons() {
    const planning = restoring || job?.status === "planning";
    const reviewed = job?.status === "review";
    planButton.disabled = pending || planning;
    if (newButton) newButton.hidden = !retryId || pending || restoring;
    runButton.disabled = pending;
    runButton.hidden = !reviewed;
    const apply = $("assistantApply");
    if (apply) {
      apply.hidden = !standalone() || !reviewed || !job?.form || currentRoute().page !== "new";
      apply.disabled = pending;
    }
    review.hidden = !reviewed;
    $("assistantRevision").hidden = standalone() || !job?.can_revise;
    if (standalone()) {
      planButton.textContent = retryId ? "重试加载会话" : "发送";
      prompt.placeholder = job?.run_name ? "输入「进度」或「我能说什么」…" : "描述任务需求，或继续补充修改意见…";
      const backend =
        job?.planner_runtime ||
        window.rsiAgent?.plannerOptions?.(activeRoot)?.planner_runtime ||
        rt().state.modelConfig?.roles?.planner?.backend ||
        window.rsiLabHost?.capabilities?.planners?.default;
      $("assistantHarness").textContent =
        { jiuwenswarm: "JiuwenSwarm", liteagent: "LiteAgent" }[backend] || backend || "";
    }
    feedback.disabled = pending || planning;
    reviseButton.disabled = pending || !feedback.value.trim();
    prompt.disabled = pending || planning || Boolean(retryId);
    if (openHomeLink) {
      if (standalone()) openHomeLink.textContent = job?.run_name ? "查看实验进度 ↗" : "进入 Co-RSI Agent ↗";
      openHomeLink.hidden = !assistantEnabled();
      const id = job?.id || retryId;
      openHomeLink.href = id ? `#/agent/${id}` : "#/agent";
    }
  }

  function renderSummary(summary) {
    const counts = summary.counts;
    const budget = summary.token_limit == null ? "未设上限" : Number(summary.token_limit).toLocaleString("zh-CN");
    const rows = [
      ["数据集 / 场景", summary.dataset],
      ["优化对象", summary.optimization_object === "artifact" ? "产物" : "Harness"],
      ["Harness 底座", { liteagent: "LiteAgent", jiuwenswarm: "JiuwenSwarm" }[summary.backend] || summary.backend],
      ["方法", summary.method?.toUpperCase() || "沿用模板"],
      ["计划轮数", summary.round_limit || null],
      ["每周期轮数", summary.rounds_per_epoch || null],
      ["最大尝试次数", summary.max_attempts],
      [
        "Train / Validation / Test",
        counts ? [counts.train, counts.val ?? counts.gate, counts.test ?? counts.sealed].join(" / ") : null,
      ],
      ["Token 预算", budget],
      ["费用上限", summary.cost_limit],
      ["模型", summary.model],
      ["任务模板", summary.template],
    ];
    const terms = [];
    for (const [label, value] of rows) {
      if (value == null || value === "") continue;
      const key = document.createElement("dt");
      const detail = document.createElement("dd");
      key.textContent = label;
      detail.textContent = String(value);
      terms.push(key, detail);
    }
    $("assistantSummary").replaceChildren(...terms);
  }

  function clearConversation() {
    if (messagesList) messagesList.replaceChildren();
    if (conversation) conversation.hidden = true;
  }

  function renderConversation(result, cachedMessages) {
    if (!conversation || !messagesList) return;
    const entries = [];
    if (Array.isArray(cachedMessages) && cachedMessages.length > 0) {
      for (const entry of cachedMessages) {
        if (!entry || typeof entry !== "object") continue;
        const role = entry.role === "user" || entry.user ? "user" : "assistant";
        const text = String(entry.text || "").trim();
        const stepLabels = Array.isArray(entry.steps)
          ? entry.steps.map((st) => String(st?.label || st?.title || "").trim()).filter(Boolean)
          : [];
        const display = text || stepLabels.join(" · ");
        if (!display) continue;
        entries.push({ role, text: display });
      }
    } else if (result && typeof result === "object") {
      if (Array.isArray(result.events) && result.events.length > 0) {
        const eventText = result.events
          .map((ev) => String(ev ?? "").trim())
          .filter((label) => label && !/^(message|thought|status|usage)(?: · |$)/.test(label))
          .join("\n");
        if (eventText) entries.push({ role: "assistant", text: eventText });
      }
      const bodyText = String(result.reply || result.stream?.reply || result.message || "").trim();
      if (bodyText && !entries.some((item) => item.text === bodyText)) {
        entries.push({ role: "assistant", text: bodyText });
      }
    }
    const items = entries.map((entry) => {
      const item = document.createElement("li");
      item.className = `assistant-msg assistant-msg-${entry.role}`;
      const roleNode = document.createElement("div");
      roleNode.className = "assistant-msg-role";
      roleNode.textContent = entry.role === "user" ? "你" : standalone() ? "Co-RSI Agent" : "入口助手";
      const textNode = document.createElement("p");
      textNode.className = "assistant-msg-text";
      textNode.textContent = entry.text;
      item.appendChild(roleNode);
      item.appendChild(textNode);
      return item;
    });
    messagesList.replaceChildren(...items);
    conversation.hidden = items.length === 0;
    conversation.scrollTop = conversation.scrollHeight;
  }

  function renderJob(result, cachedMessages) {
    job = result;
    const shared = store();
    renderConversation(
      result,
      Array.isArray(cachedMessages) ? cachedMessages : shared?.getConversation?.(activeRoot, result?.id),
    );
    setStatus(
      standalone() && result.history?.length && result.status !== "planning" && result.status !== "failed"
        ? ""
        : result.message,
      result.status === "failed",
    );
    if (result.status === "review") {
      if (result.summary) renderSummary(result.summary);
      $("assistantYaml").textContent = result.preview || "";
    }
    updateButtons();
    clearTimeout(timer);
    if (dialog.open && result.status === "planning") {
      timer = setTimeout(() => refresh(result.id), 1600);
    }
  }

  async function refresh(id) {
    const request = revision;
    const root = activeRoot;
    try {
      const shared = store();
      const result = shared
        ? await shared.fetchStatus(root, id, "bee")
        : await api("/api/experiment-assistant?" + new URLSearchParams({ root, id }));
      if (request !== revision || !dialog.open || root !== rt().state.root) return;
      if (standalone() && result.id !== id) throw new Error("返回的会话与当前任务不一致。");
      restoring = false;
      shared?.commitJob?.(root, result, "bee", { remember: true });
      renderJob(result);
    } catch (error) {
      if (request !== revision || !dialog.open || root !== rt().state.root) return;
      restoring = false;
      job = null;
      retryId = standalone() ? id : "";
      setStatus(retryId ? `会话加载失败，请重试。${error.message}` : error.message, true);
      updateButtons();
    }
  }

  function resetConversation() {
    clearTimeout(timer);
    revision++;
    pending = false;
    restoring = false;
    retryId = "";
    job = null;
    feedback.value = "";
    $("assistantSummary").replaceChildren();
    $("assistantYaml").textContent = "";
    clearConversation();
    setStatus("");
    updateButtons();
  }

  newButton?.addEventListener("click", () => {
    if (!retryId || pending || activeRoot !== rt().state.root) return;
    store().clearJob(activeRoot, "bee");
    resetConversation();
    prompt.focus();
  });

  store()?.subscribe?.(({ root, job: updated, source, cleared, messages }) => {
    if (source === "bee" || root !== activeRoot) return;
    if (cleared) {
      resetConversation();
      return;
    }
    if (!updated?.id || !dialog.open) return;
    if (job && job.id !== updated.id) return;
    // A shared update supersedes any status read started before it, including a reopen of the same job.
    if (!pending) revision++;
    restoring = false;
    retryId = "";
    renderJob(updated, messages || store()?.getConversation?.(activeRoot, updated.id));
  });

  openHomeLink?.addEventListener("click", () => {
    if (dialog.open) dialog.close();
  });

  bee.addEventListener("click", (event) => {
    if (suppressPointerClick && event.detail) {
      suppressPointerClick = false;
      return;
    }
    if (!rt().state.root || !rt().state.catalog) {
      toast("请先连接 CO-RSI 平台目录", "warn");
      return;
    }
    if (activeRoot !== rt().state.root) {
      activeRoot = rt().state.root;
      prompt.value = "";
      resetConversation();
    } else if (pending) {
      // Closing the dialog does not cancel a submitted plan, revision or launch.
      dialog.showModal();
      return;
    }
    const shared = store();
    const id = shared ? shared.storedJobId(activeRoot) : rt().labStorage.getItem(assistantJobKey(activeRoot));
    retryId = "";
    restoring = Boolean(standalone() && id && job?.id !== id);
    if (!id) {
      job = null;
      feedback.value = "";
      clearConversation();
      setStatus("");
    } else if (job?.id !== id) {
      job = null;
      feedback.value = "";
      setStatus("正在加载方案…");
    }
    revision++;
    updateButtons();
    renderConversation(job, shared?.getConversation?.(activeRoot, id));
    dialog.showModal();
    if (id) refresh(id);
  });

  $("assistantClose").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (dialog.open) return;
    clearTimeout(timer);
    if (!pending) revision++;
    if (!bee.hidden) bee.focus();
  });

  prompt.addEventListener("input", () => {
    if (standalone() || !job || job.status === "planning") return;
    const shared = store();
    if (shared) shared.clearJob(activeRoot, "bee");
    else rt().labStorage.removeItem(assistantJobKey(activeRoot));
    resetConversation();
  });

  function finishRequest(request) {
    if (request !== revision) return;
    pending = false;
    updateButtons();
  }

  async function sendStandalone(text, root) {
    const shared = store();
    const request = ++revision;
    const current = job;
    const id = current?.id || "";
    const name = current?.run_name;
    const agent = window.rsiAgent;
    const before = shared.getConversation(root, id);
    pending = true;
    updateButtons();
    try {
      const intent = agent?.conversationIntent(text, current) || { answer: shared.helpText(text, current) };
      let answer = intent.answer;
      if (intent.action) {
        answer = "请点「查看实验进度」，在实验页确认停止或恢复。当前实验未变更。";
      } else if (intent.progress) {
        setStatus("正在读取实验记录…");
        answer = name + " · " + (await agent.readProgress(root, name));
      }
      if (request !== revision || root !== rt().state.root) return;
      if (answer) {
        const messages = [...before, { role: "user", text }, { role: "assistant", text: answer }];
        shared.setConversation(root, id, messages);
        renderConversation(current, messages);
        setStatus("");
      } else {
        const payload = { root, prompt: text };
        if (current?.can_revise) Object.assign(payload, { id, revision: current.revision });
        else Object.assign(payload, agent?.plannerOptions?.(root));
        setStatus("正在提交需求…");
        const result = await shared.submitPlan(payload, "bee");
        if (request !== revision || root !== rt().state.root) return;
        const messages = [...(result.id === id || !id ? before : []), { role: "user", text }];
        if (result.status !== "planning") messages.push({ role: "assistant", text: result.reply || result.message });
        shared.commitJob(root, result, "bee", { messages });
        renderJob(result, messages);
        rt().state.lastViewedRun = null;
        $("agentLink").href = "#/agent";
      }
      if (prompt.value.trim() === text) prompt.value = "";
    } catch (error) {
      if (request === revision && root === rt().state.root) setStatus(error.message, true);
    } finally {
      finishRequest(request);
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (activeRoot !== rt().state.root || restoring || pending) return;
    if (retryId) {
      const id = retryId;
      retryId = "";
      restoring = true;
      setStatus("正在加载会话…");
      updateButtons();
      await refresh(id);
      return;
    }
    const description = prompt.value.trim();
    if (!description || job?.status === "planning") return;
    const root = activeRoot;
    if (standalone()) {
      await sendStandalone(description, root);
      return;
    }
    pending = true;
    revision++;
    const request = revision;
    job = null;
    setStatus("正在提交实验需求…");
    updateButtons();
    try {
      const shared = store();
      const result = shared
        ? await shared.submitPlan({ root, prompt: description }, "bee")
        : await post("/api/experiment-assistant", { root, action: "plan", prompt: description });
      if (!shared && result?.id) rt().labStorage.setItem(assistantJobKey(root), result.id);
      if (root === rt().state.root && request === revision) {
        const prev = shared?.getConversation?.(root, result?.id) || [];
        const replyText = String(result?.reply || result?.message || "").trim();
        const messages = [...prev, { role: "user", text: description }];
        if (replyText) messages.push({ role: "assistant", text: replyText });
        shared?.commitJob?.(root, result, "bee", { remember: true, messages });
        renderJob(result, messages);
      }
    } catch (error) {
      if (request === revision) setStatus(error.message, true);
    } finally {
      finishRequest(request);
    }
  });

  feedback.addEventListener("input", updateButtons);
  reviseButton.addEventListener("click", async () => {
    const instruction = feedback.value.trim();
    if (!instruction || pending || !job?.can_revise || activeRoot !== rt().state.root) return;
    pending = true;
    revision++;
    const request = revision;
    const root = activeRoot;
    updateButtons();
    setStatus("正在把修改意见发给原会话…");
    try {
      const shared = store();
      const result = shared
        ? await shared.submitPlan({ root, id: job.id, revision: job.revision, prompt: instruction }, "bee")
        : await post("/api/experiment-assistant", {
            root,
            action: "plan",
            id: job.id,
            revision: job.revision,
            prompt: instruction,
          });
      if (request === revision && root === rt().state.root) {
        feedback.value = "";
        const prev = shared?.getConversation?.(root, result?.id) || [];
        const replyText = String(result?.reply || result?.message || "").trim();
        const messages = [...prev, { role: "user", text: instruction }];
        if (replyText) messages.push({ role: "assistant", text: replyText });
        shared?.commitJob?.(root, result, "bee", { remember: true, messages });
        renderJob(result, messages);
      }
    } catch (error) {
      if (request === revision) setStatus(error.message, true);
    } finally {
      finishRequest(request);
    }
  });

  $("assistantApply")?.addEventListener("click", async () => {
    if (pending || !job?.form || job.status !== "review" || activeRoot !== rt().state.root) return;
    const chosen = job;
    const request = ++revision;
    pending = true;
    updateButtons();
    try {
      const latest = await store().fetchStatus(activeRoot, chosen.id);
      if (!dialog.open || activeRoot !== rt().state.root || job !== chosen) return;
      if (latest.id !== chosen.id || latest.revision !== chosen.revision || latest.status !== "review") {
        throw new Error("方案已变化，请重新核对。");
      }
      if (!window.confirm("用这份方案替换新建实验表单？应用后不会启动实验。")) return;
      rt().applyAssistantPlan(latest);
      dialog.close();
      toast("已应用到表单，尚未启动实验。", "ok");
    } catch (error) {
      if (request === revision) setStatus(error.message, true);
    } finally {
      finishRequest(request);
    }
  });

  runButton.addEventListener("click", async () => {
    if (pending || job?.status !== "review" || activeRoot !== rt().state.root) return;
    if (standalone() && !window.confirm("确认按当前方案启动实验？运行会使用已配置的模型和预算。")) return;
    const root = activeRoot;
    const request = ++revision;
    pending = true;
    updateButtons();
    setStatus("正在启动已确认的实验…");
    try {
      const shared = store();
      const result = shared
        ? await shared.startExperiment({ root: activeRoot, id: job.id, revision: job.revision }, "bee")
        : await post("/api/experiment-assistant", {
            root: activeRoot,
            action: "start",
            id: job.id,
            revision: job.revision,
            confirm: true,
          });
      if (request !== revision || root !== rt().state.root || result.id !== job?.id) return;
      shared?.commitJob?.(root, result, "bee", { remember: true });
      renderJob(result);
      if (dialog.open) dialog.close();
      location.hash = standalone() ? `#/agent/${result.id}` : runRoute(result.run_name);
    } catch (error) {
      if (request === revision) setStatus(error.message, true);
    } finally {
      finishRequest(request);
    }
  });
})();
