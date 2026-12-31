// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Delete confirmation modal, checkpoint branching dialog, recovery guide, resume and stop actions.

import { withRoot } from "../api/client.js";
import { hooks, registerHooks } from "../hooks.js";
import { state } from "../state/store.js";
import { $ } from "../ui/dom.js";

export function deleteLines(plan) {
  const lines = [];
  if (plan.container) {
    lines.push(`容器 ${plan.container}`);
  }
  if (plan.volume) {
    lines.push(`docker 卷 ${plan.volume}`);
  }
  if (plan.volume_kept) {
    lines.push(`docker 卷 ${plan.volume_kept}（保留）`);
  }
  if (plan.mirror) {
    lines.push(`镜像副本 ${plan.mirror}`);
  }
  if (plan.host) {
    lines.push(`本地记录 ${plan.host}`);
  }
  if (plan.job) {
    lines.push("实验室作业记录");
  }
  return lines;
}

export async function openDeleteModal() {
  const name = state.selected;
  if (!name) {
    return;
  }
  try {
    const payload = await hooks.post("/api/delete", withRoot({ name, dry_run: 1 }));
    const plan = payload.plan || {};
    const lines = deleteLines(plan);
    state.deleteTarget = name;
    state.deletePlan = plan;
    $("confirmText").textContent = `将永久删除 ${name}：${lines.join("、") || "（没有可删除内容）"}。此操作不可撤销。`;
    const volumeBox = $("confirmVolume");
    volumeBox.checked = Boolean(plan.volume);
    volumeBox.disabled = !plan.volume;
    $("confirmModal").hidden = false;
  } catch (error) {
    hooks.toast(error.message, "bad");
  }
}

export function closeDeleteModal() {
  $("confirmModal").hidden = true;
  state.deleteTarget = null;
}

export async function confirmDelete() {
  const name = state.deleteTarget;
  if (!name) {
    return closeDeleteModal();
  }
  const volume = $("confirmVolume").checked ? 1 : 0;
  $("confirmModal").hidden = true;
  try {
    const payload = await hooks.post("/api/delete", withRoot({ name, confirm: 1, volume }));
    const removed = (payload.removed || []).join("、") || "无";
    const warnings = payload.warnings || [];
    const suffix = warnings.length ? `；${warnings.join("；")}` : "";
    hooks.toast(`已删除 ${name}：${removed}${suffix}`, warnings.length ? "warn" : "ok");
    state.deleteTarget = null;
    if (state.selected === name) {
      location.hash = "#/runs";
    }
  } catch (error) {
    hooks.toast(error.message, "bad");
  }
}

let checkpointSource = null;
let checkpointPlan = null;
let checkpointGeneration = 0;

export function getCheckpointSource() {
  return checkpointSource;
}

export function setCheckpointSource(value) {
  checkpointSource = value;
}

export function getCheckpointPlan() {
  return checkpointPlan;
}

export function setCheckpointPlan(value) {
  checkpointPlan = value;
}

export function clearCheckpointSource() {
  checkpointSource = null;
}

export function resetCheckpointPreview() {
  checkpointGeneration += 1;
  checkpointPlan = null;
  $("checkpointPlan").disabled = Boolean($("checkpointPoint").disabled);
  $("checkpointPreview").textContent = "";
  $("checkpointCreate").disabled = true;
}

