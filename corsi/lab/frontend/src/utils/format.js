// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Formatting helpers for timestamps, numbers, metrics, tokens, and paths.

export const METRIC_PERCENT = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 1 });
export const METRIC_NUMBER = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 });
export const METRIC_INTEGER = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 });

export function pad2(value) {
  return String(value).padStart(2, "0");
}

// 时间一律按浏览器本地时区渲染，并带上日期：同年 `MM-DD`，跨年 `YYYY-MM-DD`。
export function fmtTime(value, options) {
  if (!value) return "-";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return "-";
  const short = Boolean(options && options.short);
  const sameYear = date.getFullYear() === new Date().getFullYear();
  const datePart = sameYear
    ? `${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`
    : `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
  const timePart = short
    ? `${pad2(date.getHours())}:${pad2(date.getMinutes())}`
    : `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;
  return `${datePart} ${timePart}`;
}

export function fmtTimeFull(value) {
  // 详情头部与悬停提示用完整日期，避免跨年误读
  if (!value) return "-";
  const date = typeof value === "number" ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return "-";
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ${pad2(
    date.getHours(),
  )}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;
}

export function fmtNumber(value) {
  if (value === null || value === undefined) return "-";
  if (typeof value !== "number") return String(value);
  if (Number.isInteger(value)) return String(value);
  return Math.abs(value) >= 100 ? value.toFixed(1) : value.toFixed(2);
}

export function tokenSummary(usage) {
  if (usage.summary) return usage.summary;
  if (Number.isFinite(usage.reported_tokens)) {
    return { tokens: usage.reported_tokens, complete: Boolean(usage.reported_complete) };
  }
  if (Number.isFinite(usage.display_tokens)) {
    return { tokens: usage.display_tokens, complete: Boolean(usage.complete) };
  }
  return {
    tokens: usage.known_tokens || usage.complete ? usage.known_tokens : null,
    complete: Boolean(usage.complete),
  };
}

export function formatMetric(value, definition = {}) {
  if (!Number.isFinite(value)) return "—";
  if (definition.format === "percent") return METRIC_PERCENT.format(value);
  const formatter = definition.format === "integer" ? METRIC_INTEGER : METRIC_NUMBER;
  return formatter.format(value) + (definition.unit ? ` ${definition.unit}` : "");
}

export function metricDefinitionForValue(definitions, metric, value) {
  const definition = definitions?.[metric];
  if (definition) return definition;
  // Older summaries can omit the definition for the built-in fractional correctness metric.
  return metric === "correct" && Number.isFinite(value) && value >= 0 && value <= 1
    ? { format: "percent", label: "正确率" }
    : {};
}

export function fmtMetrics(metrics, definitions = {}) {
  if (!metrics || typeof metrics !== "object") return "-";
  const parts = Object.entries(metrics)
    .filter(([, value]) => value !== null && value !== undefined)
    .map(([key, value]) => {
      const definition = metricDefinitionForValue(definitions, key, value);
      return `${definition.label || key} ${formatMetric(value, definition)}`;
    });
  return parts.length ? parts.join(" · ") : "-";
}

export function fmtTokens(value) {
  if (!value) return "0";
  return Number(value).toLocaleString("en-US");
}

export function scoreOf(metrics) {
  if (!metrics || typeof metrics !== "object") return null;
  for (const key of ["score", "f1", "correct", "l1_composite"]) {
    const value = metrics[key];
    if (typeof value === "number") return value;
  }
  return null;
}

export function shortPath(path) {
  if (!path) return "";
  return path.length > 66 ? `…${path.slice(-65)}` : path;
}
