// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Static constants and option tables for the RSI Lab environment configuration view.

export const SVG_NS = "http://www.w3.org/2000/svg";

export const ROLE_KEYS = ["planner", "target", "worker"];

export const ROLE_META = {
  planner: {
    title: "规划助手",
    tag: "Planner",
    aria: "规划助手角色配置",
    backendLabel: "规划后端",
  },
  target: {
    title: "优化目标",
    tag: "Target",
    aria: "优化目标角色配置",
    backendLabel: "Target 后端",
    note: "切换后端将匹配对应底座模板；产物型 Target 不使用 Agent 后端。",
  },
  worker: {
    title: "优化执行器",
    tag: "Worker",
    aria: "优化执行器角色配置",
    backendLabel: "Worker 后端",
    note: "原生 Worker 需与模板兼容。CLI 后端仅用于 agentic_mutator，模型由 CLI 管理。",
  },
};

export const TAB_ITEMS = [
  { id: "models", label: "模型管理", icon: "layers" },
  { id: "harness", label: "Harness 管理", icon: "plug" },
  { id: "roles", label: "角色配置", icon: "sliders" },
];

export const VALID_TABS = new Set(TAB_ITEMS.map((t) => t.id));

export const TARGET_BACKENDS = [
  { id: "", label: "跟随配方" },
  { id: "liteagent", label: "LiteAgent" },
  { id: "jiuwenswarm", label: "JiuwenSwarm" },
  { id: "codex", label: "Codex（Harness）" },
];

export const WORKER_BACKENDS = [
  { id: "", label: "跟随配方" },
  { id: "liteagent", label: "LiteAgent" },
  { id: "jiuwenswarm", label: "JiuwenSwarm" },
  { id: "codex", label: "Codex（CLI · 仅 agentic_mutator）" },
  { id: "workswarm", label: "WorkSwarm（CLI · 仅 agentic_mutator）" },
];
