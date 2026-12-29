// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Paper/artifact snapshot browser, file diff viewer, LaTeX PDF compilation and download.

import { hooks, registerHooks } from "../hooks.js";
import { state } from "../state/store.js";
import { $, escapeHtml } from "../ui/dom.js";
import { fmtMetrics, fmtNumber, fmtTokens, scoreOf } from "../utils/format.js";

const paper = { name: null, snapshots: [], main: "", snapshot: "", file: "", data: null, token: 0 };

export function hasPaperView(detail) {
  const job = detail?.job || {};
  if (detail?.game_replay || detail?.group_series?.length || detail?.config?.scenario === "tank_arena") {
    return false;
  }
  if (job.kind === "artifact") {
    return job.runner !== "cannbench-product";
  }
  return job.image === "host .venv"; // runs launched before the containerized artifact runner
}

export const isValSplit = (row) => row.split === "val" || row.split === "gate";

export function resetPaper() {
  paper.name = null;
  paper.snapshots = [];
  paper.snapshot = "";
  paper.file = "";
  paper.data = null;
  paper.token += 1;
  $("paperSnapshot").innerHTML = "";
  $("paperSummary").textContent = "";
  $("paperEmpty").hidden = true;
  $("paperBody").hidden = true;
  $("paperPdf").hidden = true;
  $("paperPages").innerHTML = "";
  $("paperView").textContent = "";
}

export function paperApi(params) {
  const query = new URLSearchParams({ root: state.root, name: state.selected, ...params });
  return hooks.api(`/api/artifact?${query}`);
}

export function paperValScore(item) {
  const val = [...(item.evaluations || [])].reverse().find(isValSplit);
  return val ? scoreOf(val.metrics) : null;
}

export function paperVerdict(item) {
  const bits = [];
  const guard = item.filter;
  if (guard) {
    bits.push(`护栏 ${guard.failures?.length ? `拒绝（${guard.failures.join("、")}）` : guard.status || "-"}`);
  }
  if (item.gate) {
    bits.push(`准入 ${item.gate.reason || item.gate.status || "-"}`);
  }
  return bits;
}

