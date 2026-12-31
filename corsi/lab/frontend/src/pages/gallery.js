// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Gallery preset catalog, dependency warnings, quick/advanced mode, and route application.

import { hooks, registerHooks } from "../hooks.js";
import { state } from "../state/store.js";
import { $ } from "../ui/dom.js";

// Accept only public IDs here. The running workspace supplies the actual
// templates, editable scope and recipe defaults, never a path from the URL.
export const SEARCHQA_BASE = "examples/searchqa/recipe.yaml";

export const GALLERY_PRESETS = [
  {
    caseId: "searchqa-harness",
    variant: "baseline",
    benchmark: "searchqa",
    path: SEARCHQA_BASE,
    title: "SearchQA",
    label: "评测基线",
    attempts: 0,
    goal: "先测初始版本的答题表现。完成后，用相同题量试一次演进。",
  },
  {
    caseId: "searchqa-harness",
    variant: "once",
    benchmark: "searchqa",
    path: SEARCHQA_BASE,
    title: "SearchQA",
    label: "一次演进",
    attempts: 1,
    goal: "让 Harness 尝试改进一次。运行结束后，在「实验记录」里勾选它和基线，比较测试集得分。",
  },
  ...["ahe", "ace"].map((variant) => ({
    caseId: "searchqa-harness",
    variant,
    benchmark: "searchqa",
    path: `examples/searchqa/variants/liteagent-searchqa-${variant}.yaml`,
    title: "SearchQA",
    label: `${variant.toUpperCase()} 抽样研究`,
    goal: "沿用研究配方的算子、尝试次数和预算。比较结果前，请核对两组的评测条件。",
  })),
  {
    caseId: "paper-refinement",
    variant: "paired",
    benchmark: "paper_refinement",
    path: "artifact:paper_refinement",
    title: "论文精修",
    label: "LaTeX 修订",
    attempts: 1,
    image: "corsi-artifact-runtime:local",
    goal: "尝试修订一次论文，在实验详情对照修改前后的原文和编译结果。",
  },
  {
    caseId: "tank-arena",
    variant: "group",
    benchmark: "tank_arena",
    path: "artifact:tank_arena",
    title: "坦克对战",
    label: "策略演进",
    attempts: 1,
    goal: "尝试改进一次策略，查看四个角色的得分和修改是否被采用。",
  },
  {
    caseId: "cannbench-operator",
    variant: "src",
    benchmark: "cannbench",
    path: "artifact:cannbench",
    title: "CANNBench",
    label: "算子优化",
    attempts: 1,
    image: "corsi-cannbench-runtime:local",
    goal: "尝试优化算子实现。先检查正确性，再看耗时和加速比。",
  },
];

export function galleryPreset(gallery) {
  return GALLERY_PRESETS.find((item) => item.caseId === gallery.caseId && item.variant === gallery.variant);
}

export function galleryTemplate(preset) {
  const base = state.catalog?.experiments?.find((item) => item.path === preset.path);
  if (!base || base.error || base.benchmark !== preset.benchmark) {
    return null;
  }
  if (preset.benchmark !== "searchqa") {
    return base.optimization_objects?.includes("artifact") ? base : null;
  }
  if (base.backend !== "liteagent" || !(base.optimization_objects || ["harness"]).includes("harness")) {
    return null;
  }
  if (
    preset.path !== SEARCHQA_BASE &&
    (!hooks.usesPresetDefaults(base) ||
      base.method !== preset.variant ||
      [base.counts?.train, base.counts?.val, base.counts?.test].join("/") !== "32/16/32")
  ) {
    return null;
  }
  return base;
}

function galleryPreflightIssues(base) {
  const check = base?.preflight;
  if (!check) {
    return [];
  }
  const issues = [...(check.issues || [])];
  if (check.missing_images?.length) {
    issues.push(`缺少镜像：${check.missing_images.join("、")}`);
  }
  if (check.missing_environment?.length) {
    issues.push(`缺少环境变量：${check.missing_environment.join("、")}`);
  }
  return issues;
}

export function galleryRunBlocked() {
  const base = hooks.currentBase();
  return (
    state.galleryBlocked ||
    state.galleryStarting ||
    Boolean(state.gallery && (!$("confirmRun").checked || base?.missing?.length || galleryPreflightIssues(base).length))
  );
}

export function updateGalleryRunButton() {
  $("runBtn").disabled = Boolean(galleryRunBlocked() || !$("baseSelect").value);
}

export function showGalleryNotice(message, action = "manual") {
  state.galleryBlocked = true;
  $("experimentConfig").classList.add("gallery-blocked");
  $("galleryNotice").hidden = false;
  $("galleryGuide").hidden = true;
  $("galleryMessage").textContent = message;
  $("galleryReplace").hidden = action !== "replace";
  $("galleryRetry").hidden = action !== "retry";
  $("galleryManual").hidden = action === "retry" || action === "loading";
  $("galleryManual").textContent = action === "replace" ? "保留草稿，手动配置" : "手动配置";
  $("confirmRun").checked = false;
  hooks.updateGalleryRunButton();
}

