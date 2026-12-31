// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// The assistant owns the plan; Lab owns execution. Neither is advanced by the canvas.
window.rsiAgent = (() => {
  const endpoint = "/api/experiment-assistant";
  const rt = () => (typeof window !== "undefined" && window.rsiLabApp) || globalThis;
  const $ = (...args) => rt().$(...args);
  const api = (...args) => rt().api(...args);
  const post = (...args) => rt().post(...args);
  const currentRound = (...args) => rt().currentRound(...args);
  const currentRoute = (...args) => rt().currentRoute(...args);
  const assistantJobKey = (...args) => rt().assistantJobKey(...args);
  const runRoute = (...args) => rt().runRoute(...args);
  const updateRunContext = (...args) => rt().updateRunContext(...args);
  const guideRecovery = (...args) => rt().guideRecovery(...args);
  const needsRecoveryGuide = (...args) => rt().needsRecoveryGuide(...args);
  const activeEvaluations = (...args) => rt().activeEvaluations(...args);
  const attemptOutcome = (...args) => rt().attemptOutcome(...args);
  const evaluationLabel = (...args) => rt().evaluationLabel(...args);
  const evaluationOnly = (...args) => rt().evaluationOnly(...args);
  const evaluationQuantity = (...args) => rt().evaluationQuantity(...args);
  const fmtMetrics = (...args) => rt().fmtMetrics(...args);
  const fmtTime = (...args) => rt().fmtTime(...args);
  const fmtTimeFull = (...args) => rt().fmtTimeFull(...args);
  const fmtTokens = (...args) => rt().fmtTokens(...args);
  const formatMetric = (...args) => rt().formatMetric(...args);
  const metricDefinitionForValue = (...args) => rt().metricDefinitionForValue(...args);
  const pipelineStages = (...args) => rt().pipelineStages(...args);
  const retainedSnapshot = (...args) => rt().retainedSnapshot(...args);
  const tokenSummary = (...args) => rt().tokenSummary(...args);
  const versionScores = (...args) => rt().versionScores(...args);
  const caseNames = new Map([
    ["searchqa", "SearchQA 搜索问答"],
    ["aime", "AIME 数学推理"],
    ["mbpp", "MBPP 代码生成"],
    ["gpqa", "GPQA 科学推理"],
    ["swebench", "SWE-Bench 代码修复"],
    ["cannbench", "CANNBench 昇腾算子"],
  ]);
  const caseOrder = [...caseNames.keys()];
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
    const h = rt().state.harnesses;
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
        (!Array.isArray(item.roles) || item.roles.includes(role)),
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
      return [
        {
          id: lockedRuntime,
          label: harnessLabel(harnesses, lockedRuntime),
          available: false,
          reason: harnessReason(harnesses, lockedRuntime, "planner"),
          profile: "",
          guide: harnesses.items.find((row) => row && row.id === lockedRuntime)?.guide || "",
          lockedOnly: true,
        },
      ];
    }
    return readyList;
  }

  function resolveProfileSelection({
    override = "",
    roleProfile = "",
    harnessProfile = "",
    defaultId = "",
    profiles = [],
  }) {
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
    if (
      /(?:什么是|是什么|什么意思|有什么区别|和.{1,20}区别|怎么接入|如何接入|怎么安装|如何安装|怎么配置|如何配置|为什么|为何|支持.{0,16}吗|可以用.{0,16}吗|能用.{0,16}吗|有没有|介绍一下|说明一下)/.test(
        raw,
      )
    ) {
      return null;
    }

    const targets = [
      { id: "jiuwenswarm", regex: /jiuwen[\s_-]?swarm/gi, defaultLabel: "JiuwenSwarm" },
      { id: "codex", regex: /(?<![a-z0-9_])codex(?![a-z0-9_])/gi, defaultLabel: "Codex" },
    ];

    const clauses = raw
      .split(/[，,。；;\n]+/)
      .map((part) => part.trim())
      .filter(Boolean);
    const negationBefore =
      /(?:不|别|勿|未|没|非|不要|不用|别用|无需|不需要|不使用|不能用|禁用|禁止|排除|除开|除了|instead\s+of|not|don't|do\s+not|never|without|avoid)\s*(?:去|想|打算|准备|尝试)?\s*(?:使用|用|选|选用|采用|切换[到为]?|让)?\s*(?:我的|本地)?\s*$/i;
    const negationAfter = /^\s*(?:不可用|不行|不用|除外|以外)/;
    const questionClause = /(?:^|\s)(?:请问|能否|可否|是否|为什么|为何|怎么|如何)\b|[吗呢？?]$/;
    const prefixUse =
      /(?:用|使用|采用|启用|选择|选用|改用|换用|切换[到为]?|指定|设为|设置为|配置为|以|让|请用|帮我用|通过|基于|优化|use|using|with|via|switch\s+to|run\s+with|select)\s*(?:我的|本地)?\s*$/i;
    const rolePrefix =
      /(?:planner|target|worker|规划助手|优化目标|优化执行器|后端|底座)\s*(?:用|使用|选|选用|设为|设置为|改为|切换[到为]?|为|是|:|：|=)\s*$/i;
    const suffixUse =
      /^\s*(?:的\s*(?:harness|底座|后端|架构)|(?:作为|做|当|充当|担任)\s*(?:planner|target|worker|规划|助手|目标|执行器|后端|底座)|(?:来|去)?(?:规划|优化|演进|运行|跑|评测|执行|生成|修改|做|进行))/i;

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
            const role = /(?:worker|优化执行器)/i.test(clause)
              ? "worker"
              : /(?:planner|规划助手)/i.test(clause)
                ? "planner"
                : /(?:target|优化对象|底座)/i.test(clause) ||
                    /优化\s*$/.test(before) ||
                    /^\s*的?\s*harness/i.test(after)
                  ? "target"
                  : "";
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
    const isHarnessMessage =
      /(?:尚未接入|未接入|请先接入|规划后端不可用|所选规划后端不可用|不支持的规划后端|未安装\s*Codex\s*CLI|缺少兼容的\s*JiuwenSwarm|缺少\s*openJiuwen|当前\s*Optimize\s*仅支持|当前.*不支持该后端|未就绪|的\s*(?:planner|target|worker)\s*不可用|Harness\s*管理)/i.test(
        message,
      );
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
    const config = rt().state.modelConfig;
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
          const fallback =
            planners?.default && runtimes.some((row) => row.id === planners.default && row.available)
              ? planners.default
              : runtimes[0]?.id || "";
          runtime = fallback;
        }
      }
      return {
        root,
        id,
        messages: [],
        job: null,
        detail: null,
        pending: false,
        reading: null,
        error: "",
        runtimes,
        runtime,
        staleRuntime,
        staleReason,
        plannerModel: "",
        plannerProfile: "",
        config,
        harnesses,
        draft: "",
        pendingContinue: null,
        harnessGuidance: null,
        liveMessage: null,
        streamSource: null,
        streamKey: "",
      };
    }
    const runtime = planners?.default === "codex" ? "codex" : planner?.backend || planners?.default;
    return {
      root,
      id,
      messages: [],
      job: null,
      detail: null,
      pending: false,
      reading: null,
      error: "",
      runtimes: planners?.runtimes || [],
      runtime: planners ? runtime : "",
      staleRuntime: "",
      staleReason: "",
      plannerModel: "",
      plannerProfile: planner?.profile || "",
      config,
      harnesses: null,
      draft: "",
      pendingContinue: null,
      harnessGuidance: null,
      liveMessage: null,
      streamSource: null,
      streamKey: "",
    };
  }

  // A control card creates a thread before its first model turn.
  function plannerUnbound(s) {
    return !s.id || s.job?.control_only === true;
  }

  function syncEnvironment(s) {
    if (!s) return;
    const harnesses = getHarnessesState();
    const harnessesChanged = s.harnesses !== harnesses;
    const configChanged = s.config !== rt().state.modelConfig;
    if (!harnessesChanged && !configChanged) return;

    s.config = rt().state.modelConfig;
    s.harnesses = harnesses;

    if (!harnesses) {
      if (plannerUnbound(s) && !s.pending && !s.runtimePicked) {
        const next = fresh(s.root);
        s.runtimes = next.runtimes;
        s.runtime = next.runtime;
      }
      return;
    }

    if (!plannerUnbound(s)) {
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
    if (!s.runtimePicked) {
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

    if (
      s.pendingContinue &&
      (!s.pendingContinue.harnessId
        ? readyRuntimes.length > 0
        : isHarnessConnected(harnesses, s.pendingContinue.harnessId, s.pendingContinue.role))
    ) {
      s.harnessGuidance = null;
      s.error = "";
    }
  }

  function snapshotMessages(s) {
    if (!s || !Array.isArray(s.messages)) return [];
    const out = [];
    for (const entry of s.messages) {
      if (!entry || typeof entry !== "object") continue;
      const role = entry.role || (entry.user ? "user" : "assistant");
      const text = String(entry.text || "");
      const status = entry.status || (entry.streaming ? "streaming" : "");
      const steps = Array.isArray(entry.steps)
        ? entry.steps
            .filter((st) => st && typeof st === "object")
            .map((st) => ({
              label: String(st.label || st.title || ""),
              status: st.status || "",
            }))
        : [];
      if (!text && steps.length === 0) continue;
      out.push({ role, text, status, steps });
    }
    return out;
  }

  function syncConversation(s) {
    if (!s || !s.root || !s.id) return;
    assistantStore()?.setConversation?.(s.root, s.id, snapshotMessages(s));
  }

  function message(s, text, user = false, extra = null) {
    if (!text && !extra) return null;
    const entry = extra ? { text: String(text || ""), user, ...extra } : { text, user };
    if (s.liveMessage && s.messages.at(-1) === s.liveMessage) s.messages.splice(-1, 0, entry);
    else s.messages.push(entry);
    syncConversation(s);
    return entry;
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
      statusHint: "正在连接实验助手…",
    });
    s.liveMessage = entry;
    return entry;
  }

  function assistantStore() {
    return typeof window !== "undefined" ? window.rsiAssistantStore : null;
  }

  function closeStream(s) {
    if (!s?.streamSource) return;
    const store = assistantStore();
    if (store) store.closeStream(s.streamSource);
    else {
      try {
        s.streamSource.close();
      } catch {
        // Ignore already-closed EventSource errors.
      }
    }
    s.streamSource = null;
    s.streamKey = "";
  }

  function connectStream(s) {
    if (!s || s !== session || suspended || !view || !s.id || s.job?.status !== "planning") return;
    const key = `${s.id}:${s.job?.revision || 1}`;
    if (s.streamSource && s.streamKey === key) return;
    closeStream(s);
    const store = assistantStore();
    if (store) {
      const handle = store.openStream(s.root, s.id, {
        source: "agent",
        onFrame(payload, terminal) {
          if (s !== session || rt().state.root !== s.root || s.streamSource !== handle) {
            store.closeStream(handle);
            return;
          }
          if (!payload || payload.success === false) return;
          s.error = "";
          accept(s, payload);
          if (terminal || payload.status !== "planning") closeStream(s);
          render(s);
          if (terminal || payload.status !== "planning") schedule(s);
        },
        onError() {
          if (s.streamSource !== handle) return;
          closeStream(s);
          if (s === session && !suspended && view && s.job?.status === "planning") schedule(s);
        },
      });
      if (handle) {
        s.streamSource = handle;
        s.streamKey = key;
      }
      return;
    }
  }

  function runSummary(detail, job) {
    if (!detail) return job?.summary || null;
    const config = detail.config || {};
    const summary = { ...job?.summary };
    const fields = {
      dataset: config.scenario_label || config.scenario,
      method: config.method || detail.optimization_flow,
      counts: { ...summary.counts, ...config.counts },
      max_attempts: config.max_attempts ?? detail.phase?.max_attempts,
      round_limit: config.round_limit,
      target: config.target || config.backend || job?.roles?.target?.backend,
      backend: config.backend,
      worker: config.worker || job?.roles?.worker?.backend,
      scope: config.scope,
      image: config.image || detail.job?.image,
      template: detail.job?.experiment,
      optimization_object: config.optimization_object || detail.job?.kind || (config.backend ? "harness" : null),
    };
    for (const [key, value] of Object.entries(fields)) {
      if (value != null && value !== "") summary[key] = value;
    }
    return summary;
  }

  function splitSize(detail, plan, split, label) {
    const config = detail.config || {};
    const counts = { ...plan.counts, ...config.counts };

    if (counts[split] != null) return [label + "集题数", counts[split]];
    const observed = detail.evaluation_progress?.findLast(
      (row) => row.split === split && row.role !== "probe" && Number.isInteger(row.question_count),
    );
    return ["最近" + label + "题数", observed?.question_count];
  }

  function benchmarkPanel(detail, plan) {
    const config = detail.config || {};
    const metric = config.primary_metric;
    const definition = config.metric_definitions?.[metric];
    const audit = rt().finalEvaluation(detail);
    const scores = ["val", "test"].flatMap((key) => {
      if (key === "test" && audit && !rt().completeReport(audit)) return [];
      const value = detail.metrics?.[key]?.[metric];
      const format = metricDefinitionForValue(config.metric_definitions, metric, value);
      return Number.isFinite(value) ? [[key === "val" ? "验证集" : "测试集", formatMetric(value, format)]] : [];
    });
    return {
      scores,
      intro: plan.dataset || config.scenario || "数据集与评测协议",
      fields: [
        splitSize(detail, plan, "train", "训练"),
        splitSize(detail, plan, "val", "验证"),
        splitSize(detail, plan, "test", "测试"),
        ["主指标", definition?.label || metric],
        ["指标说明", definition?.description],
        ...scores,
      ],
      heading: "最近评测",
      records: (detail.evaluation_progress || [])
        .slice(-8)
        .reverse()
        .map((row) =>
          [
            row.evaluation_id,
            row.split,
            Number.isFinite(row.evaluated_questions) && `${row.evaluated_questions}/${row.question_count ?? "—"} 题`,
          ]
            .filter(Boolean)
            .join(" · "),
        ),
    };
  }

  function eventLine(event) {
    const { kind, description } = rt().eventSummary(event);
    return [event.at && fmtTime(event.at), kind, description].filter(Boolean).join(" · ");
  }

  function recentEvents(detail, matches, limit = 12) {
    const rows = detail.events || [];
    return (matches ? rows.filter(matches) : rows).slice(-limit).reverse().map(eventLine);
  }

  function callCount(usage) {
    const native = usage?.native;
    if (native?.calls > 0) return { label: "Agent 原生调用", value: String(native.calls) };
    if (usage?.calls > 0) return { label: "已知模型调用", value: String(usage.calls) };
    return null;
  }

  function evaluationOrbit(detail, plan, history) {
    const { audit } = history;
    const snapshot = retainedSnapshot(detail) || audit?.snapshot_id;
    const benchmark = benchmarkPanel(detail, plan);
    const usage = tokenSummary(detail.usage || {});
    const tokens = Number.isFinite(usage.tokens) ? fmtTokens(usage.tokens) : "";
    const calls = callCount(detail.usage);
    const prepare = {
      intro: "准备评测数据与运行环境。各划分的题数见评测基准。",
      fields: [
        ["评测基准", plan.dataset],
        ["测试集题数", plan.counts?.test],
      ],
      heading: "准备记录",
      records: recentEvents(detail, (row) => row.kind?.startsWith("preparation_")),
    };
    const init = {
      intro: "固定待评测版本，直接在测试集上评测。",
      fields: [
        ["Target", plan.target],
        ["版本快照", snapshot],
        ["评测模式", "仅评测"],
      ],
      heading: "初始化记录",
      records: recentEvents(detail, (row) =>
        ["initialization_entered", "snapshot_recorded", "runtime_recorded"].includes(row.kind),
      ),
    };
    const evaluate = {
      intro: "按本次测试集的实际题数统计进度，重复采样单独计数。",
      fields: [
        ["评测编号", audit?.evaluation_id],
        ["有效采样", audit?.valid_samples],
        ["失败采样", audit?.failed_samples],
        ["覆盖率", Number.isFinite(audit?.coverage) ? formatMetric(audit.coverage, { format: "percent" }) : ""],
        ["主指标", detail.config?.primary_metric],
        ...benchmark.scores,
      ],
      progress:
        audit?.question_count > 0 && history.hasProgress
          ? [{ label: "已评题数", value: audit.evaluated_questions, total: audit.question_count }]
          : [],
      heading: "评测记录",
      records: recentEvents(detail, (row) => /^(evaluation_|agent_tool_|execution_|usage_)/.test(row.kind)),
    };
    return {
      enabled: true,
      evaluationOnly: true,
      history,
      byStage: {},
      snapshot: snapshot?.slice(0, 10),
      tokens: tokens
        ? (usage.complete ? "Token " : "已知 Token ") + tokens
        : detail.status === "running"
          ? "等待回传"
          : "暂无记录",
      panels: {
        prepare,
        init,
        evaluate,
        评测模式: {
          ...prepare,
          intro: "仅评测固定版本，无演进轮次。",
          fields: [["运行模式", "仅评测"], ...prepare.fields],
        },
        评测基准: benchmark,
        评测版本: init,
        用量统计: {
          intro: "只统计已回传的用量。缺失的调用或 Token 不计为零。",
          fields: [
            [usage.complete ? "Token" : "已知 Token", tokens],
            [calls?.label || "已知模型调用", calls?.value],
            ["调用次数未知的记录", detail.usage?.unknown_call_counts],
            ["费用", "未提供"],
          ],
          heading: "用量记录",
          records: recentEvents(detail, (row) => row.kind === "usage_recorded"),
        },
      },
    };
  }

  function orbitPanels(detail, job, round, inRound) {
    const config = detail.config || {};
    const plan = job?.summary || {};
    const phase = detail.phase || {};
    const mode = detail.round_progress?.mode || phase.round_progress?.mode;
    const calls = (detail.calls || []).filter(inRound);
    const attempts = (detail.attempts || []).filter(inRound);
    const samples = (detail.evaluation_progress || []).filter((row) => row.attempt_id && inRound(row));
    const workers = calls.flatMap((call) =>
      (call.workers || []).map((worker) =>
        [
          rt().STAGE_NAMES[call.stage] || call.stage,
          worker.execution_id,
          rt().STATUS[worker.status]?.[0] || worker.status,
          worker.reason,
        ]
          .filter(Boolean)
          .join(" · "),
      ),
    );
    const candidates = attempts.filter((row) => row.candidate_snapshot_id);
    const snapshots = candidates.map((row) => `${row.attempt_id} · ${row.candidate_snapshot_id.slice(0, 12)}`);
    const split = (name) => samples.filter((row) => row.split === name);
    const progress = (name) =>
      split(name)
        .map((row) => ({
          label: `${row.attempt_id} · ${evaluationLabel(row)}`,
          value: row.evaluated_questions,
          total: row.question_count,
        }))
        .filter((row) => Number.isFinite(row.value) && row.total > 0);
    const metric = config.primary_metric;
    const definition = config.metric_definitions?.[metric];
    const panels = {
      select: {
        intro: "选择本轮修改所依据的父本版本。",
        fields: [
          ["已记录版本数", detail.versions?.length],
          [
            "本轮父本",
            attempts
              .map((row) => row.parent_snapshot_id?.slice(0, 12))
              .filter(Boolean)
              .join("、"),
          ],
        ],
      },
      rollout: {
        intro: "在训练任务上运行目标，采集后续诊断所需的轨迹。",
        fields: [["采样基准", plan.dataset || config.scenario], splitSize(detail, plan, "train", "训练")],
        progress: progress("train"),
      },
      diagnose: {
        intro: "分析采样轨迹，定位可以修正的问题。",
        fields: [
          ["诊断输入", "本轮采样轨迹"],
          [
            "采样失败数",
            split("train")
              .filter((r) => Number.isFinite(r.failed_samples))
              .map((r) => `${r.attempt_id}：${r.failed_samples}`)
              .join("、"),
          ],
        ],
      },
      optimize: {
        intro: "由优化执行器在允许范围内生成候选版本。",
        fields: [
          ["执行器", plan.worker],
          ["可修改范围", plan.scope],
          ["候选快照", snapshots.join("、")],
        ],
      },
      filter: {
        intro: "检查候选是否满足进入验证的条件。算子结束不代表候选通过。",
        fields: [
          ["已记录候选", snapshots.join("、")],
          ["筛选调用数", calls.filter((row) => row.stage === "filter").length],
        ],
      },
      gate: {
        intro: "比较父本和候选在同一验证指标下的结果。",
        fields: [
          ["主指标", definition?.label || metric],
          ...candidates.flatMap((row) => {
            const comparison = versionScores(detail, row, true);
            return [
              [row.attempt_id, attemptOutcome(row, detail.status === "running")],
              ["父本 → 候选", comparison || "暂无可比的完整验证结果"],
              ...(row.reason ? [["原因", row.reason]] : []),
            ];
          }),
        ],
        progress: progress("val"),
      },
      编排策略: {
        intro: "决定每轮如何派发算子与执行器。",
        fields: [
          ["优化方法", config.method || plan.method],
          ["运行模式", { serial: "串行", parallel: "并行" }[mode] || mode],
          ["最大尝试次数", phase.max_attempts ?? config.max_attempts ?? plan.max_attempts],
          ["算子并发上限", phase.concurrency?.max_operator_calls],
          ["执行器并发上限", phase.concurrency?.max_active_workers],
        ],
        heading: "算子编排",
        records: rt()
          .STAGES.filter(([key]) => config.operators?.[key])
          .map(
            ([key]) =>
              `${rt().STAGE_NAMES[key]}：${typeof config.operators[key] === "string" ? config.operators[key] : "已配置"}`,
          ),
      },
      评测基准: benchmarkPanel(detail, plan),
      修改范围: {
        intro: "这里显示方案允许修改的内容，不代表已经改动的文件。",
        fields: [
          ["优化对象", plan.optimization_object],
          ["范围声明", plan.scope],
          detail.source_checkpoint ? ["来源检查点", detail.source_checkpoint] : ["方案模板", plan.template],
        ],
        heading: "本轮候选快照",
        records: snapshots,
      },
      优化执行器: {
        intro: "执行优化任务的 Worker，与被评测的 Target 分开记录。",
        fields: [
          ["执行后端", plan.worker],
          ["执行器并发上限", phase.concurrency?.max_active_workers],
          ["本轮执行记录数", workers.length],
        ],
        heading: "执行任务",
        records: workers,
      },
    };
    for (const [key] of rt().STAGES) {
      const panel = panels[key];
      panel.heading = "阶段记录";
      panel.fields.unshift(["轮次", round?.round]);
      panel.records = recentEvents(detail, (row) => row.stage === key && inRound(row));
    }
    return panels;
  }

  function roundHistory(detail, requested) {
    const progress = evaluationOnly(detail) ? null : detail.round_progress || detail.phase?.round_progress;
    const rounds = progress?.rounds || [];
    const selected = retainedSnapshot(detail);
    const attempts = new Map((detail.attempts || []).map((row) => [row.attempt_id, row]));
    const tabs = [];
    const highlights = [];
    const inherited = /^round:(\d+)$/.exec(detail.source_checkpoint || "")?.[1];
    if (!evaluationOnly(detail) && inherited && !rounds.some((r) => r.round === Number(inherited))) {
      tabs.push({ label: `第 ${inherited} 轮`, status: "已继承", inherited: true });
    }
    let owner = "";
    for (const round of rounds) {
      const branches = (round.branches || []).map((b) => ({ ...b, ...attempts.get(b.attempt_id) }));
      const promoted = branches.some((b) => b.status === "promoted");
      const failed = branches.filter((b) => b.status === "failed");
      const done =
        round.committed ??
        (progress.mode !== "parallel" && branches.length && branches.every((b) => b.finished || b.finished_at));
      const label = `第 ${round.round} 轮`;
      if (selected && branches.some((b) => b.candidate_snapshot_id === selected && b.status === "promoted"))
        owner = label;
      const rejected = branches.some((b) => b.status?.startsWith("rejected") || b.status === "no_change");
      const status = !done
        ? detail.status === "running"
          ? "进行中"
          : "未完成"
        : failed.length
          ? failed.length === branches.length
            ? "异常"
            : "部分异常"
          : promoted
            ? "已晋级"
            : rejected
              ? "未晋级"
              : "已结束";
      tabs.push({ key: round.round, label, status, failed: failed.length > 0 });
      if (done && (failed.length || promoted)) {
        const branch = failed[0] || branches.find((b) => b.status === "promoted");
        const stage =
          Object.keys(branch.stages || {}).find((key) => branch.stages[key] === "failed") ||
          (failed.length
            ? detail.calls?.find((c) => c.attempt_id === branch.attempt_id && c.status === "failed")?.stage
            : "");
        highlights.push({
          key: round.round,
          stage,
          at: branch.finished_at,
          failed: !!failed.length,
          text: `${label}${status}。` + (failed.length ? failureText(branch.reason, stage) : "候选版本已通过准入。"),
        });
      }
    }
    const audit = rt().finalEvaluation(detail);
    const testing = !!audit && !detail.stop_requested && activeEvaluations(detail).includes(audit);
    const complete = !!audit && rt().completeReport(audit);
    const interrupted = detail.execution?.status === "interrupted";
    const executionNote =
      interrupted && complete
        ? `${detail.execution.source === "container" ? "容器" : ""}执行状态为中断，最终评测记录已完整保存。请在实验详情中核对运行日志。`
        : "";
    const version = selected ? `${owner ? owner + "晋级的" : "选中的"}版本 ${selected.slice(0, 10)}` : "";
    if (audit) {
      const failed = (audit.complete === true && audit.coverage === 0) || (!complete && detail.status === "failed");
      const status = testing ? "进行中" : complete ? "已完成" : failed ? "执行失败" : "未完成";
      tabs.push({ key: "test", label: "最终评测", status, failed });
      highlights.push({
        key: "test",
        at: audit.started_at,
        text: `开始最终评测。${version ? "使用" + version + "。" : ""}`,
      });
      if (failed) {
        highlights.push({
          key: "test",
          failed: true,
          text: detail.status_detail || "最终评测覆盖率为 0%，没有有效作答。",
        });
      } else if (complete) {
        const metric = detail.config?.primary_metric;
        const score = detail.metrics?.test?.[metric];
        const label = metric === "correct" ? "正确率" : detail.config?.metric_definitions?.[metric]?.label || metric;
        const definition = metricDefinitionForValue(detail.config?.metric_definitions, metric, score);
        const result = Number.isFinite(score) ? `，测试集${label} ${formatMetric(score, definition)}` : "";
        highlights.push({ key: "test", complete: true, text: `最终评测已完成${result}。` });
      }
    }
    const picked = requested != null && rounds.find((row) => row.round === requested);
    const round = picked || rounds.at(-1);
    const key = picked ? picked.round : audit ? "test" : round?.round;
    const latest = tabs.find((tab) => tab.key === rounds.at(-1)?.round && !tab.inherited);
    const issue = latest?.failed ? `${latest.label}${latest.status}。` : "";
    return {
      tabs,
      key,
      highlights: highlights.slice(-4),
      testing,
      hasProgress: rt().hasQuestionProgress(audit),
      complete,
      version,
      audit,
      executionNote,
      parallel: progress?.mode === "parallel",
      liveKey: audit ? "test" : rounds.at(-1)?.round,
      historical: !!picked && (round !== rounds.at(-1) || !!audit),
      ...currentRound(detail, round),
      notice:
        issue +
        (testing && version ? `正在评测${version}，无需干预。` : complete && version ? `最终评测使用${version}。` : ""),
    };
  }

  function failureText(reason, stage) {
    if (reason?.includes("Broker create failed")) {
      return "Broker 未能创建执行任务，请核对镜像、推理策略和调用上限。";
    }
    if (reason?.includes("Invalid task_ids references")) {
      return "诊断报告中的任务编号引用未通过校验，可能存在编号重复、格式错误或引用了本轮采样以外的任务。";
    }
    if (reason?.includes("InvalidOperatorOutput")) return "算子返回的数据未通过输出校验。";
    return `${rt().STAGE_NAMES[stage] || "本轮"}执行失败。${reason || "未记录具体原因，请查看运行日志。"}`;
  }

  function explainStages(detail, history, stages, panels) {
    const calls = (detail.calls || []).filter(history.inRound);
    const attempts = (detail.attempts || []).filter(history.inRound);
    const branches = history.round?.branches || [];
    const single =
      !history.parallel && !(history.round?.implementation?.total > 1) && branches.length === 1 && attempts.length <= 1;
    const outcome = single ? attempts[0]?.status || branches[0].status : null;
    const closed = history.round?.committed ?? (single && branches[0].finished);
    let blocked = "";
    let failure;
    const skipped = [];
    for (const step of stages) {
      const panel = panels[step.stage];
      const failed = calls.filter(
        (c) => c.stage === step.stage && ["failed", "error", "timeout", "cancelled"].includes(c.status),
      );
      if (step.tone === "failed") {
        const reason = failed[0]?.reason || (single ? attempts[0]?.reason : "") || "";
        step.caption =
          step.counts.total > step.counts.failed
            ? "部分失败"
            : reason.includes("Broker create failed")
              ? "任务创建失败"
              : reason.includes("InvalidOperatorOutput")
                ? "输出校验失败"
                : "执行失败";
        const noCandidate = closed && outcome === "failed" && attempts[0] && !attempts[0].candidate_snapshot_id;
        panel.issue = {
          reason,
          text: failureText(reason, step.stage),
          impact: noCandidate ? "本轮未生成候选版本。" : "本阶段有调用失败，其他调用结果请查看阶段记录。",
          advice:
            history.executionNote ||
            (history.testing
              ? "最终评测仍在进行，无需恢复。请等待评测结果。"
              : detail.status === "running"
                ? "实验仍在运行，请关注后续进度。"
                : detail.recovery?.message || "可在实验详情中核对结果和可用检查点，再决定是否创建分支。"),
          calls: failed.filter((c) => c.details_available && c.call_id),
        };
        if (closed && outcome === "failed") {
          blocked = rt().STAGE_NAMES[step.stage];
          failure = panel.issue;
        }
      } else if (!step.counts.total && !step.activity && step.status !== "由编排处理") {
        if (blocked) {
          step.caption = "已跳过";
          step.status = `${blocked}失败，本轮未执行此阶段`;
          skipped.push(rt().STAGE_NAMES[step.stage]);
        } else if (closed && ["rejected_filter", "no_change"].includes(outcome) && step.stage === "gate") {
          step.caption = "已跳过";
          step.status = outcome === "no_change" ? "没有产生新版本" : "候选未通过筛选";
        } else if (!closed && detail.status === "running" && !detail.stop_requested && !history.audit) {
          step.caption = "待执行";
        }
      }
    }
    if (failure && skipped.length) failure.impact += `已跳过${skipped.join("、")}。`;
  }

  function orbitData(detail, job, history, stages) {
    if (evaluationOnly(detail)) return evaluationOrbit(detail, job.summary, history);
    const rows = detail.evaluation_progress || [];
    const active = history.historical ? [] : activeEvaluations(detail);
    const last = active.at(-1);
    const progress = (row) =>
      rt().hasQuestionProgress(row)
        ? `${row.role ? evaluationLabel(row) : row.split || "评测"} · 已评 ${row.evaluated_questions}/${row.question_count} 题`
        : "";
    const { round, inRound } = history;
    const attempts = (detail.attempts || []).filter(inRound);
    const byStage = {};
    for (const [stage] of rt().STAGES) {
      const calls = (detail.calls || []).filter((row) => row.stage === stage && inRound(row));
      const items = calls.map((call) =>
        [
          call.attempt_id,
          call.call_id,
          rt().STATUS[call.status]?.[0] || call.status,
          call.status !== "failed" && call.reason,
        ]
          .filter(Boolean)
          .join(" · "),
      );
      if (stage === "select") {
        for (const row of attempts) {
          if (row.parent_snapshot_id) items.unshift(`${row.attempt_id} · 父本 ${row.parent_snapshot_id.slice(0, 12)}`);
        }
      }
      for (const row of rows.filter(inRound)) {
        if (
          row.attempt_id &&
          ((stage === "rollout" && row.split === "train") || (stage === "gate" && row.split === "val"))
        ) {
          items.unshift(
            [row.attempt_id, progress(row), row.failed_samples && `失败 ${row.failed_samples}`]
              .filter(Boolean)
              .join(" · "),
          );
        }
      }
      byStage[stage] = items.slice(0, 12);
    }
    const panels = orbitPanels(detail, job, round, inRound);
    explainStages(detail, history, stages, panels);
    return {
      enabled: true,
      byStage,
      panels,
      history,
      progress: active.length > 1 ? `${active.length} 项评测进行中` : progress(last),
      baseline:
        last?.evaluation_id === "baseline" &&
        !last.complete &&
        !detail.phase?.attempts_started &&
        detail.status === "running",
      method: detail.config?.method,
    };
  }

  function monitorData(detail, job, history, stages) {
    if (!detail) return null;
    const error =
      detail.status === "failed" ? String(detail.status_detail || detail.job?.error || detail.error || "") : "";
    const failure = error.match(/"status"\s*:\s*"fail"[^{}]*?"reason"\s*:\s*"([^"\n]+)"/);
    const reason =
      failure?.[1] ||
      error.slice(-600) ||
      (history.audit?.complete && history.audit.coverage === 0 ? "最终评测覆盖率为 0%，没有有效作答。" : "");
    return {
      orbit: orbitData(detail, job, history, stages),
      reason: reason.includes("External Broker has no call budget for the selected model")
        ? "启动检查未通过：External Broker 未为所选模型配置调用预算。请核对实验模型与预算配置。"
        : reason,
      events: recentEvents(detail, null, 30),
      updated: detail.updated_at ? fmtTimeFull(detail.updated_at) : "",
    };
  }

  function progress(detail, history) {
    const phase = detail?.phase || {};
    const metrics = [];
    const attempt = phase.attempts_started;
    const audit = history?.audit;
    if (history?.hasProgress) {
      metrics.push({ label: "测试集已评题数", value: `${audit.evaluated_questions} / ${audit.question_count}` });
    }
    if (attempt != null && !evaluationOnly(detail)) {
      const planned = detail.config?.round_limit;
      const attemptCap = phase.max_attempts ?? detail.config?.max_attempts;
      const showCap = planned === null && ["gepa", "population"].includes(detail.config?.method) && attemptCap > 0;
      const limit = showCap || planned === undefined ? attemptCap : planned;
      const rounds = planned > 0 || detail.round_progress || phase.round_progress;
      metrics.push({
        label: showCap ? "尝试次数 / 上限" : rounds ? "轮次" : "尝试次数",
        value: limit > 0 && attempt <= limit ? `${attempt} / ${limit}` : String(attempt),
      });
    }
    const usage = tokenSummary(detail?.usage || {});
    if (Number.isFinite(usage.tokens)) {
      metrics.push({ label: usage.complete ? "Token" : "已知 Token", value: fmtTokens(usage.tokens) });
    }
    const calls = callCount(detail?.usage);
    if (calls) metrics.push(calls);
    const start = Date.parse(detail?.job?.started_at);
    const end = detail?.status === "running" ? Date.now() : Date.parse(detail?.job?.finished_at);
    if (end >= start) {
      const seconds = Math.floor((end - start) / 1000);
      metrics.push({ label: "运行时长", value: `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒` });
    }
    const metric = detail?.config?.primary_metric;
    const score = detail?.metrics?.val?.[metric];
    if (Number.isFinite(score)) {
      metrics.push(
        metric === "correct"
          ? {
              label: "验证集正确率",
              value: formatMetric(score, metricDefinitionForValue(detail.config.metric_definitions, metric, score)),
            }
          : { label: "验证集", value: fmtMetrics({ [metric]: score }, detail.config.metric_definitions) },
      );
    }
    const selected = detail && (retainedSnapshot(detail) || audit?.snapshot_id);
    if (selected) {
      metrics.push({
        label: evaluationOnly(detail) ? "评测版本" : "选中版本",
        value: selected.slice(0, 10),
        copy: selected,
      });
    }
    const test = detail?.evaluations?.findLast(
      (row) =>
        row.split === "test" &&
        !row.attempt_id &&
        rt().completeReport(row) &&
        (!selected || row.snapshot_id === selected),
    );
    if (test?.metrics) {
      const definitions = test.conditions?.metrics || detail.config?.metric_definitions;
      if (Number.isFinite(test.metrics[metric])) {
        const label = metric === "correct" ? "正确率" : definitions?.[metric]?.label || metric;
        metrics.push({
          label: "测试集" + label,
          value: formatMetric(
            test.metrics[metric],
            metricDefinitionForValue(definitions, metric, test.metrics[metric]),
          ),
        });
      } else {
        metrics.push({ label: "测试集", value: fmtMetrics(test.metrics, definitions) });
      }
    }
    const active = detail ? activeEvaluations(detail) : [];
    const activity =
      active.length > 1
        ? `${active.length} 项评测进行中`
        : active.map((row) => [evaluationLabel(row), evaluationQuantity(row)].filter(Boolean).join(" ")).join("");
    return {
      metrics,
      stages: detail ? pipelineStages(detail, history) : [],
      runStatus: detail?.stop_requested
        ? "停止中"
        : history?.testing
          ? "最终评测中"
          : rt().STATUS[detail?.status]?.[0] || "待确认",
      stage:
        detail?.recovery?.message ||
        history?.executionNote ||
        (detail?.status === "failed" && detail.status_detail) ||
        (history?.testing
          ? activity
          : history?.complete && detail.status === "running"
            ? "最终评测已完成，等待运行结束"
            : [phase.label, activity].filter(Boolean).join(" · ")) ||
        detail?.status_detail ||
        "",
      canStop: detail?.status === "running" && !detail.stop_requested && detail.execution?.can_stop !== false,
      recoveryGuide: needsRecoveryGuide(detail),
      canResume: Boolean(
        (detail?.resume_available || needsRecoveryGuide(detail)) &&
          !detail.stop_requested &&
          detail.status !== "running",
      ),
    };
  }

  function isHome(s) {
    return !s.id && !s.job?.run_name && !s.messages.length && !s.pendingContinue && !s.harnessGuidance;
  }

  function render(s) {
    if (suspended || !view || s !== session) return;
    syncEnvironment(s);
    const { job, detail, error } = s;
    const disabled = !s.root || !rt().state.catalog || s.root !== rt().state.root;
    const history = detail ? roundHistory(detail, s.round) : null;
    const live = progress(detail, history);
    const summary = runSummary(detail, job);
    if (rt().state.page === "agent") updateRunContext(job?.run_name, summary?.dataset);
    const legacy =
      detail?.checkpoint_available &&
      !Object.hasOwn(detail, "source_checkpoint") &&
      !evaluationOnly(detail) &&
      (!summary.target || !summary.scope || !summary.worker);
    const warning =
      detail?.sync?.sync_error ||
      detail?.archive_error ||
      (legacy ? "当前 Lab 服务返回的运行配置受限。请等实验结束后重启 Lab 服务，再刷新页面。无需重新运行实验。" : "");
    const harnesses = getHarnessesState();
    const profiles = rt().state.modelConfig?.profiles || [];
    const activeHarnessItem = harnesses?.items?.find((item) => item && item.id === s.runtime) || null;
    const defaultResolution = resolveProfileSelection({
      roleProfile: rt().state.modelConfig?.roles?.planner?.profile || "",
      harnessProfile: s.runtime === "codex" ? "" : activeHarnessItem?.profile || "",
      defaultId: rt().state.modelConfig?.default_id || "",
      profiles,
    });
    const defaultModel = defaultResolution.profile?.model || rt().state.settings?.model || "";
    const staleNotice = job?.run_name
      ? ""
      : !s.id && s.staleRuntime && !error && !s.pending
        ? `已保存的规划助手「${harnessLabel(harnesses, s.staleRuntime)}」当前不可用（${s.staleReason || "尚未接入"}），请切换可用助手或前往接入。`
        : !s.id && harnesses && !s.runtimes.some((r) => r.available) && !error && !s.pending
          ? "当前尚未接入可用的规划助手，请先接入 Harness 后使用。"
          : "";
    const pendingContinue = s.pendingContinue
      ? {
          ...s.pendingContinue,
          connected: s.pendingContinue.harnessId
            ? isHarnessConnected(harnesses, s.pendingContinue.harnessId, s.pendingContinue.role)
            : s.runtimes.some((r) => r.available),
          guide:
            harnesses?.items?.find((row) => row && row.id === s.pendingContinue.harnessId)?.guide ||
            s.pendingContinue.guide ||
            "",
        }
      : null;

    const recommendations = s.id || job?.run_name ? [] : recommendCases(s);
    view.render({
      ...live,
      threadId: s.id,
      discussion: !!s.discussion,
      monitor: monitorData(detail, { ...job, summary }, history, live.stages),
      caseChecks: recommendations,
      caseLoading: !s.caseCatalog,
      caseError: !Array.isArray(s.caseCatalog?.experiments) || s.caseCatalog.catalog_refreshing,
      guide: s.guideCase && inspectCase(s, s.guideCase),
      installingSwebench: Boolean(s.installingSwebench),
      installError: s.installError,
      runtimes: s.runtimes,
      runtime: s.runtime,
      staleRuntime: s.staleRuntime,
      staleRuntimeLabel: s.staleRuntime ? harnessLabel(harnesses, s.staleRuntime) : "",
      staleReason: s.staleReason,
      hasHarnessesMode: Boolean(harnesses),
      harnesses,
      plannerModel: s.plannerModel,
      defaultModel,
      defaultProfileId: rt().state.modelConfig?.default_id || "",
      defaultProfileSource: defaultResolution.source,
      modelConfigRoles: rt().state.modelConfig?.roles || {},
      profiles,
      plannerProfile: s.plannerProfile,
      roles: job?.roles || {},
      canSwitch: Boolean(job?.can_switch),
      runtimeLocked: Boolean(
        ((s.id || job?.run_name) && !job?.control_only && !s.discussion && !job?.can_switch) || s.pending || disabled,
      ),
      events: job?.events || [],
      dark: document.documentElement.dataset.theme === "dark",
      disabled,
      busy: Boolean(s.pending || job?.status === "planning" || (s.reading && !job?.run_name)),
      canStart: !disabled && !s.pending && !s.reading && !error && job?.status === "review",
      home: isHome(s),
      messages: s.messages.map((entry) => {
        if (!entry.runIntro || !detail) return entry;
        const context = [
          detail.source_checkpoint && `来源检查点 ${detail.source_checkpoint}`,
          summary.dataset,
          summary.method,
          summary.target && `Target ${summary.target}`,
          summary.worker && `优化执行器 ${summary.worker}`,
          summary.scope,
        ].filter(Boolean);
        return { ...entry, text: [`已打开实验 ${detail.name}。`, context.join(" · ")].filter(Boolean).join("\n") };
      }),
      draft: s.draft || "",
      pendingContinue,
      harnessGuidance: s.harnessGuidance,
      status: job?.status || "idle",
      notice: disabled
        ? "尚未连接，请在顶栏的「工作区」检查连接。"
        : error || s.pending || warning || staleNotice || (job?.status === "planning" ? job.message : ""),
      summary,
      preview: job?.status === "review" ? job.preview : "",
      canChat: job?.can_chat || (job?.run_name && job.status === "planning"),
      externalProposal: job?.origin === "mcp",
      canCancel: job?.can_cancel && !s.cancelling,
      controlBusy: Boolean(s.pending),
      proposal: assistantStore()?.pendingProposal(job),
      proposalResult: job?.action_proposal,
      canUndo: job?.can_undo,
      changedLines: job?.changed_lines,
      runName: job?.run_name || "",
      runStatus: job?.run_name ? live.runStatus : "",
      canStop: !error && live.canStop,
      canResume: !error && live.canResume,
    });
  }

  function remember(s, shouldPublish = false) {
    if (session !== s || rt().state.root !== s.root || !s.id) return;
    const store = assistantStore();
    const messages = snapshotMessages(s);
    if (store) {
      if (shouldPublish && s.job?.id) {
        store.commitJob(s.root, s.job, "agent", { remember: true, messages });
      } else {
        store.rememberJob(s.root, s.id);
        store.setConversation?.(s.root, s.id, messages);
      }
    } else {
      rt().labStorage.setItem(assistantJobKey(s.root), s.id);
    }
    const route = currentRoute();
    if (view && route.page === "agent" && route.jobId !== s.id) {
      // Pin refresh/back to this job without remounting the composer.
      try {
        history.replaceState(null, "", `#/agent/${s.id}`);
        rt().state.lastRouteHash = `#/agent/${s.id}`;
      } catch {
        // Embedded hosts may forbid history mutations. Keep the in-memory job.
      }
    }
  }

  function fromHistory(entry) {
    return { role: entry.role, user: entry.role === "user", text: entry.text, steps: entry.steps || [] };
  }

  function restoreMessages(s, entries) {
    s.messages = entries.map(fromHistory);
    if (entries.at(-1)?.status === "streaming") {
      s.liveMessage = s.messages.at(-1);
      s.liveMessage.streaming = true;
    }
  }

  function isStaleUpdate(current, incoming) {
    if (current?.status === "archived" && incoming.status !== "archived") return true;
    if (incoming.status === "archived") return false;
    if (!current || incoming.revision == null || current.revision == null) return false;
    if (incoming.revision !== current.revision) return incoming.revision < current.revision;
    if (current.run_name && !incoming.run_name) return true;
    if (incoming.status !== "planning") return false;
    if (current.status !== "planning") return true;
    // A late polling response can predate SSE, even if it carries no history.
    return (incoming.stream?.seq ?? 0) < (current.stream?.seq ?? 0);
  }

  function accept(s, job, options = {}) {
    if (s.id && s.id !== job.id) throw new Error("实验助手返回的任务与当前会话不一致。");
    if (s.discussion && job.run_name !== s.discussion) throw new Error("实验关联已变化，请刷新对话。");
    if (isStaleUpdate(s.job, job)) {
      if (options.messages) syncConversation(s);
      return;
    }
    if (options.messages?.length && !s.pending && !s.liveMessage) {
      restoreMessages(s, options.messages);
    }
    const changed = job.status !== s.job?.status || job.revision !== s.job?.revision;
    s.id = job.id;
    s.discussion = "";
    s.job = job;
    if (job.control_only && !s.runtime && !s.runtimePicked) {
      const { runtime, staleRuntime, staleReason } = fresh(s.root);
      Object.assign(s, { runtime, staleRuntime, staleReason });
    }
    if (job.status === "archived") {
      s.detail = null;
      s.error = job.message;
    }
    s.runtime = job.planner_runtime ?? s.runtime;
    s.plannerModel = job.planner_model ?? s.plannerModel;
    s.plannerProfile = job.planner_profile ?? s.plannerProfile;
    const harnesses = getHarnessesState();
    if (harnesses) s.runtimes = buildPlannerRuntimes(harnesses, s.runtime);
    if (!s.messages.length && job.history?.length) {
      const showAll = job.status === "planning" || job.status === "archived";
      s.messages = job.history.slice(0, showAll ? undefined : -1).map(fromHistory);
    }
    const steps = normalizeJobSteps(job);
    const stream = job.stream && typeof job.stream === "object" ? job.stream : {};
    const reasoning = String(stream.reasoning || "");
    const rawStreamText = String(stream.text || "");
    const clean = assistantStore()?.streamContent(rawStreamText) ?? { text: rawStreamText };

    if (job.status === "planning") {
      const live = ensureLiveMessage(s);
      live.streaming = true;
      live.steps = steps;
      live.reasoning = reasoning;
      live.text = clean.text;
      if (clean.generatingPlan) {
        live.statusHint = "正在整理实验配置…";
      } else if (!clean.text && !reasoning && job.run_name) {
        live.statusHint = "等待助手返回正文…";
      } else if (!clean.text && !reasoning && !steps.length) {
        live.statusHint = "正在规划实验方案…";
      } else {
        live.statusHint = "";
      }
      connectStream(s);
    } else {
      closeStream(s);
      if (changed && job.history?.at(-1)?.role === "harness_switched") {
        message(s, job.history.at(-1).text, false, { role: "harness_switched" });
      } else if (changed || s.liveMessage) {
        const replyText = String(job.reply || stream.reply || "").trim();
        let finalText = (job.status === "started" && job.history?.at(-1)?.text) || job.message || "";
        if (job.status === "review") {
          finalText = replyText || clean.text || job.message || "方案已生成，请核对后确认运行。";
        } else if (job.status === "clarify") {
          if (replyText && job.message && !replyText.includes(job.message)) {
            finalText = `${replyText}\n${job.message}`;
          } else {
            finalText = replyText || job.message || "";
          }
        }
        const finalizedSteps = steps.map((item) =>
          item.status === "running" ? { ...item, status: job.status === "failed" ? "error" : "done" } : item,
        );
        if (s.liveMessage && s.messages.includes(s.liveMessage)) {
          s.liveMessage.text = finalText;
          s.liveMessage.steps = finalizedSteps;
          s.liveMessage.reasoning = reasoning;
          s.liveMessage.streaming = false;
          s.liveMessage.statusHint = "";
        } else if (changed && (s.messages.at(-1)?.user || s.messages.at(-1)?.text !== finalText)) {
          message(
            s,
            finalText,
            false,
            finalizedSteps.length || reasoning ? { streaming: false, steps: finalizedSteps, reasoning } : null,
          );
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
    remember(s, options.publish !== false);
  }

  function schedule(s) {
    if (s !== session || suspended || !view || s.pending || s.reading) return;
    clearTimeout(timer);
    const planning = s.job?.status === "planning";

    const live =
      s.job?.run_name &&
      (!s.detail ||
        s.detail.stop_requested ||
        !["failed", "completed", "stopped", "archived", "exited"].includes(s.detail.status));
    const pollAssistant = planning && !s.streamSource;
    if (pollAssistant || live) {
      timer = setTimeout(
        () => {
          if (document.hidden) schedule(s);
          else refresh(s, false, !pollAssistant);
        },
        s.error ? 10000 : pollAssistant ? 1600 : 4000,
      );
    }
  }

  function progressText(detail, history) {
    const live = progress(detail, history);
    return [
      live.runStatus,
      live.stage === live.runStatus ? "" : live.stage,
      ...live.metrics.map((m) => `${m.label} ${m.value}`),
    ]
      .filter(Boolean)
      .join(" · ");
  }

  // Match whole questions only. A request to plan or revise an experiment may
  // mention results or progress without asking for the current run's metrics.
  function isProgressQuery(text, runName) {
    const question = text
      .replace(/\s/g, "")
      .replace(/[？?。！!]+$/, "")
      .replace(/^(?:请帮我|请|帮我)?(?:查询|查看|看看|刷新|检查|查一下|看一下)?/, "")
      .replace(/^(?:当前|现在|目前)?的?(?:这个实验|实验|任务|运行)?的?/, "");
    if (/^(?:进度|进展|状态|跑到哪了|跑到哪一步了)(?:如何|怎么样|到哪了|是多少|呢|了|吗)?$/.test(question)) return true;
    return (
      Boolean(runName) &&
      (/^(?:有什么问题|有问题吗|有没有问题|有报错吗|为什么失败了?|失败原因|怎么了)$/.test(question) ||
        /^(?:结果|得分|用量|token用量|正确率|轮次|版本)(?:如何|怎么样|是多少|呢)?$/i.test(question) ||
        /^(?:跑了|用了|消耗了|完成了)?多少(?:轮|次|题|个?token)(?:了)?$/i.test(question))
    );
  }

  function runCommand(text) {
    const command = text.replace(/[。！!]+$/, "").trim();
    if (/^(?:请|帮我)?停止(?:当前)?(?:实验|任务|运行)?$/.test(command)) return "stop";
    if (/^(?:请|帮我)?(?:恢复|继续)(?:当前)?(?:实验|任务|运行)?$/.test(command)) return "resume";
  }

  function noRunMessage(review) {
    return review ? "当前方案尚未启动。" : "当前对话没有关联实验，请从实验记录选择。";
  }

  function conversationIntent(text, job) {
    const help = assistantStore()?.helpText?.(text, job);
    if (help) return { answer: help };
    const command = text.replace(/[。！!]+$/, "").trim();
    if (job?.run_name) {
      if (job.can_chat && command === "继续") return {};
      const action = runCommand(command);
      if (action) return { action };
      if (job.can_chat) return {};
      if (/暂停/.test(command)) return { answer: "当前不支持原地暂停。停止后能否恢复取决于实验的检查点。" };
      if (isProgressQuery(command, job.run_name)) return { progress: true };
      return { answer: "可以查询进展、停止或恢复当前实验。要改用其他方案，请新建对话。" };
    }
    if (assistantStore()?.isStandalone?.() && isProgressQuery(command))
      return { answer: noRunMessage(job?.status === "review") };
    if (job?.status === "review" && /^(?:请|确认)?(?:开始|启动|运行|执行)(?:实验|任务|演进)?$/.test(command))
      return { answer: "请先核对方案和用量上限，再点击确认按钮启动真实实验。" };
    if (job?.id && !job.can_revise && !job.can_chat) return { answer: "当前会话无法修订，请刷新状态或新建对话。" };
    return {};
  }

  function fetchRun(root, name, lookup = false, uid) {
    const params = new URLSearchParams({ root, name });
    if (uid !== undefined) params.set("experiment_uid", uid || "legacy");
    const signal = typeof AbortSignal !== "undefined" ? AbortSignal.timeout?.(20000) : undefined;
    return api(`/api/run?${lookup ? "conversation=1&" : ""}${params}`, { signal });
  }

  async function readProgress(root, name, uid) {
    const detail = await fetchRun(root, name, false, uid);
    if (root !== rt().state.root || detail.name !== name) throw new Error("实验已切换，请重新查询。");
    return progressText(detail, roundHistory(detail));
  }

  async function refresh(s, answer = false, monitor = false) {
    if (suspended || (!s.id && !s.job?.run_name) || s.pending || session !== s || s.root !== rt().state.root) return;
    clearTimeout(timer);
    const request = Symbol();
    s.reading = request;
    if (!s.job?.run_name) render(s);
    try {
      const name = !monitor && s.job?.status === "planning" ? "" : s.job?.run_name;
      const store = assistantStore();
      const lookup = name && !s.discussion && ((!s.id && !s.detail) || s.job?.origin === "mcp");
      const result = name
        ? await fetchRun(s.root, name, lookup, s.id ? (s.job.experiment_uid ?? "") : s.job.experiment_uid)
        : store
          ? await store.fetchStatus(s.root, s.id, "agent")
          : await api(`${endpoint}?${new URLSearchParams({ root: s.root, id: s.id })}`);
      if (request !== s.reading || s !== session || s.root !== rt().state.root) return;
      s.error = "";
      if (name) {
        if (result.name !== name) throw new Error("收到其他实验的记录，请刷新。");
        if (!s.id) s.job = { ...s.job, experiment_uid: result.experiment_uid ?? "" };
        s.detail = result;
        if (lookup && result.conversation?.run_name === name && (!s.id || s.id === result.conversation.id)) {
          s.messages = s.messages.filter((entry) => !entry.runIntro);
          accept(s, result.conversation);
        }
        const timeline = roundHistory(result);
        if (!s.liveMessage && !evaluationOnly(result)) {
          for (const item of timeline.highlights) {
            const id = `${name}/${item.key}/${item.failed ? "failed" : item.complete ? "done" : "ready"}`;
            if (s.messages.some((entry) => entry.eventId === id)) continue;
            const time = item.at ? fmtTime(item.at, { short: true }) : "";
            message(s, [time, item.text].filter(Boolean).join(" · "), false, { eventId: id, highlight: item });
          }
        }
        if (answer && !s.liveMessage) {
          message(s, progressText(result, timeline));
          remember(s, true);
        }
      } else {
        accept(s, result);
        if (result.run_name && view) return refresh(s, answer, true);
      }
    } catch (error) {
      if (request === s.reading && error.code === "EXPERIMENT_CHANGED") {
        s.discussion = "";
        accept(s, { id: s.id, revision: s.job.revision, status: "archived", message: error.message });
      } else if (request === s.reading) s.error = `状态待确认：${error.message}。请刷新或查看实验记录。`;
    } finally {
      if (request === s.reading) {
        s.reading = null;
        render(s);
        schedule(s);
      }
    }
  }

  // Both entry points use the same unbound conversation, including unsaved model overrides.
  function plannerOptions(root) {
    if (root !== rt().state.root) return {};
    const s =
      session?.root === root && (session.job?.control_only || (!session.id && (!session.job || session.discussion)))
        ? session
        : fresh(root);
    syncEnvironment(s);
    const runtime = s.runtime || s.staleRuntime;
    if (!runtime) return {};
    const options = { planner_runtime: runtime };
    if (runtime !== "liteagent" && runtime !== "jiuwenswarm") return options;
    const config = rt().state.modelConfig;
    const harness = getHarnessesState()?.items.find((item) => item?.id === runtime);
    const profile = resolveProfileSelection({
      override: s.plannerProfile,
      roleProfile: config?.roles?.planner?.profile,
      harnessProfile: harness?.profile,
      defaultId: config?.default_id,
      profiles: config?.profiles,
    });
    if (profile.id) options.planner_profile = profile.id;
    if (s.plannerModel) options.planner_model = s.plannerModel;
    return options;
  }

  async function submit(s, action, prompt, templatePath) {
    clearTimeout(timer);
    s.reading = null;
    s.error = "";
    s.harnessGuidance = null;
    const job = s.job;
    const control = action === "stop" || action === "resume";
    const decision = action === "approve" || action === "reject";
    const proposing = action === "start" || control;
    const harnesses = getHarnessesState();
    s.pending = {
      plan: "正在提交需求…",
      role: "正在校验角色与模板…",
      switch: "正在交接对话…",
      undo: "正在恢复上一版草稿…",
      start: "正在准备确认卡…",
      approve: "正在提交已确认的操作…",
      reject: "正在取消提案…",
      stop: "正在准备确认卡…",
      resume: "正在准备确认卡…",
    }[action];
    if (action === "plan") ensureLiveMessage(s);
    render(s);
    try {
      if (action === "switch") {
        const result = await assistantStore().switchPlanner(s.root, job, prompt);
        if (s !== session || s.root !== rt().state.root) return;
        accept(s, result);
      } else if (action === "undo") {
        const restored = await assistantStore().undoDraft(s.root, job);
        if (s !== session || s.root !== rt().state.root) return;
        accept(s, restored);
      } else if (decision || proposing) {
        const store = assistantStore();
        const result = decision
          ? await store.decideProposal(s.root, job, prompt, action === "approve", prompt.ack)
          : await store.proposeControl(s.root, job, action);
        if (s !== session || s.root !== rt().state.root) return;
        accept(s, result);
        if (action === "approve" && controlMessage(prompt.action)) {
          s.detail = null;
          message(s, controlMessage(prompt.action));
        }
      } else {
        const body = { root: s.root, action };
        if (!job && action === "plan" && templatePath) {
          body.template_path = templatePath;
          if (s.caseMode?.path === templatePath) body.execution_mode = s.caseMode.mode;
        }
        if (job?.id) Object.assign(body, { id: job.id, revision: job.revision });
        if (action === "plan" && (!job?.id || job.control_only)) {
          Object.assign(body, plannerOptions(s.root));
          if (s.discussion) Object.assign(body, { run_name: s.discussion, experiment_uid: job.experiment_uid ?? "" });
        }
        if (action === "role") {
          // An empty override lets the server resolve role, Harness and workspace defaults.
          Object.assign(body, { role: prompt.role, backend: prompt.backend, profile: prompt.profile || "" });
        } else body.prompt = prompt;
        const store = assistantStore();
        let response;
        if (store) {
          if (action === "plan") response = await store.submitPlan(body, "agent");
          else if (action === "role") response = await store.changeRole(body, "agent");
          else response = await post(endpoint, body);
        } else {
          response = await post(endpoint, body);
        }
        if (s !== session || s.root !== rt().state.root) return;
        accept(s, response);
      }
    } catch (error) {
      if ((decision || proposing) && job?.id) {
        const latest = await assistantStore()
          .fetchStatus(s.root, job.id)
          .catch(() => null);
        if (s !== session || s.root !== rt().state.root) return;
        if (latest) accept(s, latest);
      }
      if (!control) closeStream(s);
      const guidance = extractHarnessErrorGuidance(error, harnesses, action, typeof prompt === "string" ? prompt : "");
      if (guidance) {
        s.harnessGuidance = guidance;
        if (action === "plan" && typeof prompt === "string" && prompt.trim()) {
          s.pendingContinue = {
            prompt: prompt.trim(),
            templatePath,
            harnessId: guidance.harnessId,
            harnessLabel: guidance.label,
            guide: guidance.guide,
            reason: guidance.message,
          };
        }
      }
      s.error =
        action === "role"
          ? guidance
            ? error.message
            : ""
          : s.id
            ? `${error.message}。请先刷新状态，再决定是否重试。`
            : error.message;
      if (action === "plan" && s.liveMessage && s.messages.includes(s.liveMessage)) {
        s.liveMessage.text = error.message;
        s.liveMessage.streaming = false;
        s.liveMessage.statusHint = "";
        s.liveMessage = null;
        syncConversation(s);
      } else {
        message(s, error.message);
      }
    } finally {
      s.pending = false;
      render(s);
      if (view && s === session && !s.error && s.job?.run_name) refresh(s, false, Boolean(s.streamSource));
      else schedule(s);
    }
  }

  async function cancelGeneration(s) {
    const job = s.job;
    if (!job?.can_cancel || s.cancelling) return;
    s.cancelling = true;
    render(s);
    try {
      const result = await assistantStore().cancelGeneration(s.root, job.id, job.revision);
      if (session === s && s.root === rt().state.root) accept(s, result);
    } catch (error) {
      if (job.revision === s.job?.revision && s.job.status === "planning") s.error = error.message;
    } finally {
      s.cancelling = false;
      if (session === s) {
        render(s);
        schedule(s);
      }
    }
  }

  function controlMessage(action) {
    if (action === "stop") return "已提交停止请求，等待确认退出。";
    if (action === "resume") return "已提交恢复请求，等待框架检查。";
    return "";
  }

  function controlRun(s, action) {
    const live = progress(s.detail);
    const stop = action === "stop";
    if (s.error || !(stop ? live.canStop : live.canResume)) {
      message(s, "当前状态不支持此操作，请刷新进度或查看实验详情。");
      render(s);
      return;
    }
    if (!stop && needsRecoveryGuide(s.detail)) return guideRecovery(s.job.run_name, s.detail);
    return submit(s, action);
  }

  function send(s, text, templatePath) {
    if (!text || text.length > 6000 || s.job?.status === "planning") return false;
    syncEnvironment(s);
    s.draft = "";
    message(s, text, true);
    const harnesses = getHarnessesState();
    const intent = templatePath || s.discussion ? {} : conversationIntent(text, s.job);
    if (intent.answer) {
      message(s, intent.answer);
      if (!s.id && !s.job) assistantStore()?.setConversation?.(s.root, "", snapshotMessages(s));
    } else if (intent.action) controlRun(s, intent.action);
    else if (intent.progress) refresh(s, true);
    else if (s.id && !s.job?.can_revise && !s.job?.can_chat) {
      message(s, "当前会话无法修订，请刷新状态或新建对话。");
    } else {
      const unconnected = !s.job?.can_chat && detectUnconnectedHarnessIntent(text, harnesses);
      if (unconnected) {
        s.harnessGuidance = null;
        s.pendingContinue = {
          prompt: text,
          templatePath,
          harnessId: unconnected.id,
          role: unconnected.role,
          harnessLabel: unconnected.label,
          guide: unconnected.guide,
          reason: unconnected.reason,
        };
        message(s, `${unconnected.label} ${unconnected.role}：${unconnected.reason}。需求已保留，尚未调用模型。`);
      } else if (harnesses && plannerUnbound(s) && !s.runtime) {
        const missingLabel = s.staleRuntime ? harnessLabel(harnesses, s.staleRuntime) : "规划助手";
        s.harnessGuidance = null;
        s.pendingContinue = {
          prompt: text,
          templatePath,
          harnessId: s.staleRuntime || "",
          role: "planner",
          harnessLabel: missingLabel,
          guide: harnesses.items.find((item) => item && item.id === s.staleRuntime)?.guide || "",
          reason: s.staleReason || "当前尚未接入可用的规划助手",
        };
        message(
          s,
          s.staleRuntime
            ? `原规划助手「${missingLabel}」当前不可用（${s.staleReason || "尚未接入"}），已为你保留当前需求，未产生计费。请先接入或切换可用助手后再继续。`
            : "当前尚未接入可用的规划助手，已为你保留当前需求，未产生计费。请先接入 Harness 后一键继续。",
        );
      } else {
        s.pendingContinue = null;
        submit(s, "plan", text, templatePath);
      }
    }
    if (s.id && !s.pending && !s.liveMessage) remember(s);
    render(s);
    return true;
  }

  function usesArtifactRunner(row) {
    return row.path?.startsWith("artifact:") || row.optimization_objects?.includes("artifact");
  }

  function eligibleCase(row) {
    return (
      row.path &&
      !row.error &&
      !row.frozen_only &&
      row.max_attempts !== 0 &&
      row.benchmark &&
      (row.backend || usesArtifactRunner(row))
    );
  }

  function describeCase(row) {
    const benchmark = row.benchmark;
    const label = row.scenario_label?.trim();
    const fallback = benchmark
      .replace(/[_-]+/g, " ")
      .trim()
      .replace(/^[a-z]/, (c) => c.toUpperCase());
    const title =
      caseNames.get(benchmark) ||
      (label && label !== benchmark && !/^[\w.-]+[-_][\w.-]+$/.test(label) ? label : fallback);
    const backend = KNOWN_HARNESS_LABELS[row.backend] || row.backend || "Artifact";
    const scope = row.scope?.rules;
    const skill = scope?.length === 1 && scope[0].component === "skill";
    const meta = [backend, skill ? "单技能优化" : row.method === "component" ? "组件优化" : row.method]
      .filter(Boolean)
      .join(" · ");
    const counts = ["train", "val", "test"].map((split) => row.counts?.[split]);
    const size = counts.every((n) => Number.isSafeInteger(n) && n >= 0)
      ? counts.reduce((total, n) => total + n, 0)
      : null;
    const limit = caseRoundLimit(row);
    const rounds =
      limit > 0 ? `最多 ${limit} 轮` : row.rounds_per_epoch > 0 ? `每周期 ${row.rounds_per_epoch} 轮` : "沿用模板设置";
    const quick = window.rsiLabHost?.runtime === "standalone" && row.quick_num_epochs && row.rounds_per_epoch;
    const budget = quick
      ? `${row.quick_num_epochs} 个周期，最多优化 ${Math.min(row.max_attempts, row.quick_num_epochs * row.rounds_per_epoch)} 轮（尝试保护上限 ${row.max_attempts} 次）`
      : rounds;
    const grading = row.preflight?.grading_requires_docker ? "官方评分需要 Docker" : "";
    const images = row.preflight?.grading_image_policy;
    const preparation = images === "local" ? "需预装评分镜像" : images === "on_demand" ? "评分时按需下载镜像" : "";
    const metering = row.preflight?.usage_source === "local_acp" ? "Token 由 Agent 上报" : "";
    const strategy = [grading, preparation, budget, size ? `共 ${size} 题` : "", metering].filter(Boolean).join(" · ");
    const modes = row.execution_modes?.length > 1 ? row.execution_modes.map((option) => option.mode) : [];
    return { path: row.path, benchmark, title, meta, strategy, modes, mode: row.execution_mode };
  }

  function caseRoundLimit(row) {
    if (row.round_limit !== undefined) return row.round_limit;
    // Older catalogs only distinguish the attempt cap for single-attempt rounds.
    return row.method === "component" ? row.max_attempts : null;
  }

  function recommendCases(s) {
    const catalog = s.caseCatalog;
    if (!Array.isArray(catalog?.experiments) || catalog.catalog_refreshing) return [];
    const candidates = catalog.experiments.filter(eligibleCase).map((row) => ({
      row,
      check: checkDependencies(s, row),
    }));
    // Choose a recipe independently of card order. Preserve catalog order for equal variants.
    candidates.sort(
      (a, b) =>
        Number(!!b.check.ready) - Number(!!a.check.ready) ||
        Number(b.row.origin === "example") - Number(a.row.origin === "example") ||
        Number(!!a.row.official_variant) - Number(!!b.row.official_variant) ||
        (caseRoundLimit(a.row) ?? Infinity) - (caseRoundLimit(b.row) ?? Infinity) ||
        (a.row.rounds_per_epoch ?? Infinity) - (b.row.rounds_per_epoch ?? Infinity),
    );
    const cards = new Map();
    for (const { row, check } of candidates) {
      if (!cards.has(row.benchmark)) cards.set(row.benchmark, { ...describeCase(row), ...check });
    }
    const rank = (key) => (caseNames.has(key) ? caseOrder.indexOf(key) : caseOrder.length);
    return [...cards.values()].sort(
      (a, b) =>
        Number(!!b.ready) - Number(!!a.ready) ||
        rank(a.benchmark) - rank(b.benchmark) ||
        a.benchmark.localeCompare(b.benchmark, "en"),
    );
  }

  function inspectCase(s, selected) {
    const catalog = s.caseCatalog;
    if (!Array.isArray(catalog?.experiments) || catalog.catalog_refreshing) {
      return { title: selected.title, label: "待复查", issues: ["未取得最新模板清单，请检查工作区连接并重新检查。"] };
    }
    const row = catalog.experiments.find(
      (item) => item.path === selected.path && item.benchmark === selected.benchmark && eligibleCase(item),
    );
    if (!row)
      return {
        title: selected.title,
        label: "模板已变更",
        action: "manual",
        issues: ["原模板已不可用，请关闭后重新选择。不会自动替换为其他模板。"],
      };
    const { mode, modes } = selected;
    const preflight = mode && mode !== row.execution_mode ? row.mode_preflight?.[mode] : row.preflight;
    return { title: selected.title, modes, mode, ...checkDependencies(s, { ...row, preflight }) };
  }

  function checkDependencies(s, row) {
    if (window.rsiLabHost?.runtime === "standalone" && row.quick_error) {
      return { label: "快捷预算不可用", issues: [row.quick_error], action: "manual" };
    }
    const harnesses = getHarnessesState() || s.caseCatalog.harnesses;
    const check = row.preflight;
    if (
      !check ||
      check.unknown ||
      (check.docker_required !== false && typeof check.docker !== "boolean") ||
      !Array.isArray(check.missing_images) ||
      !Array.isArray(check.missing_environment)
    ) {
      return { label: "待复查", issues: ["无法确认模板依赖，请检查服务版本和模板配置后重新检查。"] };
    }
    if (check.needs_connection && !rt().state.modelConfig?.revision) {
      return { label: "待配置模型", issues: ["请在「环境配置 → 模型管理」保存默认模型连接。"], action: "settings" };
    }
    if (check.broker_error) {
      return { label: "隔离服务配置不匹配", issues: [check.broker_error], notices: check.notices || [] };
    }
    const preflightIssues = Array.isArray(check.issues) ? check.issues.filter(Boolean) : [];
    const notices = Array.isArray(check.notices) ? check.notices.filter(Boolean) : [];
    const images = check.missing_images;
    const extraImages = images.filter((img) => !preflightIssues.some((line) => line.includes(img)));
    const fields = check.missing_environment;
    const missing = [...new Set(row.missing || [])].filter((key) => key !== row.runtime_image);
    const roles = [];
    if (harnesses && !usesArtifactRunner(row)) {
      for (const [role, id] of [
        ["target", row.backend],
        ["worker", row.worker_backend],
      ]) {
        if (id && !isHarnessConnected(harnesses, id, role)) roles.push(`${harnessLabel(harnesses, id)} · ${role}`);
      }
    }
    if (harnesses && !isHarnessConnected(harnesses, s.runtime, "planner")) roles.push("规划助手");
    const packages = check.python_issues || [];
    const workspaceIssue = check.workspace_issue;
    const count =
      preflightIssues.length +
      missing.length +
      roles.length +
      extraImages.length +
      fields.length +
      packages.length +
      (workspaceIssue ? 1 : 0);
    const dockerUnavailable = check.docker_required !== false && !check.docker;
    if (!dockerUnavailable && !count) {
      const hasOnlineNotice = notices.some((item) => item.includes("联网"));
      return {
        label: hasOnlineNotice
          ? "本地就绪 · 首次需联网"
          : check.grading_requires_docker
            ? "基础环境已就绪"
            : "本地预检通过",
        ready: true,
        notices,
      };
    }
    const issues = [...preflightIssues, ...roles.map((role) => `在环境配置中接入并启用 ${role}。`)];
    if (workspaceIssue) issues.push(workspaceIssue);
    if (packages.length) issues.push("Lab 的 Python 环境需要 " + packages.join("、") + "。");
    if (dockerUnavailable) {
      issues.push(
        check.grading_requires_docker
          ? "SWE-Bench 官方评分需要 Docker 运行测试。请启动 Docker 服务，确认当前用户能执行 docker image ls 后重新检查。"
          : "无法读取本地镜像。请启动 Docker Desktop，确认当前用户可访问 Docker 后重新检查。",
      );
    } else if (images.length) {
      if (extraImages.length) {
        issues.push(`缺少本地镜像：${extraImages.join("、")}。`);
      }
      if (check.build) issues.push("请先按案例 README 准备基础镜像，再在仓库根目录执行：", check.build);
      else if (row.runner === "cannbench-product") issues.push("按 containers/cannbench/README.md 构建运行镜像。");
      else issues.push(`按模板 ${row.path} 的说明准备上述镜像，再重新检查。`);
    }
    if (fields.length) issues.push(`请在模型设置或运行环境中补齐：${fields.join("、")}。不要在对话中发送密钥。`);
    if (missing.length && row.runner === "cannbench-product") {
      const paths = {
        CANNBENCH_ROOT: "包含 tasks/level1/exp 的任务根目录",
        CANN_RESOURCES_ROOT: "CANN 资源目录",
        MODEL_CONFIG_DIR: "包含 config.yaml 的执行模型配置目录",
        SSH_KNOWN_HOSTS: "验证机的 known_hosts 文件",
        INITIAL_PROJECT: "初始算子工程压缩包",
        GRADING_CONFIG: "验证机评分配置 YAML",
      };
      const keys = missing.filter((key) => Object.hasOwn(paths, key));
      if (keys.length)
        issues.push(
          "在 containers/cannbench/.env.rsi-lab 中填写以下路径（相对路径从仓库根目录计算）：",
          ...keys.map((key) => `${key}：${paths[key]}`),
        );
      if (missing.includes("CORSI_CANNBENCH_PASSWORD"))
        issues.push(
          "在服务环境或 containers/cannbench/credentials.env 中设置 CORSI_CANNBENCH_PASSWORD。不要在对话中发送密码。",
        );
      if (missing.includes("corsi-cannbench-runtime:local"))
        issues.push("启动 Docker，按 containers/cannbench/README.md 构建 corsi-cannbench-runtime:local 镜像。");
      for (const key of missing) {
        if (
          !Object.hasOwn(paths, key) &&
          !["CORSI_CANNBENCH_PASSWORD", "corsi-cannbench-runtime:local"].includes(key)
        ) {
          issues.push(`按 containers/cannbench/README.md 检查 ${key}。`);
        }
      }
    } else if (missing.length) {
      issues.push(`在手动配置中检查模板 ${row.path}，补齐：${missing.join("、")}。`);
    }
    const dedupedIssues = [...new Set(issues)];
    if (workspaceIssue) return { label: "Git 工作区未就绪", issues: dedupedIssues, notices };
    if (packages.length && !dockerUnavailable && count === packages.length) {
      return { label: "Python 依赖未就绪", issues: dedupedIssues, notices, setupCommand: check.setup_command || "" };
    }
    const onlyImagesMissing =
      count > 0 &&
      count === preflightIssues.length + extraImages.length &&
      images.length > 0 &&
      preflightIssues.every((line) => line.includes("Docker 镜像"));
    const label = dockerUnavailable
      ? "Docker 不可用"
      : onlyImagesMissing || count === images.length
        ? "缺少运行镜像"
        : count === preflightIssues.length && preflightIssues.length > 0
          ? "缺少运行依赖"
          : count === fields.length
            ? "缺少运行配置"
            : `缺 ${count} 项依赖`;
    return {
      label,
      issues: dedupedIssues,
      notices,
      setupCommand: check.setup_command || "",
      action: roles.length ? "connect-harness" : "manual",
    };
  }

  // A recheck never submits a plan. Only an explicit click on a ready card can send.
  async function refreshCases(s, selected = null) {
    const request = (s.caseRequest = Symbol());
    const generation = rt().state.catalogReady;
    const before = getHarnessesState();
    s.pending = "正在检查案例依赖…";
    render(s);
    let catalog;
    try {
      catalog = await api(`/api/bootstrap?root=${encodeURIComponent(s.root)}&refresh=1`);
    } catch {
      catalog = {};
    }
    if (s.caseRequest !== request) return;
    s.caseRequest = null;
    s.pending = false;
    if (s !== session || s.root !== rt().state.root || suspended || !view || s.id) return;
    if (generation !== rt().state.catalogReady) return render(s);
    s.caseCatalog = catalog || {};
    // An explicit recheck can discover a changed installation. Never revert a newer settings update.
    if (catalog?.harnesses && getHarnessesState() === before) {
      rt().state.harnesses = catalog.harnesses;
      if (catalog.capabilities && window.rsiLabHost) window.rsiLabHost.capabilities = catalog.capabilities;
      syncEnvironment(s);
    }
    if (selected) {
      if (inspectCase(s, selected).ready) {
        s.guideCase = null;
        s.caseMode = selected.modes?.length ? { path: selected.path, mode: selected.mode } : null;
        return send(
          s,
          `使用已注册模板 ${selected.path} 为「${selected.title}」生成演进方案。` +
            "沿用模板的算子、评测协议、轮次和预算。若条件不满足请先澄清，不要替换任务。",
          selected.path,
        );
      }
      s.guideCase = selected;
    }
    render(s);
  }

  function openHome(root) {
    closeStream(session);
    const store = assistantStore();
    if (!root) {
      const frontend = window.rsiLabHost?.frontendRoot;
      if (frontend) {
        store.clearJob(frontend, "agent");
        const url = new URL(location.href);
        url.searchParams.set("root", frontend);
        url.hash = "#/agent";
        location.assign(url);
        return;
      }
    }
    if (store?.clearJob) store.clearJob(root, "agent");
    else rt().labStorage.removeItem(assistantJobKey(root));
    rt().state.lastViewedRun = null;
    session = fresh(root);
    loadCases(session);
    clearTimeout(timer);
    if (location.hash !== "#/agent") location.hash = "#/agent";
    render(session);
  }

  function act(action, value) {
    const s = session;
    if (action === "threads") return assistantStore().listThreads(s.root);
    if (action === "delete-thread") {
      return assistantStore()
        .deleteThread(value.workspace_root, value.thread_id)
        .then(() => {
          if (session === s && s.id === value.thread_id) act("new");
        });
    }
    if (action === "discuss" || action === "show-run") {
      const path = action === "discuss" ? "#/agent/discuss/" : "#/runs/";
      const hash = path + encodeURIComponent(value.name);
      if (value.workspace_root && value.workspace_root !== s.root) {
        const url = new URL(location.href);
        url.searchParams.set("root", value.workspace_root);
        url.hash = hash;
        location.assign(url);
      } else {
        location.hash = hash;
      }
      return;
    }
    if (action === "open-thread") {
      const id = value.thread_id;
      if (!id) return;
      if (value.workspace_root !== s.root) {
        const url = new URL(location.href);
        url.searchParams.set("root", value.workspace_root);
        url.hash = `#/agent/${id}`;
        location.assign(url);
      } else if (s.id !== id) {
        location.hash = `#/agent/${id}`;
      }
      return;
    }
    if (action === "case-close") {
      s.installError = "";
      s.guideCase = null;
      return;
    }
    if (action === "round") {
      s.round = value;
      render(s);
      return;
    }
    if (action === "record") {
      const { callId, part, offset } = value;
      if (!s.detail?.calls?.some((row) => row.call_id === callId && row.details_available)) return;
      const query = new URLSearchParams({
        root: s.root,
        name: s.job.run_name,
        experiment_uid: s.job.experiment_uid || "legacy",
        call_id: callId,
        part,
        offset: String(offset),
      });
      return api(`/api/call-record?${query}`);
    }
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
    } else if (!s.root || s.root !== rt().state.root || !rt().state.catalog || s.pending) return false;
    else if (action === "settings") {
      location.hash = "#/settings";
    } else if (s.id && s.job?.can_switch && ["runtime", "planner-profile", "switch-model"].includes(action)) {
      const runtime = action === "runtime" ? value : s.runtime;
      if (!s.runtimes.some((item) => item.id === runtime && item.available)) return;
      const selection = { planner_runtime: runtime };
      if (action === "planner-profile") selection.planner_profile = value;
      if (action === "switch-model") {
        selection.planner_profile = s.plannerProfile;
        selection.planner_model = value.trim();
      }
      return submit(s, "switch", selection);
    } else if (action === "planner-profile" && plannerUnbound(s) && s.runtime !== "codex") {
      s.plannerProfile = value;
      s.plannerModel = "";
      render(s);
    } else if (action === "role" && !s.reading && s.job?.status === "review") {
      submit(s, "role", value);
    } else if (
      action === "runtime" &&
      plannerUnbound(s) &&
      s.runtimes.some((row) => row.id === value && row.available)
    ) {
      s.runtime = value;
      s.runtimePicked = true;
      s.staleRuntime = "";
      s.staleReason = "";
      if (value === "codex") {
        s.plannerModel = "";
        s.plannerProfile = "";
      }
      render(s);
    } else if (action === "model" && plannerUnbound(s) && s.runtime && s.runtime !== "codex") {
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
      if (plannerUnbound(s)) {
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
      submit(s, "plan", prompt, pending.templatePath);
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
      openHome(s.root);
    } else if (action === "cancel") return cancelGeneration(s);
    else if (action === "monitor-refresh" && s.job?.run_name && !s.reading) return refresh(s, false, true);
    else if (action === "refresh") refresh(s, true, Boolean(s.job?.run_name));
    else if (action === "case" && !s.id) {
      const selected = recommendCases(s).find((item) => item.path === value);
      if (!selected) return false;
      s.guideCase = selected;
      render(s);
    } else if (action === "case-mode" && !s.id && s.guideCase?.modes?.includes(value)) {
      s.guideCase.mode = value;
      render(s);
    } else if (action === "case-plan" && !s.id && s.guideCase && inspectCase(s, s.guideCase).ready) {
      return refreshCases(s, s.guideCase);
    } else if (action === "case-refresh" && !s.id) {
      return refreshCases(s);
    } else if (action === "send") return send(s, value.trim());
    else if (action === "undo" && !s.reading && s.job?.status === "review" && s.job.can_undo) submit(s, "undo");
    else if (action === "proposal" || action === "dismiss-proposal") {
      const card = assistantStore()?.pendingProposal(s.job);
      if (!card || card.proposal_id !== value?.proposal_id || card.action !== value.action) return;
      if (action === "dismiss-proposal") return submit(s, "reject", card);
      if (s.error || (card.requires_host_auth_ack && value.ack !== true)) return;
      if (card.action === "start" && (s.reading || s.job.status !== "review")) return;
      if (card.action === "stop" && !progress(s.detail).canStop) return;
      if (card.action === "resume" && !progress(s.detail).canResume) return;
      return submit(s, "approve", value);
    } else if (action === "start" && !s.error && !s.reading && s.job?.status === "review") {
      const card = assistantStore()?.pendingProposal(s.job);
      return card ? act("proposal", { ...card, ack: value?.ack }) : submit(s, action);
    } else if (action === "stop" || action === "resume") controlRun(s, action);
  }

  function leave(keepView = false) {
    clearTimeout(timer);
    closeStream(session);
    suspended = true;
    if (session?.caseRequest) {
      session.caseRequest = null;
      session.pending = false;
    }
    if (session) session.guideCase = null;
    if (keepView) {
      view?.suspend();
      return;
    }
    view?.destroy();
    view = null;
    $("agentPage").replaceChildren();
  }

  function loadCases(s) {
    const generation = rt().state.catalogReady;
    if (s.caseGeneration === generation && s.caseCatalog) return;
    s.caseGeneration = generation;
    s.caseCatalog = generation ? null : rt().state.catalog;
    if (!generation) return;
    Promise.resolve(generation)
      .catch(() => null)
      .then((catalog) => {
        if (s !== session || suspended || generation !== rt().state.catalogReady || s.caseCatalog || s.caseRequest)
          return;
        if (catalog?.catalog_refreshing && !s.pending && !s.id && !s.messages.length) return refreshCases(s);
        s.caseCatalog = catalog || {};
        render(s);
      });
  }

  function activeRun(root) {
    return session?.root === root ? session.job?.run_name : undefined;
  }

  function enter(root, jobId, connected, runName) {
    suspended = false;
    const store = assistantStore();
    const id = runName
      ? ""
      : jobId ||
        (connected && (store ? store.storedJobId(root) : rt().labStorage.getItem(assistantJobKey(root)))) ||
        "";
    const discussion = runName && currentRoute().discussion ? runName : "";
    const different = runName
      ? activeRun(root) !== runName || Boolean(discussion) !== Boolean(session?.discussion)
      : id !== session?.id || (!id && session?.job?.run_name);
    if (root !== session?.root || different) {
      clearTimeout(timer);
      closeStream(session);
      session = fresh(root, id);
      if (runName) {
        session.discussion = discussion;
        session.job = { status: "started", run_name: runName, can_chat: Boolean(discussion) };
        const intro = discussion
          ? "已开启独立对话，可询问本次实验的进度、结果或报错。"
          : "已打开实验 " + runName + "。";
        message(session, intro, false, { runIntro: true });
      }
    }
    const cached = (!runName || session.id) && store?.getConversation?.(root, session.id || "");
    if (cached?.length && !session.pending && !session.liveMessage && cached.length > session.messages.length) {
      restoreMessages(session, cached);
    }
    if (!session.pending) syncEnvironment(session);
    if (!view) {
      const host = document.createElement("div");
      $("agentPage").replaceChildren(host);
      view = window.createAgentView(host, act);
    }
    if (connected && !id && !runName && !session.pending) loadCases(session);
    if (session.job && !runName) remember(session);
    render(session);
    if (connected && (id || runName)) refresh(session);
  }

  function refreshTheme() {
    if (session && !suspended) render(session);
  }

  function benchmarkLabel(value) {
    return caseNames.get(String(value).toLowerCase()) || value;
  }

  assistantStore()?.subscribe?.(({ root, job, source, cleared, messages }) => {
    if (source === "agent" || !session || session.root !== root) return;
    if (session.job?.run_name && !session.id) return;
    if (cleared) {
      if (session.id && !session.pending) {
        closeStream(session);
        clearTimeout(timer);
        session = fresh(root);
        if (!suspended && view) {
          loadCases(session);
          render(session);
        }
      }
      return;
    }
    if (!job?.id) return;
    // A first submission can finish after the user follows the bee's link to Agent Home.
    if (!session.id && (session.pending || assistantStore()?.storedJobId(root) !== job.id)) return;
    if (session.id && session.id !== job.id) return;
    try {
      accept(session, job, { publish: false, messages });
      if (!suspended && view) {
        render(session);
        if (job.status === "planning") schedule(session);
      }
    } catch {
      // Ignore mismatched updates from concurrent sessions.
    }
  });

  return {
    enter,
    leave,
    activeRun,
    goHome(root) {
      if (session?.root === root && isHome(session) && rt().state.page === "agent") {
        window.scrollTo(0, 0);
        return;
      }
      openHome(root);
    },
    plannerOptions,
    refreshTheme,
    benchmarkLabel,
    conversationIntent,
    readProgress,
  };
})();
