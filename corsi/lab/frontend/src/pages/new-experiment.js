// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// New experiment configuration, method/scope/operator selectors, YAML editor, dataset jobs, and image picker.

import { api, post, withRoot } from "../api/client.js";
import { hooks, registerHooks } from "../hooks.js";
import { labStorage, state } from "../state/store.js";
import { $, escapeHtml, toast } from "../ui/dom.js";
import { pad2 } from "../utils/format.js";

// Keep shared helpers imported for explicit module dependency tracking while dispatching via hooks.
void api;
void post;
void toast;

export function renderHealth(health, payload) {
  const chips = [];
  const base = state.catalog && currentBase();
  const needsRuntimeImage = Boolean(
    $("imageInput").value.trim() ||
      state.settings?.image?.trim() ||
      base?.case_images?.length ||
      base?.optimization_objects?.includes("artifact"),
  );
  const check = base?.mode_preflight?.[$("executionMode")?.value] || base?.preflight;
  for (const issue of check?.issues || []) {
    chips.push(`<span class="chip bad">${escapeHtml(issue)}</span>`);
  }
  if (check?.missing_images?.length) {
    chips.push(`<span class="chip bad">缺少镜像：${escapeHtml(check.missing_images.join("、"))}</span>`);
  }
  if (check?.missing_environment?.length) {
    chips.push(`<span class="chip bad">缺少环境变量：${escapeHtml(check.missing_environment.join("、"))}</span>`);
  }
  for (const notice of check?.notices || []) {
    chips.push(`<span class="chip warn">${escapeHtml(notice)}</span>`);
  }
  const grading = check?.grading_requires_docker;
  const packages = check?.python_issues || [];
  if (check?.workspace_issue) {
    chips.push(`<span class="chip bad">Git 工作区未就绪：${escapeHtml(check.workspace_issue)}</span>`);
  }
  if (packages.length) {
    chips.push(`<span class="chip bad">Python 依赖：${escapeHtml(packages.join("、"))}</span>`);
  }
  if (check?.setup_command) {
    chips.push(`<code class="chip">${escapeHtml(check.setup_command)}</code>`);
    chips.push('<button type="button" class="btn ghost small" data-recheck-preflight="1">重新检测</button>');
  }
  const needsDocker = check?.docker_required ?? (needsRuntimeImage || grading);
  if (grading) chips.push('<span class="chip">官方评分需要 Docker</span>');
  if (check?.grading_image_policy === "on_demand") chips.push('<span class="chip">评分时按需下载镜像</span>');
  if (check?.grading_image_policy === "local") chips.push('<span class="chip">需预装评分镜像</span>');
  if (check?.usage_source === "local_acp") {
    chips.push('<span class="chip">Token 由 Agent 上报，未经网关核验</span>');
  }
  if (needsDocker) {
    chips.push(
      !health.docker_available
        ? '<span class="chip bad">Docker 缺失</span>'
        : health.docker_error
          ? '<span class="chip warn">Docker 查询失败</span>'
          : '<span class="chip ok">Docker 就绪</span>',
    );
    if (needsRuntimeImage && health.docker_available && !health.docker_error) {
      const count = health.image_count ?? (health.images || []).length;
      chips.push(
        count
          ? `<span class="chip ok">${count} 个 CO-RSI 镜像</span>`
          : '<span class="chip warn">无 CO-RSI 镜像</span>',
      );
    }
  }
  const modelEnv = payload.model_env || {};
  const envReady = modelEnv.has_key;
  chips.push(
    envReady
      ? '<span class="chip ok model-credential">模型凭证就绪</span>'
      : '<span class="chip warn clickable model-credential" data-open-api="1">缺少模型凭证 · 点此填写</span>',
  );
  const warnings = (health.warnings || []).filter(
    (item) =>
      (needsDocker || !item.startsWith("本机未找到配置的镜像")) &&
      !item.startsWith("未找到模型凭证") &&
      !item.startsWith("未找到 docker") &&
      !item.startsWith("docker 查询失败"),
  );
  warnings.forEach((item) => {
    chips.push(`<span class="chip warn">${escapeHtml(item)}</span>`);
  });
  const holder = $("ticker");
  if (holder) {
    holder.title = [needsDocker && health.docker_error, ...warnings].filter(Boolean).join("\n");
  }
  $("configHint").innerHTML = chips.join(" ");
}

export function harnessReady(id, role) {
  return (
    !id ||
    !state.harnesses ||
    state.harnesses.items.some((item) => item.id === id && item.connected && item.ready.includes(role))
  );
}

export function templateAvailable(item) {
  return (
    !item.error &&
    (isFileRecipe(item) ||
      (harnessReady(item.backend, "target") && (item.frozen_only || harnessReady(item.worker_backend, "worker"))))
  );
}

export function renderAgentBackends(backends) {
  const list = backends?.length
    ? backends
    : [
        { id: "liteagent", label: "沿用算子配置" },
        { id: "codex", label: "codex" },
        { id: "workswarm", label: "workswarm" },
      ];
  $("agentBackend").innerHTML = list
    .filter((item) => item.id === "liteagent" || harnessReady(item.id, "worker"))
    .map((item) => `<option value="${escapeHtml(item.id)}">${escapeHtml(item.label)}</option>`)
    .join("");
  $("agentBackend").addEventListener("change", updateAgentHint);
  updateAgentHint();
}

export function updateAgentHint() {
  const backend = $("agentBackend").value;
  const hints = {
    liteagent: "agentic_mutator 沿用算子配置；其余算子使用各自的配置。",
    codex: "仅配置 agentic_mutator。选中该算子时，镜像需提供 codex CLI。",
    workswarm: "仅配置 agentic_mutator。选中该算子时，镜像需提供 jiuwenswarm-process。",
  };
  $("agentHint").textContent = hints[backend] || "";
}

export function syncSettingsToForm(payload) {
  const settings = payload.settings || {};
  $("imageInput").value = settings.image || "";
  if (settings.agent_backend && harnessReady(settings.agent_backend, "worker")) {
    $("agentBackend").value = settings.agent_backend;
  }
  if (settings.agent_model) {
    $("agentModel").value = settings.agent_model;
  }
  updateAgentHint();
  renderModelEnv(payload.model_env);
}

export function renderModelEnv(modelEnv) {
  const node = $("apiState");
  const hint = $("apiHint");
  if (!node) {
    return;
  }
  const ready = Boolean(modelEnv?.has_key);
  node.textContent = ready ? "已配置" : "未配置";
  node.className = "chip small " + (ready ? "ok" : "warn");
  node.title = ready ? "已保存模型连接" : "需要模型的实验请先在环境配置中保存默认连接";
  if (hint) {
    hint.textContent = ready ? "默认连接 · " + (state.settings?.model || "已配置") : "请在环境配置中添加模型连接";
  }
}

export async function refreshTemplateHistory() {
  if (Array.isArray(state.catalog?.recent_templates)) {
    return;
  }
  try {
    const result = await hooks.api(`/api/jobs?root=${encodeURIComponent(state.root)}`);
    state.catalog.recent_templates = Object.values(result.jobs || {})
      .filter((job) => job.experiment)
      .sort((left, right) => String(right.started_at || "").localeCompare(String(left.started_at || "")))
      .map((job) => job.experiment);
  } catch {
    state.catalog.recent_templates = [];
  }
}

