// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
(() => {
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
  const endpoint = "/api/experiment-assistant";
  const anchorKey = "rsiLabExperimentBee";
  let position;
  let drag;
  let suppressPointerClick = false;
  let job;
  let timer;
  let pending = false;
  let activeRoot = "";
  let revision = 0;

  try {
    position = JSON.parse(labStorage.getItem(anchorKey) || "null");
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
    bee.hidden = !assistantEnabled() || currentRoute().page !== "new";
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
    if (drag.moved) labStorage.setItem(anchorKey, JSON.stringify(position));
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

  function updateButtons() {
    const planning = job?.status === "planning";
    const reviewed = job?.status === "review";
    planButton.disabled = pending || planning;
    runButton.disabled = pending;
    runButton.hidden = !reviewed;
    review.hidden = !reviewed;
    $("assistantRevision").hidden = !job?.can_revise;
    feedback.disabled = pending || planning;
    reviseButton.disabled = pending || !feedback.value.trim();
    prompt.disabled = pending || planning;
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
      ["Train / Validation / Test", counts ? [counts.train, counts.val ?? counts.gate, counts.test ?? counts.sealed].join(" / ") : null],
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

  function renderJob(result) {
    job = result;
    setStatus(result.message, result.status === "failed");
    if (result.status === "review") {
      renderSummary(result.summary);
      $("assistantYaml").textContent = result.preview;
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
      const query = new URLSearchParams({ root, id });
      const result = await api(endpoint + "?" + query);
      if (request === revision && dialog.open && root === state.root) renderJob(result);
    } catch (error) {
      if (request !== revision || !dialog.open) return;
      job = null;
      setStatus(error.message, true);
      updateButtons();
    }
  }

  bee.addEventListener("click", (event) => {
    if (suppressPointerClick && event.detail) {
      suppressPointerClick = false;
      return;
    }
    if (!state.root || !state.catalog) {
      toast("请先连接 CO-RSI 平台目录", "warn");
      return;
    }
    if (activeRoot !== state.root) {
      activeRoot = state.root;
      job = null;
      prompt.value = "";
      feedback.value = "";
      setStatus("");
    }
    revision++;
    updateButtons();
    dialog.showModal();
    const id = labStorage.getItem(assistantJobKey(activeRoot));
    if (id) refresh(id);
  });

  $("assistantClose").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    clearTimeout(timer);
    if (!pending) revision++;
    if (!bee.hidden) bee.focus();
  });

  prompt.addEventListener("input", () => {
    if (!job || job.status === "planning") return;
    job = null;
    feedback.value = "";
    revision++;
    labStorage.removeItem(assistantJobKey(activeRoot));
    setStatus("");
    updateButtons();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const description = prompt.value.trim();
    if (!description || pending || job?.status === "planning") return;
    const root = activeRoot;
    pending = true;
    revision++;
    const request = revision;
    job = null;
    setStatus("正在提交实验需求…");
    updateButtons();
    try {
      const result = await post(endpoint, { root, action: "plan", prompt: description });
      labStorage.setItem(assistantJobKey(root), result.id);
      if (root === state.root && request === revision) renderJob(result);
    } catch (error) {
      if (request === revision) setStatus(error.message, true);
    } finally {
      pending = false;
      updateButtons();
    }
  });

  feedback.addEventListener("input", updateButtons);
  reviseButton.addEventListener("click", async () => {
    const instruction = feedback.value.trim();
    if (!instruction || pending || !job?.can_revise || activeRoot !== state.root) return;
    pending = true;
    revision++;
    const request = revision;
    const root = activeRoot;
    updateButtons();
    setStatus("正在把修改意见发给原会话…");
    try {
      const result = await post(endpoint, { root, action: "plan", id: job.id,
        revision: job.revision, prompt: instruction });
      if (request === revision && root === state.root) {
        feedback.value = "";
        renderJob(result);
      }
    } catch (error) {
      if (request === revision) setStatus(error.message, true);
    } finally {
      pending = false;
      updateButtons();
    }
  });

  runButton.addEventListener("click", async () => {
    if (pending || job?.status !== "review" || activeRoot !== state.root) return;
    pending = true;
    updateButtons();
    setStatus("正在启动已确认的实验…");
    try {
      const result = await post(endpoint, { root: activeRoot, action: "start", id: job.id,
        revision: job.revision, confirm: true });
      renderJob(result);
      if (dialog.open) dialog.close();
      location.hash = runRoute(result.run_name);
    } catch (error) {
      setStatus(error.message, true);
    } finally {
      pending = false;
      updateButtons();
    }
  });
})();
