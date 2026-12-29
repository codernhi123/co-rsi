// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Unified /api/experiment-assistant transport, stream, and session store shared by agent.js and experiment-assistant.js.
(() => {
  const endpoint = "/api/experiment-assistant";
  const listeners = new Set();
  const conversations = new Map();
  const rt = () => (typeof window !== "undefined" && window.rsiLabApp) || globalThis;
  const api = (...args) => rt().api(...args);
  const post = (...args) => rt().post(...args);

  function host() {
    return typeof window !== "undefined" ? window.rsiLabHost : undefined;
  }

  function isStandalone() {
    return host()?.runtime === "standalone";
  }

  function beeEnabled() {
    const app = rt();
    return Boolean(typeof app.assistantEnabled === "function" && app.assistantEnabled());
  }

  function storage() {
    return rt().labStorage || null;
  }

  function jobKey(root) {
    const app = rt();
    if (typeof app.assistantJobKey === "function") return app.assistantJobKey(root);
    return "rsiLabExperimentAssistant:" + root;
  }

  function storedJobId(root) {
    const store = storage();
    if (!store || !root) return "";
    return store.getItem(jobKey(root)) || "";
  }

  function rememberJob(root, jobId) {
    const store = storage();
    if (!store || !root || !jobId) return;
    store.setItem(jobKey(root), jobId);
  }

  function setConversation(root, id, messages) {
    if (!root || !Array.isArray(messages)) return;
    const normalized = [];
    for (const entry of messages) {
      if (!entry || typeof entry !== "object") continue;
      const role = entry.role || (entry.user ? "user" : "assistant");
      const text = String(entry.text || "");
      const status = String(entry.status || (entry.streaming ? "streaming" : ""));
      const steps = Array.isArray(entry.steps)
        ? entry.steps
            .filter((st) => st && typeof st === "object")
            .map((st) => ({
              label: String(st.label || st.title || ""),
              status: String(st.status || ""),
            }))
        : [];
      normalized.push({ role, text, status, steps });
    }
    conversations.set(`${root}:${id}`, normalized);
  }

  function getConversation(root, id) {
    if (!root) return [];
    return conversations.get(`${root}:${id}`) || [];
  }

  function clearJob(root, source = "") {
    const store = storage();
    if (store && root) store.removeItem(jobKey(root));
    if (root) {
      const prefix = `${root}:`;
      for (const key of conversations.keys()) {
        if (key.startsWith(prefix)) conversations.delete(key);
      }
      publish(root, null, source, true, []);
    }
  }

  function publish(root, job, source = "", cleared = false, messages) {
    if (Array.isArray(messages) && root && job?.id) {
      setConversation(root, job.id, messages);
    }
    for (const listener of listeners) {
      try {
        listener({ root, job, source, cleared, messages });
      } catch {
        // Subscriber errors must not break transport propagation.
      }
    }
  }

  function helpText(text, job) {
    if (!isStandalone()) return "";
    const question = text
      .trim()
      .replace(/[？?。！!]+$/, "")
      .trim()
      .toLowerCase();
    if (
      ![
        "我能说什么",
        "我可以说什么",
        "我能问什么",
        "我可以问什么",
        "你能做什么",
        "你能做什么呢",
        "你能干什么",
        "你可以做什么",
        "怎么用",
        "帮助",
        "help",
        "/help",
      ].includes(question)
    )
      return "";
    if (job?.run_name)
      return "可以问「进度」「目前有什么问题」「Token 用量」。停止和恢复需要在实验页确认。新建对话可以规划其他实验。";
    if (job?.status === "review")
      return "当前方案尚未启动。你可以问「这个方案怎么评估」，或说「把 Token 预算改为 50000」。核对后再确认运行。";
    return "可以问「有哪些模板」「GEPA 是怎么工作的」，也可以说「帮我设计一个 SearchQA 实验」。确认方案后才会启动实验。";
  }

  function commitJob(root, job, source = "", options = {}) {
    if (!root || !job?.id) return;
    if (options.remember !== false) rememberJob(root, job.id);
    const cached = getConversation(root, job.id);
    let messages = options.messages;
    if (!messages && job.history?.length) {
      const last = job.history.at(-1);
      if (job.history.length > cached.length) messages = job.history;
      else if (job.status !== "planning" && cached.at(-1)?.status === "streaming" && last.role === "assistant") {
        messages = [...cached.slice(0, -1), last];
      } else if (job.status !== "planning" && cached.at(-1)?.role === "user" && last.role === "assistant") {
        // Local help and progress replies only exist in the browser.
        messages = [...cached, last];
      }
    }
    publish(root, job, source, false, messages);
  }

  function subscribe(listener) {
    if (typeof listener !== "function") return () => {};
    listeners.add(listener);
    return () => listeners.delete(listener);
  }

  async function fetchStatus(root, id) {
    const query = new URLSearchParams({ root, id });
    return api(`${endpoint}?${query}`);
  }

  async function submitPlan(payload) {
    return post(endpoint, { ...payload, action: "plan" });
  }

  async function changeRole(payload) {
    return post(endpoint, { ...payload, action: "role" });
  }

  async function startExperiment(payload) {
    return post(endpoint, { ...payload, action: "start", confirm: true });
  }

  function openStream(root, id, handlers = {}) {
    if (!isStandalone() || typeof EventSource !== "function" || !root || !id) return null;
    const params = new URLSearchParams({ root, id });
    let source;
    try {
      source = new EventSource(`${endpoint}/stream?${params}`);
    } catch {
      return null;
    }
    const handle = {
      source,
      key: `${root}:${id}`,
      closed: false,
      close() {
        if (handle.closed) return;
        handle.closed = true;
        try {
          source.close();
        } catch {
          // Ignore already-closed EventSource errors.
        }
      },
    };
    const handleFrame = (event, isDone) => {
      if (handle.closed) return;
      let payload;
      try {
        payload = JSON.parse(event.data || "{}");
      } catch {
        return;
      }
      if (!payload || typeof payload !== "object") return;
      if (isDone) handle.close();
      if (typeof handlers.onFrame === "function") handlers.onFrame(payload, isDone);
    };
    source.addEventListener("state", (event) => handleFrame(event, false));
    source.addEventListener("done", (event) => handleFrame(event, true));
    source.addEventListener("error", () => {
      if (handle.closed) return;
      handle.close();
      if (typeof handlers.onError === "function") handlers.onError();
    });
    return handle;
  }

  function closeStream(handle) {
    if (handle && typeof handle.close === "function") handle.close();
  }

  window.rsiAssistantStore = {
    endpoint,
    isStandalone,
    beeEnabled,
    helpText,
    storedJobId,
    rememberJob,
    clearJob,
    setConversation,
    getConversation,
    subscribe,
    publish,
    commitJob,
    fetchStatus,
    submitPlan,
    changeRole,
    startExperiment,
    openStream,
    closeStream,
  };
})();