export function isBundledTemplate(item) {
  if (item.origin === "example" || item.origin === "profile") {
    return true;
  }
  if (item.composed && item.path.split("/").length === 3) {
    return true;
  }
  if (item.scope?.kind === "frozen" && /(^|\/)transfer\//.test(item.path)) {
    return true;
  }
  return item.path.startsWith(`${item.benchmark}/`) && !item.path.slice(item.path.indexOf("/") + 1).includes("/");
}

export function isFileRecipe(base) {
  return (
    base?.configuration_kind === "file_recipe" ||
    base?.configuration_kind === "model_runner" ||
    base?.path?.startsWith("artifact:") ||
    base?.path?.startsWith("model:") ||
    base?.optimization_objects?.includes("artifact") ||
    base?.optimization_objects?.includes("model")
  );
}

export function renderExperimentSelectors() {
  const experiments = (state.catalog.experiments || []).filter(templateAvailable);
  const select = $("benchmarkSelect");
  const previous = select.value;
  const objectsByScenario = new Map();
  const labels = new Map();
  for (const item of experiments) {
    const id = item.benchmark || "未标注";
    const objects = objectsByScenario.get(id) || new Set();
    for (const object of item.optimization_objects || ["harness"]) {
      objects.add(object);
    }
    objectsByScenario.set(id, objects);
    labels.set(id, item.scenario_label || labels.get(id) || id);
  }
  const artifact = [...labels.keys()].filter((id) => objectsByScenario.get(id).has("artifact"));
  const model = [...labels.keys()].filter((id) => objectsByScenario.get(id).has("model"));
  const harness = [...labels.keys()].filter(
    (id) => !objectsByScenario.get(id).has("artifact") && !objectsByScenario.get(id).has("model"),
  );
  const group = (title, ids) =>
    ids.length
      ? `<optgroup label="${title}">${ids
          .map((id) => `<option value="${escapeHtml(id)}">${escapeHtml(labels.get(id))}</option>`)
          .join("")}</optgroup>`
      : "";
  select.innerHTML =
    '<option value="">全部场景</option>' +
    group("Harness 优化", harness) +
    group("产物优化", artifact) +
    group("模型优化", model);
  const objectSelect = $("optimizationObject");
  const hasModelOption = [...objectSelect.options].some((option) => option.value === "model");
  if (model.length && !hasModelOption) {
    objectSelect.add(new Option("Model", "model"));
  }
  if (!model.length && hasModelOption) {
    if (objectSelect.value === "model") {
      objectSelect.value = "harness";
    }
    for (const option of [...objectSelect.options]) {
      if (option.value === "model") {
        objectSelect.remove(option.index);
      }
    }
  }
  const activeObject = objectSelect.value;
  const available = [...labels.keys()].filter((id) => objectsByScenario.get(id).has(activeObject));
  select.value = available.includes(previous)
    ? previous
    : activeObject === "harness" && available.includes("searchqa")
      ? "searchqa"
      : available[0] || "";
  renderBaseOptions();
}

export function renderBaseOptions(preferredPath = "") {
  const benchmark = $("benchmarkSelect").value;
  const object = $("optimizationObject").value;
  const candidates = (state.catalog.experiments || []).filter(
    (item) =>
      templateAvailable(item) &&
      (!benchmark || (item.benchmark || "未标注") === benchmark) &&
      (item.optimization_objects || ["harness"]).includes(object),
  );
  const artifact =
    object === "artifact" || object === "model" || (candidates.length > 0 && candidates.every(isFileRecipe));
  const harness = $("harnessBase");
  $("harnessBaseField").hidden = artifact;
  const backendOf = (item) => item.backend || "";
  const backends = [...new Set(artifact ? [] : candidates.map(backendOf))];
  const previousBackend = harness.value;
  const preferredBase = candidates.find((item) => item.path === preferredPath);
  const labels = { liteagent: "LiteAgent", jiuwenswarm: "JiuwenSwarm" };
  harness.replaceChildren(...backends.map((id) => new Option(labels[id] || id || "由模板决定", id)));
  harness.disabled = backends.length <= 1;
  harness.value =
    preferredBase && !artifact
      ? backendOf(preferredBase)
      : previousBackend && backends.includes(previousBackend)
        ? previousBackend
        : backends.includes("liteagent")
          ? "liteagent"
          : backends.find(Boolean) || "";
  const entries = new Map(
    candidates.filter((item) => artifact || backendOf(item) === harness.value).map((item) => [item.path, item]),
  );
  const bundled = [...entries.values()].filter((item) => isFileRecipe(item) || isBundledTemplate(item));
  const research = new Map();
  for (const item of bundled) {
    if (!item.research_group) {
      continue;
    }
    if (!research.has(item.research_group)) {
      research.set(item.research_group, []);
    }
    research.get(item.research_group).push(item);
  }
  const researchLabels = {
    transfer: "研究 · 冻结 Harness 跨数据集迁移",
  };
  $("counts").disabled = artifact;
  $("templateImport").disabled = artifact;
  $("yamlOpen").textContent = artifact ? "预览 Recipe YAML" : "高级选项 · 编辑 YAML";
  const recent = [...new Set(state.catalog.recent_templates || [])]
    .map((path) => entries.get(path))
    .filter((item) => item && !isBundledTemplate(item))
    .slice(0, 3);
  const recentPaths = new Set(recent.map((item) => item.path));
  const workspace = [...entries.values()].filter((item) => !isBundledTemplate(item) && !recentPaths.has(item.path));
  const group = (label, items) =>
    !items.length
      ? ""
      : `<optgroup label="${label}">${items
          .map((item) => {
            const counts = item.counts || {};
            const title = isFileRecipe(item)
              ? item.name
              : `${item.path} · T${counts.train ?? "—"}/V${counts.val ?? "—"}/T${counts.test ?? "—"}`;
            return `<option value="${escapeHtml(item.path)}">${escapeHtml(title)}</option>`;
          })
          .join("")}</optgroup>`;
  const ordered = [...bundled, ...recent, ...workspace];
  const select = $("baseSelect");
  select.innerHTML =
    group(
      "场景自带",
      bundled.filter((item) => !item.research_group),
    ) +
    [...research].map(([id, items]) => group(escapeHtml(researchLabels[id] || id), items)).join("") +
    group("近期运行", recent) +
    group("工作目录", workspace);
  const preferred =
    ordered.find((item) => item.path === preferredPath) ||
    bundled.find((item) => item.path.endsWith("/evolution.yaml")) ||
    ordered[0];
  select.disabled = !preferred;
  ["createBtn", "runBtn"].forEach((id) => {
    $(id).disabled = !preferred;
  });
  $("yamlOpen").disabled = !preferred || object === "artifact" || object === "model";
  if (preferred) {
    select.value = preferred.path;
    applyBaseDefaults(preferred);
  } else {
    if ($("executionModeField")) $("executionModeField").hidden = true;
    applyTemplateImage(null);
    $("benchmarkMeta").textContent =
      object === "model"
        ? state.catalog.model_warnings?.join(" · ") || "当前场景暂无模型模板。"
        : artifact
          ? state.catalog.artifact_warnings?.join(" · ") || "当前场景暂无产物模板。"
          : "";
    select.innerHTML = '<option value="">暂无兼容任务模板</option>';
    renderMethodOptions(null);
  }
}