export function updateGalleryDependencies() {
  const node = $("galleryDependencies");
  const base = state.gallery && hooks.currentBase();
  const warnings = [];
  if (base) {
    if (base.runner === "cannbench-product") {
      warnings.push("使用 CANNBench 独立模型配置，请检查 MODEL_CONFIG_DIR");
    }
    if (base.missing?.length) {
      warnings.push(`缺少依赖：${base.missing.join("、")}。补齐后请重新连接`);
    }
    const preflightIssues = galleryPreflightIssues(base);
    if (preflightIssues.length) {
      warnings.push(...preflightIssues);
    }
    for (const notice of base.preflight?.notices || []) {
      warnings.push(notice);
    }
    if (base.path === "artifact:paper_refinement") {
      warnings.push("编译论文还需 paper-tex:min");
    }
    if ($("imageList").value === "__custom__" && !base.missing?.length) {
      warnings.push(hooks.isFileRecipe(base) ? "本地列表未检出指定镜像，请检查 Docker" : "请核对本地镜像名称与版本");
    }
    if (state.catalog.scope_control && !hooks.isFileRecipe(base)) {
      if (!state.scopeSelection) {
        warnings.push("正在读取编辑范围…");
      } else if (!state.scopeSelection.available) {
        warnings.push(state.scopeSelection.reason || "编辑范围不可用");
      }
    }
  }
  node.hidden = !warnings.length;
  node.textContent = warnings.join(" · ");
}

export function renderGalleryMode() {
  const preset = state.gallery;
  const quick = preset && !state.galleryAdvanced;
  const base = preset && hooks.currentBase();
  const fixedImage = Boolean(base && hooks.isFileRecipe(base));
  $("imageLabel").textContent = fixedImage ? "Docker 镜像 · 由模板指定" : "Docker 镜像";
  $("imageList").disabled = fixedImage;
  $("imageInput").readOnly = fixedImage;
  $("experimentConfig").classList.toggle("gallery-cann", base?.runner === "cannbench-product");
  $("experimentConfig").classList.remove("gallery-blocked");
  $("experimentConfig").classList.toggle("gallery-active", Boolean(preset));
  $("experimentConfig").classList.toggle("gallery-quick", Boolean(quick));
  state.galleryBlocked = false;
  $("galleryGuide").hidden = !preset;
  $("galleryNotice").hidden = true;
  $("galleryCost").hidden = !preset;
  $("gallerySummary").hidden = !quick;
  hooks.updateGalleryRunButton();
  hooks.updateGalleryDependencies();
  if (!preset) {
    return;
  }
  $("galleryTitle").textContent = state.galleryCustom ? "自定义实验" : `${preset.title} · ${preset.label}`;
  $("galleryMode").textContent = quick ? "快速体验" : "专业配置";
  $("galleryGoal").textContent = state.galleryCustom ? "已修改专业参数，运行时将采用当前配置。" : preset.goal;
  $("galleryAdvanced").textContent = quick ? "专业配置" : state.galleryCustom ? "恢复快速预设" : "快速体验";
  const variants = GALLERY_PRESETS.filter((item) => item.caseId === preset.caseId);
  $("galleryVariant").hidden = variants.length === 1 || state.galleryCustom;
  $("galleryVariant").replaceChildren(...variants.map((item) => new Option(item.label, item.variant)));
  $("galleryVariant").value = preset.variant;
  $("galleryAttempts").textContent = `${$("maxAttempts").value} 次`;
  const qa = preset.benchmark === "searchqa";
  $("galleryMetric").textContent = qa ? "训练 / 验证 / 测试" : "优化对象";
  $("galleryScale").textContent = qa
    ? $("counts").value.replaceAll("/", " / ")
    : hooks.currentBase().operator || "Artifact";
  $("galleryTemplate").textContent = preset.path;
}

export function applyGalleryRoute(gallery, force = false) {
  if (!gallery) {
    state.gallery = null;
    hooks.renderGalleryMode();
    return;
  }
  const preset = galleryPreset(gallery);
  if (!preset) {
    return showGalleryNotice("无法识别这个案例或试用方式。请从 Gallery 重新选择，或手动配置实验。");
  }
  const base = galleryTemplate(preset);
  if (!base) {
    return showGalleryNotice(
      `当前工作区没有匹配的「${preset.title} · ${preset.label}」模板，请检查 Lab 版本和项目目录。`,
    );
  }
  if (!force && state.gallery === preset) {
    $("confirmRun").checked = false;
    hooks.renderGalleryMode();
    return;
  }
  if (!force && (state.galleryDirty || hooks.activeYaml())) {
    return showGalleryNotice(
      `当前实验有未保存的修改。要用「${preset.title} · ${preset.label}」替换这份草稿吗？`,
      "replace",
    );
  }

  state.gallery = preset;
  state.galleryDirty = false;
  state.galleryAdvanced = false;
  state.galleryCustom = false;
  state.yamlSource = null;
  $("commandPreview").hidden = true;
  $("confirmRun").checked = false;
  $("optimizationObject").value = preset.benchmark === "searchqa" ? "harness" : "artifact";
  $("benchmarkSelect").value = preset.benchmark;
  hooks.renderBaseOptions(base.path);
  if ($("baseSelect").value !== base.path) {
    return showGalleryNotice("无法载入指定模板，请检查项目目录。");
  }
  hooks.applyTemplateImage(base.runtime_image || preset.image || "");
  if (preset.path === SEARCHQA_BASE) {
    $("counts").value = "32/16/32";
  }
  if (preset.attempts !== undefined) {
    $("maxAttempts").value = preset.attempts;
  }
  const suffix = preset.variant === "once" ? "evolution" : preset.variant;
  $("expName").value = `${preset.benchmark}-${suffix}-${Date.now()}`;
  const env = state.catalog.model_env;
  $("apiBox").open = base.runner !== "cannbench-product" && !env?.has_key;
  hooks.renderGalleryMode();
}

registerHooks({
  galleryPreset,
  galleryTemplate,
  galleryRunBlocked,
  updateGalleryRunButton,
  showGalleryNotice,
  updateGalleryDependencies,
  renderGalleryMode,
  applyGalleryRoute,
});