export function renderCheckpointPoints(points, history) {
  points.replaceChildren();
  const groups = new Map();
  function add(round, label, selection, available = true) {
    if (!groups.has(round)) {
      const group = document.createElement("optgroup");
      group.label = round === null ? "其他历史点" : round === 0 ? "初始版本" : `第 ${round} 轮`;
      groups.set(round, group);
    }
    const point = new Option(label, JSON.stringify(selection));
    point.disabled = !available;
    groups.get(round).appendChild(point);
  }
  for (const row of history.candidates) {
    const scores = Object.entries(row.scores || {})
      .flatMap(([split, metrics]) => Object.entries(metrics).map(([name, score]) => `${split} ${name}=${score}`))
      .join(" · ");
    const title =
      row.node_id === "root"
        ? "根候选"
        : row.slot === null || row.slot === undefined
          ? row.node_id
          : `候选 ${row.slot + 1}`;
    add(
      row.node_id === "root" ? 0 : row.round,
      [title, row.status, scores, "从首轮演进"].filter(Boolean).join(" · "),
      {
        source_run_id: row.source_run_id,
        node_id: row.node_id,
        snapshot_id: row.snapshot_id,
      },
      Boolean(row.snapshot_id),
    );
  }
  for (const row of history.checkpoints) {
    add(row.completed_round, "轮末 · 从下一轮继续", {
      source_run_id: row.source_run_id,
      checkpoint_id: row.checkpoint_id,
    });
  }
  const ordered = [...groups.keys()].sort((a, b) => (a ?? Infinity) - (b ?? Infinity));
  for (const round of ordered) {
    points.appendChild(groups.get(round));
  }
}

export async function openCheckpointDialog(source, listed) {
  const name = typeof source === "string" ? source : state.selected;
  const root = state.root;
  const route = location.hash;
  const current = { name, root, route };
  checkpointSource = current;
  try {
    const points = $("checkpointPoint");
    points.replaceChildren();
    $("checkpointName").value = "";
    $("checkpointOverrides").value = "";
    resetCheckpointPreview();
    $("checkpointPlan").disabled = true;
    points.disabled = true;
    $("checkpointPreview").textContent = "正在读取历史候选和轮末检查点…";
    const dialog = $("checkpointDialog");
    dialog.showModal();
    const history = listed || (await hooks.post("/api/checkpoints", withRoot({ name, action: "list" })));
    if (checkpointSource !== current || state.root !== root || location.hash !== route || !dialog.open) {
      return;
    }
    renderCheckpointPoints(points, history);
    const available = history.checkpoints.length || history.candidates.some((row) => row.snapshot_id);
    $("checkpointPlan").disabled = !available;
    points.disabled = !available;
    $("checkpointPreview").textContent = available
      ? "选择历史点后点击「预览」，检查可继承的结果。"
      : "暂无可用的历史点。";
  } catch (error) {
    if (checkpointSource === current && state.root === root && location.hash === route) {
      $("checkpointPreview").textContent = error.message;
    }
  }
}

export async function previewCheckpoint() {
  resetCheckpointPreview();
  const source = checkpointSource;
  if (!source || source.root !== state.root || source.route !== location.hash) {
    return;
  }
  const branchName = $("checkpointName").value.trim();
  const generation = checkpointGeneration;
  $("checkpointPlan").disabled = true;
  $("checkpointPreview").textContent = "正在核对快照、配置和历史评估，可能需要几十秒…";
  try {
    const request = {
      root: source.root,
      name: source.name,
      branch_name: branchName.toLowerCase(),
      selection: JSON.parse($("checkpointPoint").value),
      overrides: JSON.parse($("checkpointOverrides").value || "{}"),
    };
    const preview = await hooks.post("/api/checkpoints", { ...request, action: "preview" });
    if (generation !== checkpointGeneration || source.root !== state.root || source.route !== location.hash) {
      return;
    }
    $("checkpointPreview").textContent = JSON.stringify(
      {
        起始轮次: preview.start_round,
        覆盖配置: preview.overrides,
        继承: preview.inherit,
        重建: preview.rebuild,
        补评: preview.reevaluate,
        预估复制字节: preview.estimated_copy_bytes,
      },
      null,
      2,
    );
    checkpointPlan = request;
    $("checkpointCreate").disabled = !branchName;
  } catch (error) {
    if (generation === checkpointGeneration) {
      $("checkpointPreview").textContent = error.message;
    }
  } finally {
    if (generation === checkpointGeneration) {
      $("checkpointPlan").disabled = false;
    }
  }
}

