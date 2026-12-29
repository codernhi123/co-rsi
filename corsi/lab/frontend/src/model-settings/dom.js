// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// DOM/SVG creation and select population helpers for the model settings view.

import { SVG_NS } from "./constants.js";
import { getRoleDefaultProfileLabel } from "./state.js";

export function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) {
    node.className = className;
  }
  if (text !== undefined && text !== null) {
    node.textContent = String(text);
  }
  return node;
}

export function svgIcon(kind) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "ms-icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const add = (tag, attrs) => {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) {
      node.setAttribute(k, String(v));
    }
    svg.appendChild(node);
  };
  if (kind === "plus") {
    add("path", { d: "M5 12h14M12 5v14" });
  } else if (kind === "alert") {
    add("circle", { cx: "12", cy: "12", r: "9" });
    add("path", { d: "M12 8v5M12 16h.01" });
  } else if (kind === "trash") {
    add("path", {
      d: "M4 7h16M10 11v6M14 11v6M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12M9 7V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v3",
    });
  } else if (kind === "star") {
    add("path", { d: "m12 3 2.7 5.5 6.1.9-4.4 4.3 1 6.1L12 17l-5.4 2.8 1-6.1-4.4-4.3 6.1-.9Z" });
  } else if (kind === "close") {
    add("path", { d: "M6 6l12 12M18 6 6 18" });
  } else if (kind === "check") {
    add("path", { d: "M5 12.5 9.5 17 19 7.5" });
  } else if (kind === "refresh") {
    add("path", { d: "M20 11a8 8 0 0 0-14.5-4.5M4 4v5h5M4 13a8 8 0 0 0 14.5 4.5M20 20v-5h-5" });
  } else if (kind === "plug") {
    add("path", { d: "M12 22v-5M9 7V2M15 7V2M7 7h10v5a5 5 0 0 1-10 0V7Z" });
  } else if (kind === "layers") {
    add("path", { d: "m12 3 9 4.5-9 4.5-9-4.5L12 3ZM3 12l9 4.5 9-4.5M3 16.5 12 21l9-4.5" });
  } else if (kind === "sliders") {
    add("path", { d: "M4 6h16M4 12h16M4 18h16M9 4v4M15 10v4M11 16v4" });
  } else if (kind === "chevron") {
    add("path", { d: "m6 9 6 6 6-6" });
  }
  return svg;
}

export function populateSavedModelSelect(selectEl, savedProfiles, currentValue) {
  const opts = [];
  const noneOpt = el("option", null, savedProfiles.length > 0 ? "不指定（沿用全局默认）" : "不绑定模型（可独立使用）");
  noneOpt.value = "";
  opts.push(noneOpt);

  for (const sp of savedProfiles) {
    const namePart = sp.name || sp.id;
    const modelPart = sp.model ? ` · ${sp.model}` : "";
    const opt = el("option", null, `${namePart}${modelPart}`);
    opt.value = sp.id;
    opts.push(opt);
  }

  if (currentValue && !savedProfiles.some((sp) => sp.id === currentValue)) {
    const staleOpt = el("option", null, `已失效模型（${currentValue}）`);
    staleOpt.value = currentValue;
    opts.push(staleOpt);
  }

  selectEl.replaceChildren(...opts);
  selectEl.value = currentValue;
}

export function populateProfileSelect(
  selectEl,
  { profiles, defaultId, harnessState, hasHarnesses, currentValue, roleBackend = "" },
) {
  const opts = [];
  const defOpt = el(
    "option",
    null,
    getRoleDefaultProfileLabel(roleBackend, { profiles, defaultId, harnessState, hasHarnesses }),
  );
  defOpt.value = "";
  opts.push(defOpt);

  for (const p of profiles) {
    const namePart = p.name.trim() || (p.isNew ? "新建连接" : p.id);
    const modelPart = p.model.trim() ? ` · ${p.model.trim()}` : "";
    const defTag = p.id === defaultId ? " [默认]" : "";
    const opt = el("option", null, `${namePart}${modelPart}${defTag}`);
    opt.value = p.id;
    opts.push(opt);
  }

  if (currentValue && !profiles.some((p) => p.id === currentValue)) {
    const staleOpt = el("option", null, `已失效连接（${currentValue} · 需修复）`);
    staleOpt.value = currentValue;
    opts.push(staleOpt);
  }

  selectEl.replaceChildren(...opts);
  selectEl.value = currentValue;
}