export async function importTemplate(file) {
  if (!file) {
    return;
  }
  const button = $("templateImport");
  button.disabled = true;
  try {
    if (!Array.isArray(state.catalog.method_templates)) {
      throw new Error("请重新启动 Lab 服务以加载新版接口，再导入模板。");
    }
    if (file.size > 256 * 1024) {
      throw new Error("模板文件不能超过 256 KB。");
    }
    const result = await hooks.post(
      "/api/experiment",
      withRoot({
        action: "import-template",
        filename: file.name,
        content: await file.text(),
        benchmark: $("benchmarkSelect").value,
      }),
    );
    if (!result.template) {
      throw new Error("当前 Gateway 未加载模板导入功能。");
    }
    state.catalog = await hooks.api(`/api/bootstrap?root=${encodeURIComponent(state.root)}&refresh=1`);
    hooks.renderExperimentSelectors();
    $("benchmarkSelect").value = result.benchmark;
    $("optimizationObject").value = "harness";
    renderBaseOptions(result.template);
    hooks.toast("任务模板已导入", "ok");
  } catch (error) {
    hooks.toast(error.message, "bad");
  } finally {
    $("templateFile").value = "";
    button.disabled = false;
  }
}

export function currentBase() {
  const path = $("baseSelect").value;
  return (state.catalog.experiments || []).find((item) => item.path === path) || null;
}

export const DEFAULT_FULL_POOL = ["aime", "searchqa"];
let attemptsBeforeMethod;

export function defaultAttempts() {
  return state.catalog?.scale_defaults?.max_attempts ?? 3;
}

export function supportsFullPool(item) {
  return Boolean(
    item &&
      item.dataset_source !== "local" &&
      (state.catalog?.scale_defaults?.full_pool_benchmarks || DEFAULT_FULL_POOL).includes(item.benchmark),
  );
}

export function usesPresetDefaults(item) {
  return Boolean(item?.research_group || item?.official_variant || item?.execution_mode);
}

export function applyBaseDefaults(item) {
  if (!item) {
    return;
  }
  const modes = item.execution_modes || [];
  const picker = $("executionMode");
  if (picker && $("executionModeField")) {
    $("executionModeField").hidden = modes.length < 2;
    picker.innerHTML = modes
      .map(
        ({ mode }) =>
          `<option value="${escapeHtml(mode)}">${mode === "os_light" ? "本机运行" : "Docker 容器"}</option>`,
      )
      .join("");
    picker.value = item.execution_mode || "";
    picker.onchange = () => {
      const selected = modes.find((option) => option.mode === picker.value);
      applyTemplateImage(selected?.runtime_image || null);
      updateYamlStatus();
    };
  }
  applyTemplateImage(item.runtime_image || null);
  updateYamlStatus();
  attemptsBeforeMethod = undefined;
  const frozen = item.scope?.kind === "frozen";
  $("maxAttempts").disabled = frozen;
  const artifact = isFileRecipe(item);
  const configured = artifact || usesPresetDefaults(item);
  $("maxAttempts").value = frozen ? 0 : configured ? (item.max_attempts ?? defaultAttempts()) : defaultAttempts();
  $("tokenLimit").value = configured ? (item.token_limit ?? "") : "";
  $("tokenLimit").disabled = item.runner === "cannbench-product";
  const sched = item.scheduling || {};
  const quotas = sched.quotas || {};
  $("maxOperatorCalls").value =
    quotas.search?.frontier ?? sched.parallelism ?? item.concurrency?.max_operator_calls ?? "";
  $("maxActiveWorkers").value =
    quotas.compute?.slots ?? sched.parallelism ?? item.concurrency?.max_active_workers ?? "";
  const counts = item.counts || {};
  const complete = supportsFullPool(item);
  const useTemplateSample = configured || !complete || item.path.endsWith("-pilot.yaml");
  $("counts").value =
    useTemplateSample && [counts.train, counts.val, counts.test].every((value) => Number.isInteger(value))
      ? `${counts.train}/${counts.val}/${counts.test}`
      : "";
  $("counts").placeholder = complete ? "完整数据集，或填写 8/4/4" : "例如 8/4/4";
  const meta = [];
  if (item.research_group && item.method) {
    meta.push(item.method.toUpperCase());
  }
  if (item.backend) {
    meta.push(`agent:${item.backend}`);
  }
  if (item.scoring) {
    meta.push(`scoring:${item.scoring}`);
  }
  if (item.total_timeout) {
    meta.push(`timeout:${Math.round(item.total_timeout / 60)}min`);
  }
  if (item.runner === "cannbench-product") {
    meta.push(item.operator, "支持四路并行优化", "可编辑范围 project/**");
    if (item.missing?.length) {
      meta.push(`缺少依赖：${item.missing.join("、")}`);
    }
  }
  $("benchmarkMeta").textContent = meta.join(" · ");
  renderMethodOptions(item);
}

export function applyTemplateImage(image) {
  if ((state.templateImage?.recommended || null) === image) {
    refreshImageHealth();
    return;
  }
  const input = $("imageInput");
  const picker = $("imageList");
  const previous = state.templateImage?.previous ?? input.value;
  if (image || input.value === state.templateImage?.recommended) {
    input.value = image || previous;
    const exists = [...picker.options].some((option) => option.value === input.value);
    picker.value = exists ? input.value : "__custom__";
    input.hidden = exists;
  }
  state.templateImage = image ? { recommended: image, previous } : null;
  refreshImageHealth();
}

export function refreshImageHealth() {
  if (state.catalog) renderHealth(state.health || {}, state.catalog);
}

export const BUNDLED_METHOD_TEMPLATES = [
  {
    id: "gepa",
    label: "GEPA",
    description:
      "适合问答、检索或代码生成等有逐题反馈的任务。通过反思与 Pareto 候选选择优化系统提示词，按评测调用预算停止。",
    operators: {
      select: "gepa_pareto_selector",
      rollout: "gepa_minibatch_sampler",
      diagnose: "gepa_reflection",
      optimize: "gepa_instruction",
      filter: "gepa_minibatch_guard",
      gate: "population_admission_gate",
    },
  },
  {
    id: "opro",
    label: "OPRO",
    description: "适合能够重复打分的问答、推理或代码生成任务。利用候选提示词的历史成绩，批量搜索更好的系统提示词。",
    operators: {
      diagnose: "opro_history",
      optimize: "opro_text",
      filter: "resource_guard",
    },
  },
  {
    id: "ace",
    label: "ACE",
    description: "适合反复遇到类似失败模式的问答、推理或工具任务。把成功策略和失败教训积累到系统提示词中的经验手册。",
    operators: {
      rollout: "ace_task_stream_sampler",
      diagnose: "ace_playbook_reflector",
      optimize: "ace_playbook_updater",
      filter: "ace_playbook_guard",
    },
  },
  {
    id: "ahe",
    label: "AHE",
    fixed_operator_stages: ["gate"],
    description:
      "适合工具调用、代码等 Agent 任务。优化 Harness 的运行流程、工具、配置和提示词，需要场景开放这些资源供编辑。",
    operators: {
      rollout: "full_or_random_sampler",
      diagnose: "ahe_debugger",
      optimize: "ahe_agentic_mutator",
      filter: "ahe_manifest_filter",
      gate: "ahe_attribution_gate",
    },
  },
];

export function availableMethods() {
  return state.catalog?.method_templates || BUNDLED_METHOD_TEMPLATES;
}