export async function createCheckpointBranch() {
  const request = checkpointPlan;
  if (!request || request.root !== state.root || checkpointSource?.route !== location.hash) {
    resetCheckpointPreview();
    return;
  }
  $("checkpointCreate").disabled = true;
  try {
    await hooks.post("/api/checkpoints", { ...request, action: "create" });
    if (checkpointPlan !== request || request.root !== state.root || checkpointSource?.route !== location.hash) {
      return;
    }
    $("checkpointDialog").close();
    hooks.toast(`已创建分支 ${request.branch_name}`, "ok");
    await hooks.loadRuns();
    location.hash = hooks.runRoute(request.branch_name);
  } catch (error) {
    $("checkpointPreview").textContent = error.message;
    $("checkpointCreate").disabled = false;
  }
}

export function needsRecoveryGuide(detail) {
  if (detail?.recovery) {
    return !detail.stop_requested && detail.status !== "running";
  }
  const pattern =
    /termination unconfirmed|Execution termination is not confirmed|Execution termination proof is incomplete/i;
  return (
    detail?.status === "failed" &&
    [detail.status_detail, detail.job?.error, detail.error].some((value) => pattern.test(value))
  );
}

let recovery = null;

function currentRecovery(item) {
  return recovery === item && item.root === state.root && item.route === location.hash && $("recoveryDialog").open;
}

export async function guideRecovery(name, detail) {
  const dialog = $("recoveryDialog");
  if (dialog.open) {
    return;
  }
  const item = { root: state.root, name, route: location.hash, base: detail.job?.experiment };
  recovery = item;
  const code = detail.recovery?.code || "uncertain";
  const check = ["archived_failure", "uncertain"].includes(code) && detail.checkpoint_available !== false;
  $("recoveryTitle").textContent = code === "unknown" ? "需要核对执行状态" : "无法直接恢复运行";
  $("recoveryReason").textContent = detail.recovery?.message || "上次执行未确认退出，请先确认原任务已停止。";
  const draft = $("recoveryDraft");
  const canCopy = ["archived_failure", "evaluation_incomplete", "identity", "limit", "prepare", "no_coverage"];
  draft.hidden = !item.base || !canCopy.includes(code);
  draft.disabled = false;
  const summary = $("recoverySummary");
  const create = $("recoveryCreate");
  create.hidden = !check;
  $("recoveryOther").hidden = !check;
  summary.hidden = !check;
  dialog.showModal();
  if (!check) {
    return;
  }
  create.disabled = true;
  create.textContent = "从检查点创建分支";
  $("recoveryOther").disabled = true;
  summary.textContent = "正在检查已提交的轮末记录…";
  try {
    const latest = detail.latest_checkpoint;
    const projected =
      latest?.source_run_id &&
      latest.source_run_id === detail.run_id &&
      latest.checkpoint_id &&
      Number.isInteger(latest.completed_round) &&
      latest.completed_round > 0;
    const history = projected
      ? { checkpoints: [latest] }
      : await hooks.post("/api/checkpoints", { root: item.root, name, action: "list" });
    if (!currentRecovery(item)) {
      return;
    }
    if (!projected) {
      item.history = history;
    }
    $("recoveryOther").disabled = !(history.candidates?.length || history.checkpoints?.length);
    const point = (history.checkpoints || [])
      .filter(
        (row) =>
          row.checkpoint_id && row.source_run_id && Number.isInteger(row.completed_round) && row.completed_round > 0,
      )
      .sort((a, b) => b.completed_round - a.completed_round)[0];
    if (!point) {
      summary.textContent = history.candidates?.length
        ? "没有可接续的轮末检查点。可选择历史候选从第 1 轮重新开始。"
        : "没有可用的检查点或历史候选。请用新名称从头运行实验。";
      return;
    }
    item.point = point;
    item.max = hooks.displayRoundLimit(detail.config, point.completed_round, null);
    summary.textContent = `第 ${point.completed_round} 轮已保存。预览后可确认接续轮次和需要补评的项目。`;
    create.textContent = `预览第 ${point.completed_round} 轮检查点`;
    create.disabled = false;
  } catch (error) {
    if (currentRecovery(item)) {
      summary.textContent = `无法读取检查点：${error.message}`;
    }
  }
}

