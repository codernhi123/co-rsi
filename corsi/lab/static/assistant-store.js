// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Unified /api/experiment-assistant transport, stream, and session store shared by agent.js and experiment-assistant.js.
(() => {
  const endpoint = "/api/experiment-assistant";
  const listeners = new Set();
  const conversations = new Map();
  const timelines = new Map();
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

  function threadQuery(root, id) {
    const after = timelines.get(`${root}:${id}`)?.seq || 0;
    return new URLSearchParams({ root, id, after_seq: String(after) });
  }

  function newStream() {
    return { text: "", reasoning: "", lengths: { text: 0, reasoning: 0 } };
  }

  function appendDelta(stream, { field = "text", offset, delta }) {
    if (field !== "text" && field !== "reasoning") return false;
    if (offset !== 0 && offset !== stream.lengths[field]) return false;
    // Python offsets count Unicode code points, including astral characters as one.
    stream[field] = offset === 0 ? delta : stream[field] + delta;
    stream.lengths[field] = offset + [...delta].length;
    return true;
  }

  function mergeEvents(root, id, job) {
    if (!Array.isArray(job?.conversation_events) || job.id !== id) return job;
    const key = `${root}:${id}`;
    const timeline = timelines.get(key) || { seq: 0, messages: [], steps: [], stream: newStream() };
    if (job.last_seq < timeline.seq && timeline.latest) return timeline.latest;
    function reset() {
      timelines.delete(key);
      throw new Error("对话记录不连续，请重新加载");
    }
    for (const event of job.conversation_events) {
      if (event.thread_id !== id) reset();
      if (event.seq <= timeline.seq) continue;
      if (event.seq !== timeline.seq + 1) reset();
      const data = event.payload;
      if (event.kind === "tool_step") timeline.steps = data.steps;
      if (event.kind === "harness_switched") {
        timeline.messages.push({ role: "harness_switched", text: data.text });
      }
      if (event.kind === "user_message") {
        timeline.stream = newStream();
        timeline.steps = [];
        timeline.messages.push({ role: "user", text: data.text });
      } else if (event.kind === "assistant_message" && typeof data.text === "string") {
        timeline.messages.push({ role: "assistant", text: data.text, steps: timeline.steps });
        timeline.stream = newStream();
        timeline.steps = [];
      } else if (event.kind === "assistant_message" && typeof data.delta === "string") {
        if (!appendDelta(timeline.stream, data)) reset();
      }
      timeline.seq = event.seq;
    }
    if (job.last_seq != null && job.last_seq !== timeline.seq) reset();
    const result = { ...job, history: timeline.messages.slice() };
    if (job.stream?.incremental) {
      const { text, reasoning } = timeline.stream;
      result.steps = timeline.steps;
      result.stream = { seq: job.stream.seq, text, reasoning, steps: timeline.steps };
    }
    // A late poll must not replace a newer decision or a completed SSE response.
    delete result.conversation_events;
    timeline.latest = result;
    timelines.set(key, timeline);
    return result;
  }

  async function fetchStatus(root, id) {
    const data = await api(`${endpoint}?${threadQuery(root, id)}`);
    return mergeEvents(root, id, data);
  }

  async function listThreads(root) {
    const query = new URLSearchParams({ root });
    const scope =
      window.rsiLabHost?.runtime === "standalone" && window.rsiLabHost.frontendRoot ? "&scope=registered" : "";
    const [data, listing] = await Promise.all([
      api("/api/assistant/threads?" + query),
      api("/api/runs?light=1&" + query + scope).catch(() => null),
    ]);
    const projects =
      Array.isArray(listing?.projects) && listing.projects.length
        ? listing.projects
        : Array.isArray(data?.projects)
          ? data.projects
          : [];
    return { ...data, currentRoot: root, runs: listing?.runs || [], projects, runsUnavailable: !listing };
  }

  async function deleteThread(root, id) {
    await post("/api/assistant/threads/delete", { root, id });
    timelines.delete(`${root}:${id}`);
    conversations.delete(`${root}:${id}`);
    if (storedJobId(root) === id) clearJob(root, "agent");
  }

  async function submitPlan(payload) {
    return post(endpoint, { ...payload, action: "plan" });
  }

  async function changeRole(payload) {
    return post(endpoint, { ...payload, action: "role" });
  }

  function pendingProposal(job) {
    const card = job?.action_proposal;
    if (card?.status !== "pending" || card.thread_id !== job.id || !card.proposal_id) return null;
    return { ...card, action: card.action.replace(/^run_/, "") };
  }

  function switchPlanner(root, job, selection) {
    return post("/api/assistant/switch", { root, id: job.id, revision: job.revision, ...selection });
  }

  function undoDraft(root, job) {
    return post("/api/assistant/drafts/undo", {
      root,
      id: job.id,
      revision: job.revision,
      base_sha256: job.draft_sha256,
    });
  }

  function proposeControl(root, job, action) {
    const target = job.id
      ? { id: job.id, revision: job.revision }
      : { run_name: job.run_name, experiment_uid: job.experiment_uid ?? "" };
    return post("/api/assistant/proposals", { root, ...target, action });
  }

  function decideProposal(root, job, card, approve, ack) {
    const current = pendingProposal(job);
    if (!current || current.proposal_id !== card?.proposal_id || current.action !== card.action)
      throw new Error("操作已变化，请重新核对。");
    if (approve && current.requires_host_auth_ack && ack !== true) throw new Error("请先确认宿主机计费风险。");
    const decision = approve ? "approve" : "reject";
    return post(`/api/assistant/proposals/${encodeURIComponent(current.proposal_id)}/${decision}`, {
      root,
      id: job.id,
      host_auth_ack: approve && ack === true,
    });
  }

  // Only create known elements. Model output and logs never become HTML.
  function inlineMarkdown(parent, text) {
    const parts = /\x60([^\x60\n]+)\x60|\*\*([^*\n]+)\*\*|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/gi;
    let offset = 0;
    for (const match of text.matchAll(parts)) {
      parent.append(text.slice(offset, match.index));
      const node = document.createElement(match[1] ? "code" : match[2] ? "strong" : "a");
      if (match[4]) {
        node.href = match[4];
        node.target = "_blank";
        node.rel = "noopener noreferrer";
      }
      if (match[2]) inlineMarkdown(node, match[2]);
      else node.textContent = match[1] || match[3];
      parent.appendChild(node);
      offset = match.index + match[0].length;
    }
    parent.append(text.slice(offset));
  }

  function tableCells(line) {
    const source = line.trim();
    const cells = [];
    let start = 0;
    // Escaped pipes and pipes in inline code belong to the current cell.
    for (const match of source.matchAll(/\\.|\x60[^\x60]+\x60|\|/g)) {
      if (match[0] !== "|") continue;
      if (match.index > 0) cells.push(source.slice(start, match.index).trim());
      start = match.index + 1;
    }
    if (!start) return [];
    if (start < source.length) cells.push(source.slice(start).trim());
    return cells;
  }

  function markdownTable(lines, index) {
    const separator = lines[index + 1];
    if (!separator?.includes("|") || !separator.includes("-")) return null;
    const rules = tableCells(separator);
    if (!rules.length || !rules.every((rule) => /^:?-+:?$/.test(rule))) return null;
    const header = tableCells(lines[index]);
    if (header.length !== rules.length) return null;
    const wrapper = document.createElement("div");
    wrapper.className = "assistant-table";
    const table = document.createElement("table");
    wrapper.appendChild(table);
    const addRow = (section, cells, tag) => {
      const row = document.createElement("tr");
      for (const [column, value] of cells.entries()) {
        const cell = document.createElement(tag);
        if (tag === "th") cell.scope = "col";
        const rule = rules[column];
        if (rule.endsWith(":")) cell.style.textAlign = rule.startsWith(":") ? "center" : "right";
        inlineMarkdown(cell, value.replaceAll("\\|", "|"));
        row.appendChild(cell);
      }
      section.appendChild(row);
    };
    addRow(table.createTHead(), header, "th");
    const body = table.createTBody();
    let next = index + 2;
    while (next < lines.length && lines[next].includes("|") && !/^\s*```/.test(lines[next])) {
      const cells = tableCells(lines[next]);
      if (cells.length !== rules.length) break;
      addRow(body, cells, "td");
      next++;
    }
    return { wrapper, next };
  }

  function renderMarkdown(target, text) {
    target.classList.add("assistant-markdown");
    const blocks = [];
    let list;
    let code;
    const lines = text.split(/\r?\n/);
    for (let index = 0; index < lines.length; index++) {
      const line = lines[index];
      if (/^\s*```/.test(line)) {
        if (code) code = null;
        else {
          list = null;
          const pre = document.createElement("pre");
          code = document.createElement("code");
          pre.appendChild(code);
          blocks.push(pre);
        }
      } else if (code) {
        code.append(line + "\n");
      } else {
        const item = line.match(/^\s*(?:[-*+]|(\d+)[.)])\s+(.+)/);
        if (item) {
          const tag = item[1] ? "ol" : "ul";
          if (list?.localName !== tag) {
            list = document.createElement(tag);
            if (item[1]) list.start = Number(item[1]);
            blocks.push(list);
          }
          const row = document.createElement("li");
          inlineMarkdown(row, item[2]);
          list.appendChild(row);
          continue;
        }
        list = null;
        if (!line.trim()) continue;
        const table = line.includes("|") && markdownTable(lines, index);
        if (table) {
          blocks.push(table.wrapper);
          index = table.next - 1;
          continue;
        }
        const heading = line.match(/^(#{1,6})\s+(.+)/);
        const node = document.createElement(heading ? "h4" : line.startsWith("> ") ? "blockquote" : "p");
        inlineMarkdown(node, heading?.[2] || line.replace(/^> /, ""));
        blocks.push(node);
      }
    }
    target.replaceChildren(...blocks);
  }

  function streamContent(rawText) {
    const raw = String(rawText || "");
    // Keep ordinary fenced examples visible. Only withhold the planner's machine-readable envelope.
    const index = raw.search(/(?:^|\n)\s*(?:```(?:json)?\s*)?\{\s*(?:"(?:base|question|answer|max_attempts)"\s*:|$)/i);
    return index < 0
      ? { text: raw, generatingPlan: false }
      : { text: raw.slice(0, index).trimEnd(), generatingPlan: true };
  }

  function cancelGeneration(root, id, revision) {
    return post(endpoint, { root, id, revision, action: "cancel" });
  }

  function openStream(root, id, handlers = {}) {
    if (!isStandalone() || typeof EventSource !== "function" || !root || !id) return null;
    const params = threadQuery(root, id);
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
      let job;
      try {
        job = mergeEvents(root, id, payload);
      } catch {
        handle.close();
        handlers.onError?.();
        return;
      }
      if (typeof handlers.onFrame === "function") handlers.onFrame(job, isDone);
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
    listThreads,
    deleteThread,
    submitPlan,
    changeRole,
    pendingProposal,
    proposeControl,
    undoDraft,
    switchPlanner,
    decideProposal,
    renderMarkdown,
    streamContent,
    cancelGeneration,
    openStream,
    closeStream,
  };
})();
