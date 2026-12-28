// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Core DOM helpers, HTML escaping, status chips, toast notifications, and route animation.

import { hooks, registerHooks } from "../hooks.js";
import { STATUS } from "../state/store.js";

export const $ = (id) => document.getElementById(id);

export function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

export function statusChip(status) {
  const entry = STATUS[status] || [status || "未知", "idle"];
  return `<span class="chip ${entry[1]}">${escapeHtml(entry[0])}</span>`;
}

let toastTimer = null;
export function toast(message, kind) {
  const node = $("toast");
  node.textContent = message;
  node.className = `toast ${kind || ""}`;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    node.hidden = true;
  }, 4200);
}

export function animateRoute(panel) {
  if (
    !panel ||
    panel.id === "agentPage" ||
    document.body.classList.contains("booting") ||
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  ) {
    return;
  }
  panel.animate?.(
    [
      { opacity: 0, transform: "translateY(7px)" },
      { opacity: 1, transform: "translateY(0)" },
    ],
    { duration: 220, easing: "ease-out" },
  );
}

registerHooks({ toast, animateRoute });

export { hooks };