export async function previewRecovery(item) {
  const { name, point, max } = item;
  const create = $("recoveryCreate");
  const summary = $("recoverySummary");
  create.disabled = true;
  summary.textContent = "正在核对快照、配置和历史评估，可能需要几十秒…";
  try {
    const selection = { source_run_id: point.source_run_id, checkpoint_id: point.checkpoint_id };
    const request = { root: item.root, name, selection, overrides: {} };
    const plan = await hooks.post("/api/checkpoints", { ...request, action: "preview" });
    if (!currentRecovery(item)) {
      return;
    }
    const start = plan.start_round;
    if (start !== point.completed_round + 1 || (Number.isInteger(max) && start > max)) {
      summary.textContent = "最近的检查点没有可继续的轮次，请选择其他历史点。";
      return;
    }
    const branch = `${name.slice(0, 36)}-r${point.completed_round}-${Date.now().toString(36)}`;
    const evaluations = plan.inherit?.evaluations;
    const remainingText = Number.isInteger(max) ? `，剩余 ${max - start + 1} 轮` : "";
    const reevalText = Array.isArray(plan.reevaluate) ? `，需补评 ${plan.reevaluate.length} 项` : "";
    summary.textContent = [
      `第 ${point.completed_round} 轮已保存，从第 ${start} 轮继续${remainingText}。`,
      Array.isArray(evaluations) && `复用 ${evaluations.length} 条历史评测${reevalText}。`,
      `新运行名：${branch}`,
    ]
      .filter(Boolean)
      .join("\n");
    item.request = { ...request, branch_name: branch, action: "create" };
    create.textContent = `创建第 ${start} 轮分支（不启动）`;
    create.disabled = false;
  } catch (error) {
    if (currentRecovery(item)) {
      summary.textContent = `无法预览检查点：${error.message}`;
      create.disabled = false;
    }
  }
}

export async function createRecoveryBranch() {
  const item = recovery;
  if (!item?.point || !currentRecovery(item) || item.saving || $("recoveryCreate").disabled) {
    return;
  }
  if (!item.request) {
    return previewRecovery(item);
  }
  item.saving = true;
  $("recoveryDraft").disabled = true;
  $("recoveryCreate").disabled = true;
  $("recoveryOther").disabled = true;
  $("recoveryCancel").disabled = true;
  try {
    await hooks.post("/api/checkpoints", item.request);
    if (!currentRecovery(item)) {
      return;
    }
    $("recoveryDialog").close();
    location.hash = hooks.runRoute(item.request.branch_name);
    hooks.toast("已创建分支，尚未启动。确认原任务已退出后，再点击恢复。", "ok");
  } catch (error) {
    if (currentRecovery(item)) {
      $("recoverySummary").textContent = `创建未确认：${error.message}。请检查运行列表后再试。`;
      $("recoveryDraft").disabled = false;
      $("recoveryOther").disabled = false;
    }
  } finally {
    item.saving = false;
    $("recoveryCancel").disabled = false;
  }
}

