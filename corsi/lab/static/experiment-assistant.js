// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Floating experiment assistant dialog wired to /api/interactive/*.
(() => {
  const bee = $("experimentBee");
  const dialog = $("experimentAssistant");
  const form = $("assistantForm");
  const prompt = $("assistantPrompt");
  const status = $("assistantStatus");
  const review = $("assistantReview");
  const summary = $("assistantSummary");
  const yamlBox = $("assistantYaml");
  const revision = $("assistantRevision");
  const feedback = $("assistantFeedback");
  const reviseButton = $("assistantRevise");
  const runButton = $("assistantRun");
  const endpoint = "/api/interactive";
  let pending = false;

  if (!bee || !dialog || !form || !prompt || !status) return;

  function setStatus(text, invalid = false) {
    status.textContent = text || "";
    status.hidden = !text;
    status.dataset.invalid = invalid ? "true" : "false";
  }

  async function requestJson(method, path, body) {
    const init = { method, headers: {} };
    if (body !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    try {
      const resp = await fetch(`${endpoint}${path}`, init);
      const data = await resp.json().catch(() => ({ success: false, error: `HTTP ${resp.status}` }));
      return { status: resp.status, ok: resp.ok && data.success !== false, data };
    } catch (error) {
      return {
        status: 0,
        ok: false,
        data: { success: false, error: (error && error.message) || "网络请求失败" },
      };
    }
  }

  async function ensureSession() {
    const current = await requestJson("GET", "/status");
    if (current.ok && current.data.active) return true;
    const res = await requestJson("POST", "/start", { inject_corsi_mcp: true });
    if (!res.ok) {
      setStatus(res.data.error || "无法启动交互会话", true);
      return false;
    }
    return true;
  }

  async function sendTurn(text) {
    if (pending || !text) return;
    pending = true;
    setStatus("正在通过交互会话处理…");
    try {
      if (!(await ensureSession())) return;
      const res = await requestJson("POST", "/turn", { text });
      if (res.status === 409) {
        setStatus("当前会话繁忙，请稍后重试。", true);
        return;
      }
      if (!res.ok) {
        setStatus(res.data.error || "请求失败", true);
        return;
      }
      setStatus("已完成");
      if (review && summary && yamlBox) {
        review.hidden = false;
        const dt = document.createElement("dt");
        dt.textContent = "会话回复";
        const dd = document.createElement("dd");
        dd.textContent = res.data.output_text || "";
        summary.replaceChildren(dt, dd);
        yamlBox.textContent = res.data.recipe_sha256 ? `recipe sha256: ${res.data.recipe_sha256}` : "";
      }
      if (revision) revision.hidden = false;
    } finally {
      pending = false;
    }
  }

  function updateRoute() {
    bee.hidden = !assistantEnabled() || currentRoute().page !== "new";
    if (bee.hidden && dialog.open) dialog.close();
  }

  window.addEventListener("hashchange", updateRoute);
  updateRoute();
  bee.addEventListener("click", () => {
    if (dialog.open) dialog.close();
    else dialog.showModal();
  });
  $("assistantClose")?.addEventListener("click", () => dialog.close());
  if (runButton) runButton.hidden = true;
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    sendTurn(prompt.value.trim());
  });
  reviseButton?.addEventListener("click", () => {
    if (feedback?.value.trim()) sendTurn(feedback.value.trim());
  });
})();