export function currentMethod() {
  return availableMethods().find((item) => item.id === $("methodSelect").value);
}

export function renderMethodOptions(base) {
  $("paperModels").hidden = !base?.paper_template;
  const select = $("methodSelect");
  const preset = (base?.research_group || base?.official_variant) && base.method;
  const label = preset ? `沿用配方 · ${preset.toUpperCase()}` : "沿用任务模板 / 手动配置";
  select.replaceChildren(new Option(base ? label : "暂无兼容方法", ""));
  const artifact = isFileRecipe(base);
  if (artifact) {
    select.options[0].textContent = "手动配置阶段算子";
  }
  select.disabled = !base;
  if (base) {
    for (const method of availableMethods()) {
      if (!(method.optimization_objects || ["harness"]).includes($("optimizationObject").value)) {
        continue;
      }
      const availability = base.method_availability?.[method.id];
      const reason = availability?.reason || base.scope_error || "模板未提供此方法";
      const option = new Option(availability?.available ? method.label : `${method.label} · ${reason}`, method.id);
      option.disabled = !availability?.available;
      option.title = option.disabled ? reason : "";
      select.add(option);
    }
  }
  select.value = "";
  hooks.applyMethod();
}

export function applyMethod() {
  const method = currentMethod();
  const base = currentBase();
  const cannParallel = base?.runner === "cannbench-product" && method?.id === "tree_exploration";
  $("cannParallelFields").hidden = !cannParallel;
  const description = method?.description || base?.description || "";
  const gatewayHint = Array.isArray(state.catalog?.method_templates)
    ? ""
    : "更新 Lab 服务后可使用方法模板与 YAML 导入。";
  const ahe = base?.method_availability?.ahe;
  const aheHint = base?.scope?.kind !== "frozen" && ahe?.available === false ? `AHE：${ahe.reason}` : "";
  $("methodDescription").textContent = [description, aheHint, gatewayHint].filter(Boolean).join(" ");
  const attempts = $("maxAttempts");
  if (method && attemptsBeforeMethod === undefined) {
    attemptsBeforeMethod = attempts.value;
    attempts.value = "";
  } else if (!method && attemptsBeforeMethod !== undefined) {
    if (!attempts.value) {
      attempts.value = attemptsBeforeMethod;
    }
    attempts.placeholder = "";
    attemptsBeforeMethod = undefined;
  }
  renderEditableScope();
  updateYamlStatus();
  renderOperatorFields();
}

export function scopeIdentity() {
  return JSON.stringify([state.root, $("baseSelect").value, $("methodSelect").value, $("optimizationObject").value]);
}

export function displayScope(selection) {
  const frozen = selection.kind === "frozen";
  const scopePaths = $("scopePaths");
  scopePaths.dataset.frozen = String(frozen);
  const configurable = selection.kind === "files" && selection.available;
  const entries = configurable ? selection.files : selection.rules;
  if (frozen) {
    $("scopeMessage").textContent =
      selection.frozen_reason === "transfer"
        ? "本次仅评估迁移得到的资源，演进次数为 0。"
        : "本次仅评估初始资源，演进次数为 0。";
  } else {
    const message = configurable
      ? "勾选要写入配置的具体文件。"
      : selection.kind === "instruction"
        ? "由所选方法固定为 Target 指令文件。"
        : entries?.length
          ? "沿用模板的路径规则及模块，通配规则会保留。"
          : "当前模板未开放可编辑资源。";
    $("scopeMessage").textContent = selection.reason || message;
  }
  const groups = new Map();
  for (const { path, component, modules } of selection.available || frozen ? entries || [] : []) {
    const group = modules?.length ? modules.join(" / ") : component || "";
    if (!groups.has(group)) {
      groups.set(group, []);
    }
    const tag = configurable ? "label" : "div";
    const checkbox = configurable ? `<input type="checkbox" value="${escapeHtml(path)}" checked />` : "";
    groups.get(group).push(`<${tag} class="scope-choice">${checkbox}<code>${escapeHtml(path)}</code></${tag}>`);
  }
  scopePaths.hidden = groups.size === 0;
  scopePaths.innerHTML = [...groups]
    .map(([group, items]) => {
      const heading = group ? `<span class="meta">${escapeHtml(group)}</span>` : "";
      return `<div role="group" aria-label="${escapeHtml(group)}">${heading}${items.join("")}</div>`;
    })
    .join("");
}

export async function renderEditableScope() {
  const base = currentBase();
  const method = $("methodSelect").value;
  const identity = scopeIdentity();
  const request = Symbol();
  state.scopeRequest = request;
  state.scopeSelection = null;
  $("editableScope").hidden = !base;
  $("scopePaths").innerHTML = "";
  $("scopePaths").hidden = true;
  if (!base) {
    return;
  }
  if (isFileRecipe(base)) {
    const files = (base.editable_files || []).map((path) => ({ path, component: "artifact" }));
    displayScope({ available: true, kind: "files", files });
    if (files.length) {
      $("scopeMessage").textContent = "勾选允许改动的文件，其余文件保留为只读参考。";
    }
    return;
  }
  if (!state.catalog?.scope_control) {
    displayScope({ available: false, reason: "当前 CO-RSI 项目未提供范围查询。" });
    return;
  }
  $("scopeMessage").textContent = "正在读取编辑范围…";
  let selection;
  try {
    ({ selection } = await hooks.post("/api/experiment", withRoot({ action: "scope", base: base.path, method })));
  } catch (error) {
    selection = { available: false, reason: error.message };
  }
  if (state.scopeRequest !== request || scopeIdentity() !== identity) {
    return;
  }
  state.scopeSelection = { identity, ...selection };
  if (method) {
    $("maxAttempts").placeholder = selection.loop?.max_attempts ?? "";
  }
  if (selection.available || selection.kind === "frozen") {
    const frozen = selection.kind === "frozen";
    $("maxAttempts").disabled = frozen;
    if (frozen) {
      $("maxAttempts").value = 0;
    }
  }
  displayScope(selection);
  const source = state.yamlSource;
  if (source?.assistant && source.scopeIdentity === identity) {
    if (source.editablePaths) {
      for (const input of $("scopePaths").querySelectorAll("input"))
        input.checked = source.editablePaths.includes(input.value);
    }
    source.template = yamlTemplateSelection();
  }
  renderOperatorFields();
  updateYamlStatus();
  if (state.gallery) {
    hooks.updateGalleryDependencies();
  }
}

export function selectedScope() {
  return [...$("scopePaths").querySelectorAll("input:checked")];
}