export async function draftFromRecovery() {
  const item = recovery;
  if (!item?.base || !currentRecovery(item) || item.saving || $("recoveryDraft").hidden) {
    return;
  }
  if (!window.confirm("将用原配置文件的当前内容替换新建页草稿。请核对模型、预算和输入，确认后才会运行。继续吗？")) {
    return;
  }
  item.saving = true;
  $("recoveryDraft").disabled = true;
  try {
    const name = `${item.name.slice(0, 36)}-copy-${Date.now().toString(36)}`;
    const catalog = await hooks.api(`/api/bootstrap?root=${encodeURIComponent(item.root)}&refresh=1`);
    if (!currentRecovery(item)) {
      return;
    }
    const base = catalog.experiments?.find((row) => row.path === item.base && hooks.templateAvailable(row));
    if (!base || !catalog.yaml_editor || hooks.isFileRecipe(base)) {
      throw new Error("原模板不可用，请在新建页重新选择模板。");
    }
    const draft = await hooks.post("/api/experiment", {
      root: item.root,
      action: "preview-yaml",
      name,
      base: item.base,
    });
    if (!currentRecovery(item)) {
      return;
    }
    if (!draft.preview || !draft.content) {
      throw new Error("无法读取原配置，请检查模板。");
    }
    state.catalog = catalog;
    state.gallery = null;
    state.galleryDirty = false;
    $("confirmRun").checked = false;
    $("commandPreview").hidden = true;
    hooks.renderExperimentSelectors();
    $("benchmarkSelect").value = base.benchmark;
    $("optimizationObject").value = "harness";
    hooks.renderBaseOptions(base.path);
    if (hooks.currentBase()?.path !== base.path) {
      throw new Error("原模板不可用，请检查配置。");
    }
    $("expName").value = name;
    state.yamlSource = {
      root: item.root,
      template: hooks.yamlTemplateSelection(),
      content: draft.content,
      surface: draft.surface,
    };
    $("recoveryDialog").close();
    location.hash = "#/new";
    hooks.toast("已生成新草稿，请在高级选项中检查 YAML 和预算。尚未启动实验。", "ok");
  } catch (error) {
    if (currentRecovery(item)) {
      $("recoverySummary").hidden = false;
      $("recoverySummary").textContent = error.message;
      $("recoveryDraft").disabled = false;
    }
  } finally {
    item.saving = false;
  }
}

export function initRecoveryListeners() {
  $("recoveryDraft").addEventListener("click", draftFromRecovery);
  $("recoveryCancel").addEventListener("click", () => $("recoveryDialog").close());
  $("recoveryDialog").addEventListener("cancel", (event) => {
    if (recovery?.saving) {
      event.preventDefault();
    }
  });
  $("recoveryCreate").addEventListener("click", createRecoveryBranch);
  $("recoveryOther").addEventListener("click", () => {
    if (!recovery || !currentRecovery(recovery) || recovery.saving) {
      return;
    }
    $("recoveryDialog").close();
    openCheckpointDialog(recovery.name, recovery.history);
  });
}

export async function resumeSelected() {
  if (!state.selected) {
    return;
  }
  try {
    if (state.detail?.name !== state.selected) {
      return;
    }
    if (needsRecoveryGuide(state.detail)) {
      return guideRecovery(state.selected, state.detail);
    }
    if (!window.confirm(`请确认旧任务已退出。恢复 ${state.selected} 可能调用模型并产生费用，继续吗？`)) {
      return;
    }
    await hooks.post("/api/resume", withRoot({ name: state.selected, dry_run: false, confirm: true }));
    hooks.toast("恢复已提交，由框架检查并继续实验", "ok");
    await hooks.loadDetail();
    await hooks.loadRuns();
  } catch (error) {
    hooks.toast(error.message, "bad");
  }
}

export async function stopSelected() {
  if (!state.selected) {
    return;
  }
  try {
    if (state.detail) {
      state.detail.stop_requested = true;
      hooks.renderDetail();
    }
    await hooks.post("/api/stop", withRoot({ name: state.selected }));
    hooks.toast(`已请求停止 ${state.selected}`, "ok");
  } catch (error) {
    if (state.detail) {
      state.detail.stop_requested = false;
    }
    hooks.toast(error.message, "bad");
  } finally {
    await hooks.loadDetail(false);
  }
}

registerHooks({
  deleteLines,
  openDeleteModal,
  closeDeleteModal,
  confirmDelete,
  clearCheckpointSource,
  resetCheckpointPreview,
  renderCheckpointPoints,
  openCheckpointDialog,
  previewCheckpoint,
  createCheckpointBranch,
  needsRecoveryGuide,
  guideRecovery,
  previewRecovery,
  createRecoveryBranch,
  draftFromRecovery,
  initRecoveryListeners,
  resumeSelected,
  stopSelected,
});
