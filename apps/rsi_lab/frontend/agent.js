// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// The assistant owns the plan; Lab owns execution. Neither is advanced by the canvas.
window.rsiAgent = (() => {
  const endpoint = "/api/experiment-assistant";
  const cases = [
    {
      title: "昇腾算子 RSI",
      matches: name => /cannbench/i.test(name),
      prompt: "用 CANNBench 评测昇腾算子，优化 Ascend C 实现，在保持正确性的前提下提高性能。先演进 3 轮。",
    },
    {
      title: "推理引擎流量回放",
      matches: name => /vllm|推理引擎/i.test(name) && /replay|流量回放/i.test(name),
      prompt: "优化推理引擎的批调度策略，使用流量回放评测延迟约束下的有效吞吐，先演进 3 轮。",
    },
    {
      title: "BFCL · Harness-Model 协同演进",
      matches: name => /bfcl/i.test(name) && /harness[-_+ ]*model|hybrid|协同演进/i.test(name),
      prompt: "用 BFCL 评测工具调用，按 Harness 优化、模型训练、联合复验三个阶段协同演进。",
    },
  ];
  const KNOWN_HARNESS_LABELS = {
    liteagent: "LiteAgent",
    jiuwenswarm: "JiuwenSwarm",
    codex: "Codex",
    workswarm: "WorkSwarm",
  };
  let session;
  let view;
  let timer;
  let suspended = false;

  function getHarnessesState() {
    const h = state.harnesses;
    return h && typeof h === "object" && Array.isArray(h.items) ? h : null;
  }

  function harnessLabel(harnesses, id) {
    if (!id) return "";
    const matched = harnesses?.items?.find((item) => item && item.id === id);
    if (matched?.label) return matched.label;
    return KNOWN_HARNESS_LABELS[String(id).toLowerCase()] || id;
  }

  function isHarnessReady(item, role) {
    return Boolean(
      item &&
      typeof item === "object" &&
      item.connected === true &&
      Array.isArray(item.ready) &&
      item.ready.includes(role) &&
      (!Array.isArray(item.roles) || item.roles.includes(role))
    );
  }

  function isHarnessConnected(harnesses, id, role = "") {
    if (!harnesses || !id) return false;
    const item = harnesses.items.find((row) => row && row.id === id);
    if (role) return isHarnessReady(item, role);
    return Boolean(item && item.connected === true && Array.isArray(item.ready) && item.ready.length > 0);
  }

  function harnessReason(harnesses, id, role) {
    const item = harnesses?.items?.find((row) => row && row.id === id);
    if (!item) return "尚未接入";
    if (item.reasons && typeof item.reasons[role] === "string" && item.reasons[role]) {
      return item.reasons[role];
    }
    return item.connected ? `当前不可用于 ${role}` : "尚未接入";
  }

  function buildPlannerRuntimes(harnesses, lockedRuntime = "") {
    if (!harnesses) {
      return window.rsiLabHost?.capabilities?.planners?.runtimes || [];
    }
    const readyList = harnesses.items
      .filter((item) => item && typeof item.id === "string" && item.id && isHarnessReady(item, "planner"))
      .map((item) => ({
        id: item.id,
        label: item.label || harnessLabel(harnesses, item.id),
        available: true,
        reason: "",
        profile: typeof item.profile === "string" ? item.profile : "",
        guide: typeof item.guide === "string" ? item.guide : "",
        version: typeof item.version === "string" ? item.version : "",
      }));
    if (lockedRuntime) {
      const matched = readyList.find((item) => item.id === lockedRuntime);
      if (matched) return [matched];
      return [{
        id: lockedRuntime,
        label: harnessLabel(harnesses, lockedRuntime),
        available: false,
        reason: harnessReason(harnesses, lockedRuntime, "planner"),
        profile: "",
        guide: harnesses.items.find((row) => row && row.id === lockedRuntime)?.guide || "",
        lockedOnly: true,
      }];
    }
    return readyList;
  }

  function resolveProfileSelection({ override = "", roleProfile = "", harnessProfile = "", defaultId = "", profiles = [] }) {
    const list = Array.isArray(profiles) ? profiles : [];
    const hasProfiles = list.length > 0;
    const isValid = (id) => Boolean(id) && (!hasProfiles || list.some((p) => p.id === id));
    const find = (id) => list.find((p) => p.id === id) || null;

    if (override) {
      return { id: override, source: "override", profile: find(override) };
    }
    if (isValid(roleProfile)) {
      return { id: roleProfile, source: "role", profile: find(roleProfile) };
    }
    if (isValid(harnessProfile)) {
      return { id: harnessProfile, source: "harness", profile: find(harnessProfile) };
    }
    if (isValid(defaultId)) {
      return { id: defaultId, source: "global", profile: find(defaultId) };
    }
    return { id: "", source: "", profile: null };
  }

  function detectUnconnectedHarnessIntent(text, harnesses) {
    if (!harnesses) return null;
    const raw = String(text || "").trim();
    if (!raw) return null;

    // Never intercept questions, status/progress inquiries, or negated directives.
    if (/[？?]\s*$/.test(raw)) return null;
    if (/(?:进度|进展|状态|用量|到哪|是否完成|跑完了吗)/.test(raw)) return null;
    if (/(?:什么是|是什么|什么意思|有什么区别|和.{1,20}区别|怎么接入|如何接入|怎么安装|如何安装|怎么配置|如何配置|为什么|为何|支持.{0,16}吗|可以用.{0,16}吗|能用.{0,16}吗|有没有|介绍一下|说明一下)/.test(raw)) {
      return null;
    }

    const targets = [
      { id: "jiuwenswarm", regex: /jiuwen[\s_-]?swarm/gi, defaultLabel: "JiuwenSwarm" },
      { id: "codex", regex: /(?<![a-z0-9_])codex(?![a-z0-9_])/gi, defaultLabel: "Codex" },
    ];

    const clauses = raw.split(/[，,。；;\n]+/).map((part) => part.trim()).filter(Boolean);
    const negationBefore = /(?:不|别|勿|未|没|非|不要|不用|别用|无需|不需要|不使用|不能用|禁用|禁止|排除|除开|除了|instead\s+of|not|don't|do\s+not|never|without|avoid)\s*(?:去|想|打算|准备|尝试)?\s*(?:使用|用|选|选用|采用|切换[到为]?|让)?\s*(?:我的|本地)?\s*$/i;
    const negationAfter = /^\s*(?:不可用|不行|不用|除外|以外)/;
    const questionClause = /(?:^|\s)(?:请问|能否|可否|是否|为什么|为何|怎么|如何)\b|[吗呢？?]$/;
    const prefixUse = /(?:用|使用|采用|启用|选择|选用|改用|换用|切换[到为]?|指定|设为|设置为|配置为|以|让|请用|帮我用|通过|基于|优化|use|using|with|via|switch\s+to|run\s+with|select)\s*(?:我的|本地)?\s*$/i;
    const rolePrefix = /(?:planner|target|worker|规划助手|优化目标|优化执行器|后端|底座)\s*(?:用|使用|选|选用|设为|设置为|改为|切换[到为]?|为|是|:|：|=)\s*$/i;
    const suffixUse = /^\s*(?:的\s*(?:harness|底座|后端|架构)|(?:作为|做|当|充当|担任)\s*(?:planner|target|worker|规划|助手|目标|执行器|后端|底座)|(?:来|去)?(?:规划|优化|演进|运行|跑|评测|执行|生成|修改|做|进行))/i;

    for (const target of targets) {
      for (const clause of clauses) {
        if (questionClause.test(clause)) continue;
        target.regex.lastIndex = 0;
        let match;
        while ((match = target.regex.exec(clause)) !== null) {
          const before = clause.slice(Math.max(0, match.index - 28), match.index);
          const after = clause.slice(match.index + match[0].length, match.index + match[0].length + 28);
          if (negationBefore.test(before) || negationAfter.test(after)) continue;
          if (prefixUse.test(before) || rolePrefix.test(before) || suffixUse.test(after)) {
            const item = harnesses.items.find((row) => row && row.id === target.id);
            const role = /(?:worker|优化执行器)/i.test(clause) ? "worker"
              : /(?:planner|规划助手)/i.test(clause) ? "planner"
              : /(?:target|优化对象|底座)/i.test(clause) || /优化\s*$/.test(before) || /^\s*的?\s*harness/i.test(after)
                ? "target" : "";
            if (isHarnessConnected(harnesses, target.id, role)) continue;
            return {
              id: target.id,
              role,
              label: item?.label || target.defaultLabel,
              guide: typeof item?.guide === "string" ? item.guide : "",
              reason: item?.connected ? harnessReason(harnesses, target.id, role) : "尚未接入",
            };
          }
        }
      }
    }
    return null;
  }

  function extractHarnessErrorGuidance(errOrJob, harnesses, action = "", prompt = "") {
    if (!errOrJob) return null;
    const code = String(errOrJob.code || errOrJob.error_code || "").trim();
    const message = String(errOrJob.message || errOrJob.error || "").trim();
    const explicitHarness = typeof errOrJob.harness === "string" ? errOrJob.harness.trim() : "";
    const explicitGuide = typeof errOrJob.guide === "string" ? errOrJob.guide.trim() : "";
    const isHarnessCode = /(?:HARNESS|PLANNER_UNAVAILABLE|RUNTIME_UNAVAILABLE|NOT_CONNECTED|NOT_READY)/i.test(code);
    const isHarnessMessage = /(?:尚未接入|未接入|请先接入|规划后端不可用|所选规划后端不可用|不支持的规划后端|未安装\s*Codex\s*CLI|缺少兼容的\s*JiuwenSwarm|缺少\s*openJiuwen|当前\s*Optimize\s*仅支持|当前.*不支持该后端|未就绪|的\s*(?:planner|target|worker)\s*不可用|Harness\s*管理)/i.test(message);
    if (!isHarnessCode && !isHarnessMessage && !explicitHarness && !explicitGuide) return null;

    let harnessId = explicitHarness;
    if (!harnessId) {
      if (/jiuwen[\s_-]?swarm/i.test(message)) harnessId = "jiuwenswarm";
      else if (/\bcodex\b/i.test(message)) harnessId = "codex";
      else if (/liteagent|openjiuwen/i.test(message)) harnessId = "liteagent";
      else if (/workswarm/i.test(message)) harnessId = "workswarm";
    }
    const item = harnessId ? harnesses?.items?.find((row) => row && row.id === harnessId) : null;
    const label = item?.label || (harnessId ? harnessLabel(harnesses, harnessId) : "Harness");
    const guide = explicitGuide || (typeof item?.guide === "string" ? item.guide : "");
    return {
      harnessId,
      label,
      message,
      guide,
      action,
      canRetry: Boolean(action === "plan" && prompt),
    };
  }

  function fresh(root, id = "") {
    const harnesses = getHarnessesState();
    const planners = window.rsiLabHost?.capabilities?.planners;
    const config = state.modelConfig;
    const planner = config?.roles?.planner;
    if (harnesses) {
      const runtimes = buildPlannerRuntimes(harnesses);
      const configured = planner?.backend || "";
      let runtime = "";
      let staleRuntime = "";
      let staleReason = "";
      if (!id) {
        if (configured) {
          if (runtimes.some((row) => row.id === configured && row.available)) {
            runtime = configured;
          } else {
            staleRuntime = configured;
            staleReason = harnessReason(harnesses, configured, "planner");
          }
        } else {
          const fallback = planners?.default && runtimes.some((row) => row.id === planners.default && row.available)
            ? planners.default
            : runtimes[0]?.id || "";
          runtime = fallback;
        }
      }
      return {
        root, id, messages: [], job: null, detail: null, pending: false, reading: null, error: "",
        runtimes, runtime, staleRuntime, staleReason,
        plannerModel: "", plannerProfile: "", config, harnesses,
        draft: "", pendingContinue: null, harnessGuidance: null,
        liveMessage: null, streamSource: null, streamKey: "",
      };
    }
    const runtime = planners?.default === "codex" ? "codex" : planner?.backend || planners?.default;
    return {
      root, id, messages: [], job: null, detail: null, pending: false, reading: null, error: "",
      runtimes: planners?.runtimes || [], runtime: planners ? runtime : "",
      staleRuntime: "", staleReason: "",
      plannerModel: "", plannerProfile: planner?.profile || "", config, harnesses: null,
      draft: "", pendingContinue: null, harnessGuidance: null,
      liveMessage: null, streamSource: null, streamKey: "",
    };
  }

  function syncEnvironment(s) {
    if (!s) return;
    const harnesses = getHarnessesState();
    const harnessesChanged = s.harnesses !== harnesses;
    const configChanged = s.config !== state.modelConfig;
    if (!harnessesChanged && !configChanged) return;

    s.config = state.modelConfig;
    s.harnesses = harnesses;

    if (!harnesses) {
      if (!s.id && !s.pending && configChanged) {
        const next = fresh(s.root);
        s.runtimes = next.runtimes;
        s.runtime = next.runtime;
        s.plannerProfile = next.plannerProfile;
      }
      return;
    }

    if (s.id) {
      // Locked session: never mutate or silently swap the bound runtime/profile.
      s.runtimes = buildPlannerRuntimes(harnesses, s.runtime);
      if (s.pendingContinue && isHarnessConnected(harnesses, s.pendingContinue.harnessId, s.pendingContinue.role)) {
        s.harnessGuidance = null;
        s.error = "";
      }
      return;
    }

    const readyRuntimes = buildPlannerRuntimes(harnesses);
    s.runtimes = readyRuntimes;
    if (configChanged && !s.runtimePicked) {
      const next = fresh(s.root);
      s.runtime = next.runtime;
      s.staleRuntime = next.staleRuntime;
      s.staleReason = next.staleReason;
    } else if (s.runtime) {
      if (readyRuntimes.some((row) => row.id === s.runtime && row.available)) {
        s.staleRuntime = "";
        s.staleReason = "";
      } else {
        s.staleRuntime = s.runtime;
        s.staleReason = harnessReason(harnesses, s.runtime, "planner");
        s.runtime = "";
      }
    } else if (s.staleRuntime && readyRuntimes.some((row) => row.id === s.staleRuntime && row.available)) {
      s.runtime = s.staleRuntime;
      s.staleRuntime = "";
      s.staleReason = "";
    } else if (!s.staleRuntime) {
      const next = fresh(s.root);
      s.runtime = next.runtime;
      s.staleRuntime = next.staleRuntime;
      s.staleReason = next.staleReason;
    }

    if (s.pendingContinue && (
      !s.pendingContinue.harnessId
        ? readyRuntimes.length > 0
        : isHarnessConnected(harnesses, s.pendingContinue.harnessId, s.pendingContinue.role)
    )) {
      s.harnessGuidance = null;
      s.error = "";
    }
  }

  function message(s, text, user = false, extra = null) {
    if (!text && !extra) return null;
    const entry = extra ? { text: String(text || ""), user, ...extra } : { text, user };
    s.messages.push(entry);
    return entry;
  }

  function sanitizeStreamText(rawText) {
    const raw = String(rawText || "");
    if (!raw) return { text: "", generatingPlan: false };
    const trimmed = raw.trimStart();
    if (trimmed.startsWith("{") || trimmed.startsWith("```")) {
      return { text: "", generatingPlan: true };
    }
    const fenceIdx = raw.indexOf("```");
    if (fenceIdx >= 0) {
      return { text: raw.slice(0, fenceIdx).trimEnd(), generatingPlan: true };
    }
    const jsonLine = raw.search(/\n\s*\{/);
    if (jsonLine >= 0) {
      const tail = raw.slice(jsonLine);
      if (/"(?:base|question|max_attempts)"/.test(tail) || tail.trimStart().startsWith("{")) {
        return { text: raw.slice(0, jsonLine).trimEnd(), generatingPlan: true };
      }
    }
    return { text: raw, generatingPlan: false };
  }

  function normalizeJobSteps(job) {
    if (Array.isArray(job?.steps) && job.steps.length > 0) {
      return job.steps
        .filter((item) => item && typeof item === "object" && item.label)
        .map((item, idx) => ({
          id: String(item.id || `step-${idx}`),
          kind: String(item.kind || "tool"),
          label: String(item.label),
          status: String(item.status || "done"),
          detail: typeof item.detail === "string" ? item.detail : "",
        }));
    }
    if (Array.isArray(job?.events) && job.events.length > 0) {
      const isPlanning = job?.status === "planning";
      return job.events
        .map((item) => String(item ?? "").trim())
        .filter(Boolean)
        .map((label, idx, list) => ({
          id: `ev-${idx}`,
          kind: label.includes("技能") ? "skill" : label.includes("模型") ? "model" : "tool",
          label,
          status: isPlanning && idx === list.length - 1 ? "running" : "done",
          detail: "",
        }));
    }
    return [];
  }

  function ensureLiveMessage(s) {
    if (s.liveMessage && s.messages.includes(s.liveMessage)) return s.liveMessage;
    const entry = message(s, "", false, {
      streaming: true,
      steps: [],
      reasoning: "",
      statusHint: "正在连接规划助手…",
    });
    s.liveMessage = entry;
    return entry;
  }

  function closeStream(s) {
    if (!s?.streamSource) return;
    try {
      s.streamSource.close();
    } catch {
      // Ignore already-closed EventSource errors.
    }
    s.streamSource = null;
    s.streamKey = "";
  }

  function connectStream(s) {
    if (!s || s !== session || suspended || !view || !s.id || s.job?.status !== "planning") return;
    if (window.rsiLabHost?.runtime !== "standalone" || typeof EventSource !== "function") return;
    const key = `${s.id}:${s.job?.revision || 1}`;
    if (s.streamSource && s.streamKey === key) return;
    closeStream(s);
    const params = new URLSearchParams({ root: s.root, id: s.id });
    let source;
    try {
      source = new EventSource(`${endpoint}/stream?${params}`);
    } catch {
      return;
    }
    s.streamSource = source;
    s.streamKey = key;

    const handleFrame = (event, terminal) => {
      if (s !== session || state.root !== s.root || s.streamSource !== source) {
        try { source.close(); } catch { /* ignore */ }
        return;
      }
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }
      if (!payload || payload.success === false) return;
      s.error = "";
      accept(s, payload);
      if (terminal || payload.status !== "planning") {
        closeStream(s);
      }
      render(s);
      if (terminal || payload.status !== "planning") {
        schedule(s);
      }
    };

    source.addEventListener("state", (event) => handleFrame(event, false));
    source.addEventListener("done", (event) => handleFrame(event, true));
    source.addEventListener("error", () => {
      if (s.streamSource !== source) return;
      closeStream(s);
      if (s === session && !suspended && view && s.job?.status === "planning") {
        schedule(s);
      }
    });
  }

  function progress(detail) {
    const phase = detail?.phase || {};
    const metrics = [];
    const attempt = phase.attempts_started;
    if (attempt != null) {
      metrics.push({
        label: detail.round_progress || phase.round_progress ? "轮次" : "尝试次数",
        value: phase.max_attempts == null ? String(attempt) : `${attempt} / ${phase.max_attempts}`,
      });
    }
    const usage = tokenSummary(detail?.usage || {});
    if (Number.isFinite(usage.tokens)) {
      metrics.push({ label: usage.complete ? "Token" : "已知 Token", value: fmtTokens(usage.tokens) });
    }
    const selected = detail?.selected_version || detail?.result?.selected_version;
    if (selected) metrics.push({ label: "选中版本", value: selected.slice(0, 12) });
    const test = detail?.evaluations?.findLast(row => row.split === "test" && !row.is_showcase &&
      row.complete === true && (row.coverage == null || row.coverage === 1) &&
      (!selected || row.snapshot_id === selected));
    if (test?.metrics) {
      metrics.push({ label: "Test", value: fmtMetrics(test.metrics, test.conditions?.metrics || detail.config?.metric_definitions) });
    }
    return {
      metrics,
      stages: detail ? pipelineStages(detail) : [],
      runStatus: detail?.stop_requested ? "停止中" : STATUS[detail?.status]?.[0] || "待确认",
      stage: phase.label || detail?.status_detail || "",
      canStop: detail?.status === "running" && !detail.stop_requested,
      canResume: Boolean(detail?.resume_available && !detail.stop_requested && detail.status !== "running"),
    };
  }

  function render(s) {
    if (!view || s !== session) return;
    syncEnvironment(s);
    const { job, detail, error } = s;
    const disabled = !s.root || !state.catalog || s.root !== state.root;
    const live = progress(detail);
    const warning = detail?.sync?.sync_error || detail?.archive_error;
    const harnesses = getHarnessesState();
    const profiles = state.modelConfig?.profiles || [];
    const activeHarnessItem = harnesses?.items?.find((item) => item && item.id === s.runtime) || null;
    const defaultResolution = resolveProfileSelection({
      roleProfile: state.modelConfig?.roles?.planner?.profile || "",
      harnessProfile: s.runtime === "codex" ? "" : (activeHarnessItem?.profile || ""),
      defaultId: state.modelConfig?.default_id || "",
      profiles,
    });
    const defaultModel = defaultResolution.profile?.model || state.settings?.model || "";
    const staleNotice = !s.id && s.staleRuntime && !error && !s.pending
      ? `已保存的规划助手「${harnessLabel(harnesses, s.staleRuntime)}」当前不可用（${s.staleReason || "尚未接入"}），请切换可用助手或前往接入。`
      : (!s.id && harnesses && !s.runtimes.some((r) => r.available) && !error && !s.pending
        ? "当前尚未接入可用的规划助手，请先接入 Harness 后使用。"
        : "");
    const pendingContinue = s.pendingContinue
      ? {
          ...s.pendingContinue,
          connected: s.pendingContinue.harnessId
            ? isHarnessConnected(harnesses, s.pendingContinue.harnessId, s.pendingContinue.role)
            : s.runtimes.some((r) => r.available),
          guide: (harnesses?.items?.find((row) => row && row.id === s.pendingContinue.harnessId)?.guide) || s.pendingContinue.guide || "",
        }
      : null;

    view.render({
      ...live,
      runtimes: s.runtimes,
      runtime: s.runtime,
      staleRuntime: s.staleRuntime,
      staleRuntimeLabel: s.staleRuntime ? harnessLabel(harnesses, s.staleRuntime) : "",
      staleReason: s.staleReason,
      hasHarnessesMode: Boolean(harnesses),
      harnesses,
      plannerModel: s.plannerModel,
      defaultModel,
      defaultProfileId: state.modelConfig?.default_id || "",
      defaultProfileSource: defaultResolution.source,
      modelConfigRoles: state.modelConfig?.roles || {},
      profiles,
      plannerProfile: s.plannerProfile,
      roles: job?.roles || {},
      runtimeLocked: Boolean(s.id || s.pending || disabled),
      events: job?.events || [],
      dark: document.documentElement.dataset.theme === "dark",
      disabled,
      busy: Boolean(s.pending || job?.status === "planning" || (s.reading && !job?.run_name)),
      canStart: !disabled && !s.pending && !s.reading && !error && job?.status === "review",
      home: !s.id && !s.messages.length && !pendingContinue && !s.harnessGuidance,
      messages: s.messages.slice(),
      draft: s.draft || "",
      pendingContinue,
      harnessGuidance: s.harnessGuidance,
      status: job?.status || "idle",
      notice: disabled ? "尚未连接工作区，请在 RSI Lab 中检查连接。" :
        error || s.pending || warning || staleNotice || (job?.status === "planning" ? job.message : ""),
      summary: job?.summary || null,
      preview: job?.status === "review" ? job.preview : "",
      runName: job?.run_name || "",
      runStatus: job?.run_name ? live.runStatus : "",
      canStop: !error && live.canStop,
      canResume: !error && live.canResume,
    });
  }

  function remember(s) {
    if (session !== s || state.root !== s.root) return;
    labStorage.setItem(assistantJobKey(s.root), s.id);
    const route = currentRoute();
    if (view && route.page === "agent" && route.jobId !== s.id) {
      // Pin refresh/back to this job without remounting the composer.
      try {
        history.replaceState(null, "", `#/agent/${s.id}`);
        state.lastRouteHash = `#/agent/${s.id}`;
      } catch {
        // Embedded hosts may forbid history mutations. Keep the in-memory job.
      }
    }
  }

  function accept(s, job) {
    if (s.id && s.id !== job.id) throw new Error("实验助手返回的任务与当前会话不一致。");
    const changed = job.status !== s.job?.status || job.revision !== s.job?.revision;
    s.id = job.id;
    s.job = job;
    s.runtime = job.planner_runtime ?? s.runtime;
    s.plannerModel = job.planner_model ?? s.plannerModel;
    s.plannerProfile = job.planner_profile ?? s.plannerProfile;
    const harnesses = getHarnessesState();
    if (harnesses) s.runtimes = buildPlannerRuntimes(harnesses, s.runtime);
    const steps = normalizeJobSteps(job);
    const stream = job.stream && typeof job.stream === "object" ? job.stream : {};
    const reasoning = String(stream.reasoning || "");
    const rawStreamText = String(stream.text || "");
    const clean = sanitizeStreamText(rawStreamText);

    if (job.status === "planning") {
      const live = ensureLiveMessage(s);
      live.streaming = true;
      live.steps = steps;
      live.reasoning = reasoning;
      live.text = clean.text;
      if (clean.generatingPlan) {
        live.statusHint = "正在整理实验配置…";
      } else if (!clean.text && !reasoning && steps.length === 0) {
        live.statusHint = "正在规划实验方案…";
      } else {
        live.statusHint = "";
      }
      connectStream(s);
    } else {
      closeStream(s);
      if (changed || s.liveMessage) {
        const replyText = String(job.reply || stream.reply || "").trim();
        let finalText = job.message || "";
        if (job.status === "review") {
          finalText = replyText || clean.text || job.message || "方案已生成，请核对后确认运行。";
        } else if (job.status === "clarify") {
          if (replyText && job.message && !replyText.includes(job.message)) {
            finalText = `${replyText}\n${job.message}`;
          } else {
            finalText = replyText || job.message || "";
          }
        }
        const finalizedSteps = steps.map((item) => (
          item.status === "running"
            ? { ...item, status: job.status === "failed" ? "error" : "done" }
            : item
        ));
        if (s.liveMessage && s.messages.includes(s.liveMessage)) {
          s.liveMessage.text = finalText;
          s.liveMessage.steps = finalizedSteps;
          s.liveMessage.reasoning = reasoning;
          s.liveMessage.streaming = false;
          s.liveMessage.statusHint = "";
        } else if (changed) {
          message(s, finalText, false, finalizedSteps.length || reasoning
            ? { streaming: false, steps: finalizedSteps, reasoning }
            : null);
        }
        s.liveMessage = null;
      }
      if (changed) {
        if (job.status === "failed") {
          const guidance = extractHarnessErrorGuidance(job, harnesses, "plan", "");
          if (guidance) s.harnessGuidance = guidance;
        } else {
          s.harnessGuidance = null;
        }
      }
    }
    remember(s);
  }

  function schedule(s) {
    if (s !== session || suspended || !view || s.pending || s.reading) return;
    clearTimeout(timer);
    const planning = s.job?.status === "planning";
    if (planning && s.streamSource) return;
    const live = s.job?.run_name && (!s.detail || s.detail.stop_requested ||
      !["failed", "completed", "stopped", "archived", "exited"].includes(s.detail.status));
    if (planning || live) {
      timer = setTimeout(() => {
        if (document.hidden) schedule(s);
        else refresh(s);
      }, s.error ? 10000 : planning ? 1600 : 4000);
    }
  }

  async function refresh(s, answer = false) {
    if (!s.id || s.pending || session !== s || s.root !== state.root) return;
    clearTimeout(timer);
    const request = Symbol();
    s.reading = request;
    if (!s.job?.run_name) render(s);
    try {
      const name = s.job?.run_name;
      const params = new URLSearchParams(name ? {root:s.root, name} : {root:s.root, id:s.id});
      const result = await api(`${name ? "/api/run" : endpoint}?${params}`);
      if (request !== s.reading || s !== session || s.root !== state.root) return;
      s.error = "";
      if (name) {
        if (result.name !== name) throw new Error("收到其他实验的记录，请刷新。");
        s.detail = result;
        if (answer) {
          const live = progress(result);
          message(s, [live.runStatus, live.stage, ...live.metrics.map(m => `${m.label} ${m.value}`)]
            .filter(Boolean).join(" · "));
        }
      } else {
        accept(s, result);
        if (result.run_name && view) return refresh(s, answer);
      }
    } catch (error) {
      if (request === s.reading) s.error = `状态待确认：${error.message}。请刷新或打开 RSI Lab。`;
    } finally {
      if (request === s.reading) {
        s.reading = null;
        render(s);
        schedule(s);
      }
    }
  }

  async function submit(s, action, prompt) {
    clearTimeout(timer);
    s.reading = null;
    s.error = "";
    s.harnessGuidance = null;
    const job = s.job;
    const control = action === "stop" || action === "resume";
    const harnesses = getHarnessesState();
    const profiles = state.modelConfig?.profiles || [];
    s.pending = {plan:"正在提交需求…", role:"正在校验角色与模板…", start:"正在启动实验…", stop:"正在请求停止…", resume:"正在请求恢复…"}[action];
    if (action === "plan") ensureLiveMessage(s);
    render(s);
    try {
      if (control) {
        const body = { root:s.root, name:job.run_name };
        if (action === "resume") Object.assign(body, { dry_run:false, confirm:true });
        await post(`/api/${action}`, body);
        s.detail = null;
        message(s, action === "stop" ? "已提交停止请求，等待确认退出。" : "已提交恢复请求，等待框架检查。");
      } else {
        const body = { root:s.root, action };
        if (job) Object.assign(body, { id:job.id, revision:job.revision });
        else if (action === "plan" && s.runtime) {
          body.planner_runtime = s.runtime;
          const activeHarness = harnesses?.items?.find((item) => item && item.id === s.runtime) || null;
          const resolvedPlanner = resolveProfileSelection({
            override: s.plannerProfile,
            roleProfile: state.modelConfig?.roles?.planner?.profile || "",
            harnessProfile: activeHarness?.profile || "",
            defaultId: state.modelConfig?.default_id || "",
            profiles,
          });
          if (s.runtime !== "codex" && resolvedPlanner.id) body.planner_profile = resolvedPlanner.id;
          if (s.runtime !== "codex" && s.plannerModel) body.planner_model = s.plannerModel;
        }
        if (action === "start") body.confirm = true;
        else if (action === "role") {
          // An empty override lets the server resolve role, Harness and workspace defaults.
          Object.assign(body, {role:prompt.role, backend:prompt.backend, profile:prompt.profile || ""});
        } else body.prompt = prompt;
        accept(s, await post(endpoint, body));
      }
    } catch (error) {
      closeStream(s);
      const guidance = extractHarnessErrorGuidance(
        error,
        harnesses,
        action,
        typeof prompt === "string" ? prompt : "",
      );
      if (guidance) {
        s.harnessGuidance = guidance;
        if (action === "plan" && typeof prompt === "string" && prompt.trim()) {
          s.pendingContinue = {
            prompt: prompt.trim(),
            harnessId: guidance.harnessId,
            harnessLabel: guidance.label,
            guide: guidance.guide,
            reason: guidance.message,
          };
        }
      }
      s.error = action === "role" ? (guidance ? error.message : "") : s.id ? `${error.message}。请先刷新状态，再决定是否重试。` : error.message;
      if (action === "plan" && s.liveMessage && s.messages.includes(s.liveMessage)) {
        s.liveMessage.text = error.message;
        s.liveMessage.streaming = false;
        s.liveMessage.statusHint = "";
        s.liveMessage = null;
      } else {
        message(s, error.message);
      }
    } finally {
      s.pending = false;
      render(s);
      if (view && s === session && !s.error && s.job?.run_name) refresh(s);
      else schedule(s);
    }
  }

  function controlRun(s, action) {
    const live = progress(s.detail);
    const stop = action === "stop";
    if (s.error || !(stop ? live.canStop : live.canResume)) {
      message(s, "当前状态不支持此操作，请刷新进度或查看 RSI Lab。");
      render(s);
      return;
    }
    const warning = stop ? "停止不等于暂停，可能无法恢复。" : "恢复会继续调用已配置的模型。";
    if (window.confirm(`${warning}\n确认${stop ? "停止" : "恢复"}实验 ${s.job.run_name}？`)) submit(s, action);
  }

  function send(s, text) {
    if (!text || text.length > 6000 || s.job?.status === "planning") return false;
    syncEnvironment(s);
    s.draft = "";
    message(s, text, true);
    const command = text.replace(/[。！!]+$/, "").trim();
    const harnesses = getHarnessesState();
    if (s.job?.run_name) {
      // Only unambiguous commands may open a control confirmation. A question
      // about stopping or a negated instruction is never a stop request.
      if (/^(?:请|帮我)?停止(?:当前)?(?:实验|任务|运行)?$/.test(command)) controlRun(s, "stop");
      else if (/^(?:请|帮我)?(?:恢复|继续)(?:当前)?(?:实验|任务|运行)?$/.test(command)) controlRun(s, "resume");
      else if (/暂停/.test(command)) message(s, "当前不支持原地暂停。停止后能否恢复取决于实验的检查点。");
      else if (/进度|进展|状态|用量|多少|到哪|怎么样|结果|版本|得分|token/i.test(command)) refresh(s, true);
      else message(s, "可以查询进展、停止或恢复当前实验。要改用其他方案，请新建对话。");
    } else if (s.job?.status === "review" && /^(?:请|确认)?(?:开始|启动|运行|执行)(?:实验|任务|演进)?$/.test(command)) {
      message(s, "请先核对方案和用量上限，再点击确认按钮启动真实实验。");
    } else if (s.id && !s.job?.can_revise) {
      message(s, "当前会话无法修订，请刷新状态或新建对话。");
    } else {
      const unconnected = detectUnconnectedHarnessIntent(text, harnesses);
      if (unconnected) {
        s.harnessGuidance = null;
        s.pendingContinue = {
          prompt: text,
          harnessId: unconnected.id,
          role: unconnected.role,
          harnessLabel: unconnected.label,
          guide: unconnected.guide,
          reason: unconnected.reason,
        };
        message(s, `${unconnected.label} ${unconnected.role}：${unconnected.reason}。需求已保留，尚未调用模型。`);
      } else if (harnesses && !s.id && !s.runtime) {
        const missingLabel = s.staleRuntime ? harnessLabel(harnesses, s.staleRuntime) : "规划助手";
        s.harnessGuidance = null;
        s.pendingContinue = {
          prompt: text,
          harnessId: s.staleRuntime || "",
          role: "planner",
          harnessLabel: missingLabel,
          guide: harnesses.items.find((item) => item && item.id === s.staleRuntime)?.guide || "",
          reason: s.staleReason || "当前尚未接入可用的规划助手",
        };
        message(s, s.staleRuntime
          ? `原规划助手「${missingLabel}」当前不可用（${s.staleReason || "尚未接入"}），已为你保留当前需求，未产生计费。请先接入或切换可用助手后再继续。`
          : "当前尚未接入可用的规划助手，已为你保留当前需求，未产生计费。请先接入 Harness 后一键继续。");
      } else {
        s.pendingContinue = null;
        submit(s, "plan", text);
      }
    }
    render(s);
    return true;
  }

  async function adapt(s, preset) {
    s.pending = "正在核对当前工作区的模板…";
    render(s);
    const catalog = await (state.catalogReady || state.catalog);
    s.pending = false;
    if (session !== s || state.root !== s.root || !view) return;
    const rawMatches = (catalog?.experiments || []).filter(row =>
      !row.error && !row.frozen_only && row.benchmark &&
      (row.backend || row.optimization_objects?.includes("artifact")) &&
      preset.matches([row.path, row.benchmark, row.name, row.scenario_label].join(" ")));
    const harnesses = getHarnessesState();
    const rowHarnessAvailable = (row) => {
      if (!harnesses || row.optimization_objects?.includes("artifact")) return true;
      const targetReady = !row.backend || isHarnessReady(harnesses.items.find(h => h?.id === row.backend), "target");
      const workerReady = row.frozen_only || !row.worker_backend ||
        isHarnessReady(harnesses.items.find(h => h?.id === row.worker_backend), "worker");
      return targetReady && workerReady;
    };
    const matches = harnesses ? rawMatches.filter(rowHarnessAvailable) : rawMatches;
    if (!matches.length) {
      message(s, preset.title, true);
      if (rawMatches.length > 0 && harnesses) {
        const sample = rawMatches[0];
        const missingId = (!rowHarnessAvailable(sample) && sample.backend &&
          !isHarnessReady(harnesses.items.find(h => h?.id === sample.backend), "target"))
          ? sample.backend
          : (sample.worker_backend || sample.backend || "");
        const missingLabel = harnessLabel(harnesses, missingId) || "Harness";
        const hint = rawMatches.length === 1 ? `使用已注册模板 ${rawMatches[0].path}。` : "";
        const fullPrompt = preset.prompt + hint + "若模板不满足要求，请先澄清，不要替换任务。";
        s.pendingContinue = {
          prompt: fullPrompt,
          harnessId: missingId,
          role: missingId === sample.backend ? "target" : "worker",
          harnessLabel: missingLabel,
          guide: harnesses.items.find(h => h?.id === missingId)?.guide || "",
          reason: `模板依赖的「${missingLabel}」尚未接入或未就绪`,
        };
        message(s, `「${preset.title}」依赖的「${missingLabel}」尚未接入或未就绪，已保留案例需求，未产生计费。请先接入后一键继续。`);
      } else {
        message(s, !catalog ? "模板清单读取失败。请检查工作台连接后重试。" :
          `当前工作区未识别到「${preset.title}」的可演进模板，未提交规划。请在「手动配置」中检查或导入模板，也可以直接输入已注册模板和目标。`);
      }
      render(s);
      return;
    }
    const hint = matches.length === 1 ? `使用已注册模板 ${matches[0].path}。` : "";
    send(s, preset.prompt + hint + "若模板不满足要求，请先澄清，不要替换任务。");
  }

  function act(action, value) {
    const s = session;
    if (action === "lab") location.hash = s.job?.run_name ? runRoute(s.job.run_name) : "#/lab";
    else if (action === "runs") location.hash = "#/runs";
    else if (action === "manual") location.hash = "#/new";
    else if (action === "connect-harness") {
      if (typeof value === "string" && s && !s.id) s.draft = value;
      location.hash = "#/settings/harness";
    } else if (action === "theme") {
      $("themeToggle").click();
      render(s);
    } else if (action === "draft") {
      if (s) s.draft = typeof value === "string" ? value : "";
    } else if (!s.root || s.root !== state.root || !state.catalog || s.pending) return false;
    else if (action === "settings") {
      location.hash = "#/settings";
    } else if (action === "planner-profile" && !s.id && s.runtime !== "codex") {
      s.plannerProfile = value;
      s.plannerModel = "";
      render(s);
    } else if (action === "role" && !s.reading && s.job?.status === "review") {
      submit(s, "role", value);
    } else if (action === "runtime" && !s.id && s.runtimes.some(row => row.id === value && row.available)) {
      s.runtime = value;
      s.runtimePicked = true;
      s.staleRuntime = "";
      s.staleReason = "";
      if (value === "codex") {
        s.plannerModel = "";
        s.plannerProfile = "";
      }
      render(s);
    } else if (action === "model" && !s.id && s.runtime && s.runtime !== "codex") {
      s.plannerModel = value.trim();
    } else if (action === "continue-pending" && s.pendingContinue) {
      syncEnvironment(s);
      const harnesses = getHarnessesState();
      const pending = s.pendingContinue;
      const ready = pending.harnessId
        ? isHarnessConnected(harnesses, pending.harnessId, pending.role)
        : s.runtimes.some((r) => r.available);
      if (!ready) {
        location.hash = "#/settings/harness";
        return false;
      }
      const prompt = pending.prompt;
      s.pendingContinue = null;
      s.harnessGuidance = null;
      s.error = "";
      if (!s.id) {
        const targetItem = harnesses?.items?.find((item) => item && item.id === pending.harnessId);
        if (pending.role === "planner" && targetItem && isHarnessReady(targetItem, "planner")) {
          s.runtime = targetItem.id;
          s.runtimePicked = true;
          s.staleRuntime = "";
          s.staleReason = "";
          if (s.runtime === "codex") {
            s.plannerModel = "";
            s.plannerProfile = "";
          }
        } else if (!s.runtime && s.runtimes.some((r) => r.available)) {
          s.runtime = s.runtimes.find((r) => r.available).id;
        }
      }
      submit(s, "plan", prompt);
    } else if (action === "edit-pending" && s.pendingContinue) {
      s.draft = s.pendingContinue.prompt;
      s.pendingContinue = null;
      s.harnessGuidance = null;
      s.error = "";
      render(s);
    } else if (action === "dismiss-pending") {
      s.pendingContinue = null;
      s.harnessGuidance = null;
      if (!s.id) s.error = "";
      render(s);
    } else if (action === "new") {
      closeStream(s);
      labStorage.removeItem(assistantJobKey(s.root));
      session = fresh(s.root);
      clearTimeout(timer);
      if (location.hash !== "#/agent") location.hash = "#/agent";
      render(session);
    } else if (action === "refresh") refresh(s, true);
    else if (action === "case" && cases[value] && !s.id) {
      adapt(s, cases[value]);
    } else if (action === "send") return send(s, value.trim());
    else if (action === "start" && !s.error && !s.reading && s.job?.status === "review") submit(s, action);
    else if (action === "stop" || action === "resume") controlRun(s, action);
  }

  function leave(keepDraft = false) {
    clearTimeout(timer);
    closeStream(session);
    suspended = true;
    if (keepDraft) return;
    view?.destroy();
    view = null;
  }

  function enter(root, jobId, connected) {
    suspended = false;
    const id = jobId || (connected && labStorage.getItem(assistantJobKey(root))) || "";
    if (root !== session?.root || id !== session?.id) {
      clearTimeout(timer);
      closeStream(session);
      session = fresh(root, id);
    }
    if (!session.pending) syncEnvironment(session);
    if (!view) {
      const host = document.createElement("div");
      $("agentPage").replaceChildren(host);
      view = window.createAgentView(host, act);
    }
    if (session.job) remember(session);
    render(session);
    if (connected && id) refresh(session);
  }

  return { enter, leave };
})();