export function paperSnapshotLabel(item, index) {
  const score = paperValScore(item);
  return [
    `#${index}`,
    item.root ? "基线" : item.attempt_id || item.record_id || "候选",
    item.id.slice(0, 8),
    score !== null ? `val ${fmtNumber(score)}` : null,
    ...paperVerdict(item),
    item.root ? null : `${(item.changes || []).length} 个文件改动`,
    item.error ? "读取失败" : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

export async function loadPaper(force = false) {
  const name = state.selected;
  if (!name || (!force && paper.name === name)) {
    return;
  }
  const previous = force ? paper.snapshot : "";
  resetPaper();
  const token = paper.token;
  $("paperEmpty").hidden = false;
  $("paperEmpty").textContent = "读取快照…";
  try {
    const payload = await paperApi({ view: "list" });
    if (token !== paper.token || state.selected !== name) {
      return;
    }
    paper.name = name;
    paper.main = payload.main || "";
    paper.snapshots = payload.snapshots || [];
    if (!paper.snapshots.length) {
      $("paperEmpty").textContent = "该运行还没有记录任何快照。";
      return;
    }
    $("paperEmpty").hidden = true;
    $("paperSnapshot").innerHTML = paper.snapshots
      .map(
        (item, index) =>
          `<option value="${escapeHtml(item.id)}">${escapeHtml(paperSnapshotLabel(item, index))}</option>`,
      )
      .join("");
    const candidates = paper.snapshots.filter((item) => !item.root && !item.error);
    const fallback = (candidates[candidates.length - 1] || paper.snapshots[0]).id;
    $("paperSnapshot").value = paper.snapshots.some((item) => item.id === previous) ? previous : fallback;
    await selectPaperSnapshot();
  } catch (error) {
    if (token !== paper.token) {
      return;
    }
    $("paperEmpty").hidden = false;
    $("paperEmpty").textContent = error.message;
  }
}

export async function selectPaperSnapshot() {
  const item = paper.snapshots.find((row) => row.id === $("paperSnapshot").value);
  if (!item) {
    return;
  }
  paper.token += 1;
  paper.snapshot = item.id;
  paper.file = "";
  paper.data = null;
  const guard = item.filter || {};
  const valMetrics = fmtMetrics([...(item.evaluations || [])].reverse().find(isValSplit)?.metrics);
  $("paperSummary").textContent = [
    `${item.file_count ?? "-"} 个文件`,
    item.parent_id ? `父快照 ${item.parent_id.slice(0, 8)}` : item.root ? "根快照" : null,
    Number.isFinite(guard.diff_ratio) ? `改动比例 ${(guard.diff_ratio * 100).toFixed(1)}%` : null,
    guard.warnings ? `${guard.warnings} 条护栏警告` : null,
    valMetrics !== "-" ? `val ${valMetrics}` : null,
  ]
    .filter(Boolean)
    .join(" · ");
  if (item.error) {
    $("paperBody").hidden = true;
    $("paperPdf").hidden = true;
    $("paperEmpty").hidden = false;
    $("paperEmpty").textContent = item.error;
    return;
  }
  $("paperEmpty").hidden = true;
  $("paperBody").hidden = false;
  renderPaperFiles(item);
  const first = (item.changes || []).find((change) => change.kind !== "removed");
  await Promise.all([selectPaperFile(first ? first.path : paper.main), loadPaperPdf(false)]);
}

export function renderPaperFiles(item) {
  const changes = item.changes || [];
  const rows = changes.map((change) => ({ ...change }));
  if (paper.main && !rows.some((row) => row.path === paper.main)) {
    rows.push({ path: paper.main, kind: "main" });
  }
  const kinds = { added: "新增", removed: "删除", modified: "", main: "主文件" };
  $("paperFiles").innerHTML =
    rows
      .map((row) => {
        const counts =
          row.kind === "main"
            ? ""
            : `<span class="pf-add">+${row.added ?? 0}</span><span class="pf-del">−${row.removed ?? 0}</span>`;
        const tag = kinds[row.kind] ? `<span class="muted">${kinds[row.kind]}</span>` : "";
        const disabledAttr = row.kind === "removed" ? "disabled" : "";
        return (
          `<li><button type="button" data-path="${escapeHtml(row.path)}" ${disabledAttr}>` +
          `<span class="pf-name mono">${escapeHtml(row.path)}</span>${tag}${counts}</button></li>`
        );
      })
      .join("") || '<li class="muted tiny">无文件</li>';
  if (item.root) {
    $("paperFiles").insertAdjacentHTML(
      "beforeend",
      '<li class="muted tiny" style="padding:6px 8px">根快照没有父版本，只能看全文</li>',
    );
  } else if (!changes.length) {
    $("paperFiles").insertAdjacentHTML(
      "afterbegin",
      '<li class="muted tiny" style="padding:6px 8px">与父快照相比没有文件改动</li>',
    );
  }
}

export async function selectPaperFile(path) {
  if (!path) {
    return;
  }
  const token = paper.token;
  paper.file = path;
  paper.data = null;
  $("paperFiles")
    .querySelectorAll("button[data-path]")
    .forEach((button) => {
      button.classList.toggle("active", button.dataset.path === path);
    });
  $("paperFileName").textContent = path;
  $("paperView").textContent = "读取中…";
  try {
    const data = await paperApi({ view: "file", snapshot: paper.snapshot, file: path });
    if (token !== paper.token || paper.file !== path) {
      return;
    }
    paper.data = data;
    renderPaperText();
  } catch (error) {
    if (token === paper.token && paper.file === path) {
      $("paperView").textContent = error.message;
    }
  }
}

export function renderPaperText() {
  const data = paper.data;
  const view = $("paperView");
  if (!data) {
    return;
  }
  if (data.binary) {
    view.textContent = `二进制文件 · ${fmtTokens(data.size)} 字节`;
    return;
  }
  const mode = document.querySelector('input[name="paperMode"]:checked')?.value || "diff";
  if (mode === "diff" && data.diff) {
    view.innerHTML = data.diff
      .split("\n")
      .map((line) => {
        const klass = line.startsWith("@@")
          ? "ln-hunk"
          : line.startsWith("+++") || line.startsWith("---")
            ? "ln-meta"
            : line.startsWith("+")
              ? "ln-add"
              : line.startsWith("-")
                ? "ln-del"
                : "";
        return `<div class="${klass}">${escapeHtml(line) || "&nbsp;"}</div>`;
      })
      .join("");
  } else {
    const note = mode === "diff" ? "%% 与父快照没有差异，下面显示全文\n\n" : "";
    view.textContent = `${note}${data.content || ""}${data.truncated ? "\n\n%% …内容过长，已截断" : ""}`;
  }
  view.scrollTop = 0;
}

export async function loadPaperPdf(compile) {
  const token = paper.token;
  const snapshot = paper.snapshot;
  const info = $("paperPdfInfo");
  const log = $("paperBuildLog");
  $("paperPdf").hidden = false;
  $("paperPages").innerHTML = "";
  $("paperCompileBtn").hidden = true;
  $("paperDownloadBtn").hidden = true;
  log.hidden = true;
  info.textContent = compile ? "编译中，最长约 2 分钟…" : "读取编译结果…";
  try {
    const result = await paperApi({ view: "pdf", snapshot, ...(compile ? { compile: "1" } : {}) });
    if (token !== paper.token) {
      return;
    }
    if (!result.built) {
      info.textContent = "该快照还没有编译缓存";
      $("paperCompileBtn").hidden = false;
      return;
    }
    const problems = [
      ...(result.errors || []).map((item) => `错误：${typeof item === "string" ? item : JSON.stringify(item)}`),
      ...(result.undefined_refs || []).map((item) => `未定义引用：${item}`),
      ...(result.undefined_citations || []).map((item) => `未定义文献：${item}`),
      result.timed_out ? "编译超时" : null,
    ].filter(Boolean);
    info.textContent = [
      result.ok ? "编译成功" : "编译失败",
      result.pages ? `${result.pages} 页` : null,
      result.pdf_size ? `${(result.pdf_size / 1024).toFixed(0)} KB` : null,
      problems.length ? `${problems.length} 个问题` : null,
      (result.chktex_warnings || []).length ? `chktex ${(result.chktex_warnings || []).length} 条` : null,
    ]
      .filter(Boolean)
      .join(" · ");
    if (problems.length || !result.ok) {
      log.hidden = false;
      log.textContent = [...problems, result.ok ? "" : result.log_tail].filter(Boolean).join("\n");
    }
    $("paperDownloadBtn").hidden = !result.pdf_size;
    for (let page = 1; page <= (result.pages || 0); page += 1) {
      const image = await paperApi({ view: "page", snapshot, page: String(page) });
      if (token !== paper.token) {
        return;
      }
      const node = document.createElement("img");
      node.alt = `第 ${page} 页`;
      node.loading = "lazy";
      node.src = `data:image/png;base64,${image.data}`;
      $("paperPages").append(node);
    }
  } catch (error) {
    if (token !== paper.token) {
      return;
    }
    info.textContent = error.message;
    $("paperCompileBtn").hidden = false;
  }
}

export async function downloadPaperPdf() {
  const button = $("paperDownloadBtn");
  button.disabled = true;
  try {
    const result = await paperApi({ view: "download", snapshot: paper.snapshot });
    const bytes = Uint8Array.from(atob(result.data), (char) => char.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = result.filename || "paper.pdf";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (error) {
    hooks.toast(error.message, "bad");
  } finally {
    button.disabled = false;
  }
}

registerHooks({
  paper,
  hasPaperView,
  isValSplit,
  resetPaper,
  paperApi,
  paperValScore,
  paperVerdict,
  paperSnapshotLabel,
  loadPaper,
  selectPaperSnapshot,
  renderPaperFiles,
  selectPaperFile,
  renderPaperText,
  loadPaperPdf,
  downloadPaperPdf,
});