export function renderOperatorFields() {
  const base = currentBase();
  const method = currentMethod();
  const inherited = {
    ...(base?.operators || {}),
    ...(method?.optimization_objects?.includes("artifact") ? method.operators : {}),
  };
  if (base?.operators?.filter) {
    inherited.filter = base.method_operators?.[method?.id]?.filter || base.operators.filter;
  }
  if (method?.id === "artifact_single" && base?.operators?.gate) {
    inherited.gate = base.method_operators?.[method.id]?.gate || base.operators.gate;
  }
  const container = $("operatorFields");
  const stages = state.catalog?.stages || [];
  const operators = state.catalog?.operators || [];
  const artifact = isFileRecipe(base);
  const resolved = state.scopeSelection?.identity === scopeIdentity() ? state.scopeSelection : null;
  const effective = resolved?.operators || method?.operators || inherited;
  const overrides = assistantSource()?.operators || {};
  const fixed = resolved?.fixed_operator_stages || method?.fixed_operator_stages || base?.fixed_operator_stages || [];
  let editable = false;
  container.innerHTML = stages
    .filter(({ stage }) => (method || base?.method ? Object.hasOwn(effective, stage) && effective[stage] : true))
    .map((stage) => {
      const artifactOptions =
        (method?.optimization_objects?.includes("artifact")
          ? base?.runner === "cannbench-product"
            ? base.operator_choices?.[stage.stage]
            : method.operator_choices?.[stage.stage]
          : base?.operator_choices?.[stage.stage]) || [];
      const isLocked =
        (method && !artifact) ||
        fixed.includes(stage.stage) ||
        base?.locked_operator_stages?.includes(stage.stage) ||
        (artifact && !artifactOptions.length);
      if (isLocked) {
        const fixedSuffix = fixed.includes(stage.stage) ? "（固定）" : "";
        const label = escapeHtml((overrides[stage.stage] || effective[stage.stage] || "—") + fixedSuffix);
        return (
          `<label class="operator-row"><span><i class="dot set"></i>${escapeHtml(stage.label)}</span>` +
          `<select data-stage="${escapeHtml(stage.stage)}" disabled><option>${label}</option></select></label>`
        );
      }
      editable = true;
      const options = artifact
        ? artifactOptions.filter((name) => name !== inherited[stage.stage]).map((name) => ({ name }))
        : operators.filter(
            (item) => item.stage === stage.stage && (item.registered || item.name === inherited[stage.stage]),
          );
      const inheritLabel = effective[stage.stage] || "保持未覆盖";
      const optionHtml = [`<option value="">${escapeHtml(inheritLabel)}</option>`]
        .concat(
          options
            .filter((item) => item.name !== effective[stage.stage])
            .map(
              (item) =>
                `<option value="${escapeHtml(item.name)}" title="${escapeHtml(item.summary || "")}">` +
                `${escapeHtml(item.name)}</option>`,
            ),
        )
        .join("");
      return (
        `<label class="operator-row"><span><i class="dot"></i>${escapeHtml(stage.label)}</span>` +
        `<select data-stage="${escapeHtml(stage.stage)}">${optionHtml}</select></label>`
      );
    })
    .join("");
  if (editable) {
    container.innerHTML += '<button class="btn ghost small" type="button" id="resetOperators">恢复默认</button>';
  }
  if (artifact && base.operator_configs) {
    const flowDefaults = method?.optimization_objects?.includes("artifact")
      ? {
          ...method.orchestrator_config,
          ...base.orchestrator_config,
          ...(method.id === "artifact_group" ? { num_agents: base.task_agents?.length } : {}),
        }
      : base.orchestrator_config;
    const operatorDefaults = { ...(method?.operator_configs || base.operator_configs) };
    for (const stage of Object.keys(base.operator_configs)) {
      if (stage === "filter" || base.operators?.[stage] === inherited[stage]) {
        operatorDefaults[stage] = base.operator_configs[stage];
      }
    }
    const flowPlaceholder = escapeHtml(JSON.stringify(flowDefaults || {}, null, 2));
    const operatorPlaceholder = escapeHtml(JSON.stringify(operatorDefaults, null, 2));
    const agentsMarkup = (base.task_agents || [])
      .map((agent) => escapeHtml(`${agent.id} → ${agent.objective_file || agent.objective}`))
      .join("<br>");
    container.innerHTML +=
      `<details class="artifact-parameters"><summary>通用算子与编排参数</summary>` +
      `<p>留空继承；填写 JSON 仅覆盖指定字段。群体人数须与任务方向文件数量一致。</p>` +
      `<label>编排参数<textarea id="artifactFlowConfig" rows="5" spellcheck="false" ` +
      `placeholder="${flowPlaceholder}"></textarea></label>` +
      `<label>各阶段算子参数<textarea id="artifactOperatorConfig" rows="10" spellcheck="false" ` +
      `placeholder="${operatorPlaceholder}"></textarea></label>` +
      `<p>${agentsMarkup}</p>` +
      `</details>`;
  }
  const editableSelects = container.querySelectorAll("select:not([disabled])");
  if (editable) {
    $("resetOperators").addEventListener("click", () => {
      editableSelects.forEach((select) => {
        select.value = "";
        select.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });
  }
  editableSelects.forEach((select) => {
    const selected = overrides[select.dataset.stage];
    if (selected && Array.from(select.options).some((option) => option.value === selected)) select.value = selected;
    const dot = select.closest(".operator-row").querySelector(".dot");
    const sync = () => dot.classList.toggle("set", Boolean(select.value));
    select.addEventListener("change", sync);
    sync();
  });
}

export function defaultExperimentName() {
  if ($("expName").value.trim()) {
    return;
  }
  const now = new Date();
  const stamp = `${now.getFullYear()}${pad2(now.getMonth() + 1)}${pad2(now.getDate())}`;
  const clock = `${pad2(now.getHours())}${pad2(now.getMinutes())}`;
  $("expName").value = `rsi-lab-${stamp}-${clock}`;
}

export function collectForm() {
  if (!$("baseSelect").value) {
    throw new Error("请选择任务模板");
  }
  if (!state.catalog?.scale_defaults) {
    throw new Error("请重新启动 Lab 服务以加载新版接口，再使用新的运行规模。");
  }
  const base = currentBase();
  const operators = { ...assistantSource()?.operators };
  document.querySelectorAll("#operatorFields select").forEach((select) => {
    if (!select.disabled && select.value) {
      operators[select.dataset.stage] = select.value;
    }
  });
  const counts = {};
  const raw = $("counts").disabled ? "" : $("counts").value.trim();
  const full = supportsFullPool(currentBase()) && (!raw || raw.toLowerCase() === "all" || raw === "全量");
  if (raw && !full) {
    const parts = raw
      .split(/[/,\s]+/)
      .filter(Boolean)
      .map(Number);
    const minimum = currentBase()?.dataset_source === "local" ? 0 : 1;
    if (parts.length !== 3 || parts.some((value) => !Number.isSafeInteger(value) || value < minimum) || parts[2] < 1) {
      throw new Error("Train/Validation/Test 需要三个数字，例如 8/4/4");
    }
    counts.train = parts[0];
    counts.val = parts[1];
    counts.test = parts[2];
  }
  const name = $("expName").value.trim().toLowerCase();
  if (!name) {
    throw new Error("请填写实验名");
  }
  const payload = {
    root: state.root,
    base: $("baseSelect").value,
    harness_revision: state.harnesses?.revision,
    method: $("methodSelect").value,
    optimization_object: $("optimizationObject").value,
    name,
    operators,
    counts,
    counts_mode: full ? "full" : "sample",
    training_mode: "attempts",
    image: $("imageInput").value.trim(),
    agent_backend: $("agentBackend").value,
    agent_model: $("agentModel").value.trim(),
  };
  if (base?.execution_modes?.length > 1) payload.execution_mode = $("executionMode").value;
  if (base?.paper_template) {
    payload.paper_model = $("paperModel").value.trim();
    payload.paper_endpoint = $("paperEndpoint").value.trim();
  }
  if (base?.operator_configs && isFileRecipe(base)) {
    for (const [id, key] of [
      ["artifactFlowConfig", "orchestrator_config"],
      ["artifactOperatorConfig", "operator_configs"],
    ]) {
      const jsonText = $(id)?.value.trim();
      if (!jsonText) {
        continue;
      }
      let value;
      try {
        value = JSON.parse(jsonText);
      } catch {
        throw new Error("通用算子与编排参数必须是有效 JSON");
      }
      if (!value || Array.isArray(value) || typeof value !== "object") {
        throw new Error("参数必须为 JSON 对象");
      }
      payload[key] = value;
    }
  }
  if (base?.runner === "cannbench-product" && payload.method === "tree_exploration") {
    for (const [id, key] of [
      ["cannExplorationWorkers", "exploration_workers"],
      ["cannEvaluationWorkers", "evaluation_workers"],
    ]) {
      const count = Number($(id).value);
      if (!Number.isSafeInteger(count) || count < 1) {
        throw new Error("探索与测评并行数必须为正整数");
      }
      payload[key] = count;
    }
  }
  const maxAttempts = $("maxAttempts").value.trim();
  if (maxAttempts || !payload.method) {
    payload.max_attempts = maxAttempts ? Number(maxAttempts) : defaultAttempts();
    if (!Number.isSafeInteger(payload.max_attempts) || payload.max_attempts < (payload.method ? 1 : 0)) {
      throw new Error("请填写有效的最大尝试次数");
    }
  }
  const epochs = assistantEpochs();
  if (epochs) payload.num_epochs = epochs;
  const tokenLimit = $("tokenLimit").value.trim();
  payload.token_limit = tokenLimit ? Number(tokenLimit) : null;
  if (state.catalog.scope_control && payload.optimization_object === "harness") {
    const scope = state.scopeSelection;
    if (scope?.identity !== scopeIdentity()) {
      throw new Error("请等待当前编辑范围加载完成");
    }
    if (!scope.available) {
      throw new Error(scope.reason);
    }
    if (scope.kind === "files") {
      const selected = selectedScope();
      if (!selected.length) {
        throw new Error("请至少选择一个可编辑文件");
      }
      payload.editable_paths = selected.map((item) => item.value);
    }
  }
  for (const [input, key] of [
    ["maxOperatorCalls", "max_operator_calls"],
    ["maxActiveWorkers", "max_active_workers"],
  ]) {
    const text = $(input).value.trim();
    if (!text) {
      continue;
    }
    const value = Number(text);
    if (!Number.isSafeInteger(value) || value < 1) {
      throw new Error(`${key} 必须是正整数`);
    }
    payload[key] = value;
  }

  const artifactFiles = currentBase()?.editable_files;
  if (usesPresetDefaults(base) && !payload.method) {
    const sameCounts = full
      ? ["train", "val", "test"].every((split) => base.counts?.[split] === "all")
      : ["train", "val", "test"].every((split) => counts[split] === base.counts?.[split]);
    if (sameCounts) {
      delete payload.counts;
      delete payload.counts_mode;
    }
    if (payload.max_attempts === base.max_attempts) {
      delete payload.max_attempts;
      delete payload.training_mode;
    }
    if (payload.token_limit === base.token_limit) {
      delete payload.token_limit;
    }
  }
  if (payload.optimization_object === "artifact" && artifactFiles?.length) {
    const selected = selectedScope();
    if (!selected.length) {
      throw new Error("请至少选择一个可编辑文件");
    }
    if (selected.length !== artifactFiles.length) {
      payload.editable_paths = selected.map((item) => item.value);
    }
  }
  return payload;
}

export function yamlTemplateSelection() {
  return JSON.stringify([
    $("optimizationObject").value,
    $("baseSelect").value,
    $("executionMode")?.value,
    $("methodSelect").value,
    selectedScope().map((input) => input.value),
  ]);
}

export function applyAssistantPlan({ form, summary, preview }) {
  const base = state.catalog?.experiments?.find((row) => row.path === form.base && templateAvailable(row));
  if (!base || !preview) throw new Error("模板不可用，请刷新并检查 Harness 接入状态。");
  if (
    (form.connection_revision || "") !== (state.modelConfig?.revision || "") ||
    (form.harness_revision || "") !== (state.harnesses?.revision || "")
  ) {
    throw new Error("模型或 Harness 配置已变化，请刷新并重新生成。");
  }
  state.yamlSource = null;
  state.gallery = null;
  $("confirmRun").checked = false;
  $("commandPreview").hidden = true;
  $("optimizationObject").value = form.optimization_object;
  $("benchmarkSelect").value = base.benchmark;
  renderBaseOptions(form.base);
  if (currentBase()?.path !== form.base) throw new Error("模板无法加载，请重新选择。");
  if (form.execution_mode && base.execution_modes?.length > 1) {
    $("executionMode").value = form.execution_mode;
    $("executionMode").onchange();
  }
  $("expName").value = form.name;
  if (form.method) {
    $("methodSelect").value = form.method;
    applyMethod();
  }
  $("maxAttempts").value = String(form.max_attempts);
  $("tokenLimit").value = String(summary.token_limit ?? "");
  applyTemplateImage(summary.image || null);
  if (!isFileRecipe(base)) {
    const counts = summary.counts || {};
    const splits = [counts.train, counts.val, counts.test];
    $("counts").value = splits.every(Number.isInteger) ? splits.join("/") : "";
    state.yamlSource = {
      root: state.root,
      template: yamlTemplateSelection(),
      content: preview,
      assistant: true,
      numEpochs: summary.num_epochs,
      operators: { ...form.operators },
      scopeIdentity: scopeIdentity(),
      editablePaths: form.editable_paths,
    };
  } else if (form.editable_paths) {
    for (const input of $("scopePaths").querySelectorAll("input"))
      input.checked = form.editable_paths.includes(input.value);
  }
  renderOperatorFields();
  hooks.markGalleryDraft(true);
  hooks.renderGalleryMode();
  updateYamlStatus();
}

export function activeYaml() {
  const source = state.yamlSource;
  return source?.content && source.root === state.root && source.template === yamlTemplateSelection() ? source : null;
}

function assistantSource() {
  const source = state.yamlSource;
  return source?.assistant && source.scopeIdentity === scopeIdentity() ? source : null;
}

function assistantEpochs() {
  const epochs = assistantSource()?.numEpochs;
  return epochs && String($("maxAttempts").value).trim() !== "0" ? epochs : null;
}

export function updateYamlStatus() {
  const source = activeYaml();
  const status = $("yamlActive");
  const epochs = assistantEpochs();
  status.hidden = !source && !epochs;
  if (epochs) {
    status.textContent = `已应用助手方案 · 训练 ${epochs} 个周期，${source ? "使用已确认的 YAML" : "按当前表单生成配置"}。`;
    return;
  }
  if (source) {
    const editable = source.surface?.editable;
    status.textContent = Array.isArray(editable)
      ? `已应用高级 YAML · 实际可编辑：${editable.join("、") || "无"}`
      : "已应用高级 YAML，生成和运行将使用编辑后的配置。";
  }
}

export async function openYamlEditor() {
  const dialog = $("yamlDialog");
  const button = $("yamlOpen");
  button.disabled = true;
  try {
    if (!state.catalog?.yaml_editor) {
      throw new Error("请重新启动 Lab 服务，以加载 YAML 编辑服务。");
    }
    const root = state.root;
    const template = yamlTemplateSelection();
    const source = activeYaml();
    const draft = source || (await hooks.post("/api/experiment", { ...collectForm(), action: "preview-yaml" }));
    if (state.page !== "new" || state.root !== root || yamlTemplateSelection() !== template) {
      return;
    }
    if (!source && !draft.preview) {
      throw new Error("当前服务未加载 YAML 草稿功能");
    }
    const artifact = isFileRecipe(currentBase());
    $("yamlText").value = draft.content;
    $("yamlText").readOnly = Boolean(artifact);
    $("yamlHeading").textContent = artifact ? "预览产物 Recipe" : "编辑实验 YAML";
    $("yamlStatus").textContent = "";
    $("yamlValidate").hidden = Boolean(artifact);
    $("yamlApply").hidden = Boolean(artifact);
    $("yamlRestore").hidden = !source || artifact;
    dialog.showModal();
    $("yamlText").focus();
  } catch (error) {
    hooks.toast(error.message, "bad");
  } finally {
    button.disabled = !currentBase();
  }
}

export function yamlPayload(action, content) {
  const name = $("expName").value.trim().toLowerCase();
  if (!name) {
    throw new Error("请填写实验名");
  }
  return withRoot({ action, content, name, image: $("imageInput").value.trim() });
}

export async function validateEditedYaml(apply) {
  const dialog = $("yamlDialog");
  const status = $("yamlStatus");
  const editor = $("yamlText");
  const content = editor.value;
  const root = state.root;
  const template = yamlTemplateSelection();
  const request = Symbol();
  state.yamlRequest = request;
  const controls = [$("yamlValidate"), $("yamlApply"), $("yamlRestore")];
  controls.forEach((button) => {
    button.disabled = true;
  });
  status.textContent = "正在校验…";
  status.dataset.invalid = "false";
  try {
    const result = await hooks.post("/api/experiment", yamlPayload("validate-yaml", content));
    if (!dialog.open || state.yamlRequest !== request || state.root !== root || yamlTemplateSelection() !== template) {
      return;
    }
    if (!result.validated) {
      throw new Error("当前服务未加载 YAML 校验功能");
    }
    if (editor.value !== content) {
      status.textContent = "内容已修改，请重新校验。";
      return;
    }
    status.textContent = "校验通过";
    if (apply) {
      state.yamlSource = { root, template, content, surface: result.surface };
      hooks.markGalleryDraft(true);
      updateYamlStatus();
      dialog.close();
    }
  } catch (error) {
    if (state.yamlRequest === request && dialog.open) {
      status.textContent = error.message;
      status.dataset.invalid = "true";
    }
  } finally {
    if (state.yamlRequest === request) {
      controls.forEach((button) => {
        button.disabled = false;
      });
    }
  }
}

export function experimentPayload() {
  const source = activeYaml();
  return source ? yamlPayload("save-yaml", source.content) : collectForm();
}

export async function createOnly() {
  if (state.galleryBlocked || state.galleryStarting) {
    return;
  }
  try {
    const payload = experimentPayload();
    const result = await hooks.post("/api/experiment", payload);
    hooks.toast(`已生成 ${result.path}（展开链 ${result.chain.length} 层）`, "ok");
    labStorage.setItem("rsiLabLastExperiment", result.path);
  } catch (error) {
    hooks.toast(error.message, "bad");
  }
}

export function renderDatasetJob(job) {
  const steps = {
    copy: "准备独立工作区",
    agent: "Agent 正在适配",
    "prepare-data": "下载并准备数据",
    validate: "验证数据集与 Experiment",
    validated: "验证通过，待启用",
    done: "已启用",
    cancelling: "正在取消",
    cancelled: "已取消",
  };
  $("datasetStatus").textContent = job.error || [steps[job.step], job.validation].filter(Boolean).join(" · ");
  $("datasetStart").disabled = job.status === "running";
  $("datasetCancel").hidden = job.status !== "running";
  $("datasetCancel").disabled = job.step === "cancelling";
  $("datasetApply").hidden = job.status !== "review";
  $("datasetFiles").hidden = !(job.files || []).length;
  $("datasetFiles").textContent = [(job.files || []).join("\n"), job.diff].filter(Boolean).join("\n\n");
  $("datasetStatus").title = job.log_dir || "";
  const native = job.native || {};
  const session = $("datasetNative");
  session.hidden = !native.session_id;
  session.textContent = native.session_id
    ? [
        `Agent 代码任务 ${native.title}`,
        job.step === "agent" ? native.progress : "",
        native.tool_calls ? `${native.tool_calls} 次工具调用` : "",
      ]
        .filter(Boolean)
        .join(" · ")
    : "";
  session.title = native.session_id || "";
}

export async function refreshDatasetJob() {
  const id = labStorage.getItem(`rsiDatasetJob:${state.root}`);
  if (!id || state.datasetLoading) {
    return;
  }
  state.datasetLoading = true;
  try {
    const job = await hooks.api(
      `/api/dataset-import?root=${encodeURIComponent(state.root)}&id=${encodeURIComponent(id)}`,
    );
    state.datasetJob = job;
    renderDatasetJob(job);
  } catch (error) {
    $("datasetStatus").textContent = error.message;
    $("datasetStart").disabled = false;
  } finally {
    state.datasetLoading = false;
  }
}

export async function inspectDatasetSource() {
  const preview = $("datasetPreview");
  preview.hidden = false;
  try {
    const result = await hooks.post(
      "/api/dataset-import",
      withRoot({ action: "inspect", source: $("datasetSource").value }),
    );
    const fields = Object.entries(result.fields || {}).map(([field, type]) => `${field} (${type})`);
    preview.textContent = [result.summary, ...fields].join(" · ");
  } catch (error) {
    preview.textContent = error.message;
  }
}

export async function cancelDatasetJob() {
  if (!state.datasetJob) {
    return;
  }
  $("datasetCancel").disabled = true;
  try {
    const job = await hooks.post("/api/dataset-import", withRoot({ action: "cancel", id: state.datasetJob.id }));
    state.datasetJob = job;
    renderDatasetJob(job);
  } catch (error) {
    $("datasetStatus").textContent = error.message;
    $("datasetCancel").disabled = false;
  }
}

export async function startDatasetJob() {
  if (window.rsiLabHost?.capabilities?.dataset_agent === false) {
    $("datasetStatus").textContent =
      "生成数据集适配代码需要启用助手并配置 Codex CLI。使用现有模板进行规划不需要 Codex。";
    return;
  }
  $("datasetStart").disabled = true;
  $("datasetApply").hidden = true;
  $("datasetFiles").hidden = true;
  try {
    const job = await hooks.post(
      "/api/dataset-import",
      withRoot({
        slug: $("datasetSlug").value,
        source: $("datasetSource").value,
        notes: $("datasetNotes").value,
      }),
    );
    labStorage.setItem(`rsiDatasetJob:${state.root}`, job.id);
    state.datasetJob = job;
    renderDatasetJob(job);
  } catch (error) {
    $("datasetStatus").textContent = error.message;
    $("datasetStart").disabled = false;
  }
}

export async function applyDatasetJob() {
  if (!state.datasetJob) {
    return;
  }
  $("datasetApply").disabled = true;
  try {
    const job = await hooks.post("/api/dataset-import", withRoot({ action: "apply", id: state.datasetJob.id }));
    const payload = await hooks.api(`/api/bootstrap?root=${encodeURIComponent(state.root)}&refresh=1`);
    state.catalog = payload;
    hooks.renderExperimentSelectors();
    $("benchmarkSelect").value = job.slug;
    renderBaseOptions(job.experiment);
    renderDatasetJob(job);
    location.hash = "#/new";
  } catch (error) {
    $("datasetStatus").textContent = error.message;
  } finally {
    $("datasetApply").disabled = false;
  }
}

export async function createAndRun() {
  const gallery = state.gallery;
  if (hooks.galleryRunBlocked()) {
    return;
  }
  const root = state.root;
  const route = location.hash;
  const cancelled = () =>
    state.root !== root ||
    location.hash !== route ||
    (gallery && (state.gallery !== gallery || !$("confirmRun").checked));
  if (gallery) {
    state.galleryStarting = true;
    $("configFields").inert = true;
    hooks.updateGalleryRunButton();
  }
  try {
    const payload = experimentPayload();
    const connection_revision = state.modelConfig?.revision || "";
    const base = currentBase();
    const check = base?.mode_preflight?.[payload.execution_mode] || base?.preflight;
    if (!activeYaml() && check) {
      const blockers = [...(check.issues || [])];
      if (check.missing_images?.length) {
        blockers.push(`缺少镜像：${check.missing_images.join("、")}`);
      }
      if (check.missing_environment?.length) {
        blockers.push(`缺少环境变量：${check.missing_environment.join("、")}`);
      }
      if (blockers.length) {
        throw new Error(blockers.join("、"));
      }
    }
    const runPreset =
      !payload.execution_mode &&
      !connection_revision &&
      usesPresetDefaults(base) &&
      !activeYaml() &&
      !payload.method &&
      !payload.counts_mode &&
      payload.max_attempts === undefined &&
      payload.num_epochs === undefined &&
      payload.token_limit === undefined &&
      payload.max_operator_calls === undefined &&
      payload.max_active_workers === undefined &&
      !Object.keys(payload.operators).length &&
      (base.operators?.optimize !== "agentic_mutator" || !["codex", "workswarm"].includes(payload.agent_backend));
    const experiment = runPreset ? { path: payload.base } : await hooks.post("/api/experiment", payload);
    if (cancelled()) {
      return;
    }
    labStorage.setItem("rsiLabLastExperiment", experiment.path);
    const started = await hooks.post(
      "/api/start",
      withRoot({
        run_name: payload.name,
        experiment: experiment.path,
        image: payload.image,
        connection_revision,
        harness_revision: state.harnesses?.revision,
        dry_run: true,
        steps: ["prepare", "init", "run"],
      }),
    );
    if (cancelled()) {
      return;
    }
    const preview = $("commandPreview");
    preview.hidden = false;
    preview.textContent = (started.commands || [])
      .map((command) => `# ${command.step}\n${command.display}`)
      .join("\n\n");
    if (started.ready === false) {
      const retry = gallery && isFileRecipe(currentBase()) ? "。配置已生成，补齐依赖后请更换实验名再试" : "";
      hooks.toast(`缺少运行依赖：${started.missing.join("、")}${retry}`, "bad");
      return;
    }
    if (!$("confirmRun").checked) {
      hooks.toast("已展示 dry-run 命令。勾选「确认调用真实模型」后再点一次即可启动", "ok");
      return;
    }
    const launched = await hooks.post(
      "/api/start",
      withRoot({
        run_name: payload.name,
        experiment: experiment.path,
        image: payload.image,
        connection_revision,
        harness_revision: state.harnesses?.revision,
        dry_run: false,
        confirm: true,
        steps: ["prepare", "init", "run"],
      }),
    );
    if (gallery && state.gallery === gallery) {
      state.galleryDirty = false;
      $("confirmRun").checked = false;
      state.gallery = null;
    }
    hooks.toast(`已启动 ${launched.job.run_name}`, "ok");
    if (location.hash !== route || state.root !== root) {
      return;
    }
    location.hash = hooks.runRoute(launched.job.run_name);
  } catch (error) {
    hooks.toast(error.message, "bad");
  } finally {
    if (gallery) {
      state.galleryStarting = false;
      $("configFields").inert = false;
      hooks.updateGalleryRunButton();
    }
  }
}

export async function saveApiSettings() {
  try {
    const body = withRoot({
      image: ($("imageInput").value === state.templateImage?.recommended
        ? state.templateImage.previous
        : $("imageInput").value
      ).trim(),
      agent_backend: $("agentBackend").value,
      agent_model: $("agentModel").value.trim(),
    });
    const result = await hooks.post("/api/settings", body);
    state.settings = result.settings;
    renderModelEnv(result.model_env);
    state.catalog.model_env = result.model_env;
    refreshImageHealth();
    hooks.toast("已保存镜像与算子偏好", "ok");
  } catch (error) {
    hooks.toast(error.message, "bad");
  }
}

export function renderImagePicker(images) {
  const picker = $("imageList");
  const input = $("imageInput");
  const selected = input.value.trim();
  const names = new Set(images.map((item) => item.name));
  const coRsi = images.filter((item) => /^corsi/i.test(item.name));
  const others = images.filter((item) => !/^corsi/i.test(item.name));
  const group = (label, entries) =>
    entries.length
      ? `<optgroup label="${label}">${entries
          .map((item) => `<option value="${escapeHtml(item.name)}">${escapeHtml(item.name)}</option>`)
          .join("")}</optgroup>`
      : "";
  picker.innerHTML =
    '<option value="">默认（无镜像时使用宿主机）</option>' +
    group("CO-RSI", coRsi) +
    group("其他本地镜像", others) +
    '<option value="__custom__">手动输入镜像</option>';
  picker.value = !selected || names.has(selected) ? selected : "__custom__";
  input.hidden = picker.value !== "__custom__";
}

export async function loadImages(force = false) {
  try {
    const refresh = force ? "&force=1" : "";
    const payload = await hooks.api(`/api/images?root=${encodeURIComponent(state.root)}${refresh}`);
    renderImagePicker(payload.images || []);
    if (state.gallery) {
      hooks.updateGalleryDependencies();
    }
  } catch (error) {
    if (force) {
      hooks.toast(error.message, "bad");
    }
    if ($("imageList").value === "__custom__") {
      $("imageInput").hidden = false;
    }
  }
}

registerHooks({
  renderHealth,
  refreshImageHealth,
  harnessReady,
  templateAvailable,
  renderAgentBackends,
  updateAgentHint,
  syncSettingsToForm,
  renderModelEnv,
  refreshTemplateHistory,
  isBundledTemplate,
  isFileRecipe,
  renderExperimentSelectors,
  renderBaseOptions,
  importTemplate,
  currentBase,
  defaultAttempts,
  supportsFullPool,
  usesPresetDefaults,
  applyBaseDefaults,
  applyTemplateImage,
  availableMethods,
  currentMethod,
  renderMethodOptions,
  applyMethod,
  scopeIdentity,
  displayScope,
  renderEditableScope,
  selectedScope,
  renderOperatorFields,
  defaultExperimentName,
  collectForm,
  yamlTemplateSelection,
  activeYaml,
  updateYamlStatus,
  openYamlEditor,
  yamlPayload,
  validateEditedYaml,
  experimentPayload,
  createOnly,
  renderDatasetJob,
  refreshDatasetJob,
  inspectDatasetSource,
  cancelDatasetJob,
  startDatasetJob,
  applyDatasetJob,
  createAndRun,
  saveApiSettings,
  renderImagePicker,
  loadImages,
});
