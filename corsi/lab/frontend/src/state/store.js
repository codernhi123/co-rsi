// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Shared UI constants, mutable workbench state, and sandbox-safe storage wrapper.

export const labStorage = (() => {
  const memory = new Map();
  return {
    getItem(key) {
      if (memory.has(key)) return memory.get(key);
      try {
        return localStorage.getItem(key);
      } catch {
        return null;
      }
    },
    setItem(key, value) {
      memory.set(key, String(value));
      try {
        localStorage.setItem(key, String(value));
      } catch {
        /* Sandboxed host: keep page state in memory. */
      }
    },
    removeItem(key) {
      memory.set(key, null);
      try {
        localStorage.removeItem(key);
      } catch {
        /* Sandboxed host: the in-memory removal still applies. */
      }
    },
  };
})();

export const STATUS = {
  running: ["运行中", "busy"],
  completed: ["已结束", "ok"],
  archived: ["归档副本", "idle"],
  failed: ["失败", "bad"],
  stopped: ["已停止", "warn"],
  stopping: ["停止中", "warn"],
  interrupted: ["执行已中断", "warn"],
  exited: ["执行已退出", "idle"],
  waiting: ["等待", "idle"],
  processing: ["结果处理中", "idle"],
  preparing: ["准备中", "idle"],
  initializing: ["初始化", "idle"],
  no_log: ["无日志", "idle"],
  unknown: ["待确认", "idle"],
};

export const STAGES = [
  ["select", "SELECT"],
  ["rollout", "ROLLOUT"],
  ["diagnose", "DIAGNOSE"],
  ["optimize", "OPTIMIZE"],
  ["filter", "FILTER"],
  ["gate", "GATE"],
];

export const COLORS = {
  accent: "var(--accent)",
  blue: "var(--blue)",
  warn: "var(--warn)",
  bad: "var(--bad)",
  violet: "var(--violet)",
  ink3: "var(--ink-3)",
  grid: "var(--grid)",
  border: "var(--border-hot)",
};

export const CONTAINER_STATES = {
  volume: "容器卷",
  mirror: "镜像副本",
  running: "运行中",
  exited: "已退出",
  created: "已创建",
  dead: "已失效",
};

export const SPLIT_COLORS = { train: COLORS.accent, val: COLORS.blue, test: COLORS.violet };

export const state = {
  root: "",
  page: "runs",
  catalog: null,
  settings: null,
  runs: [],
  runProjects: [],
  unavailableProjects: [],
  compareRoot: "",
  runsLoaded: false,
  runStatus: "all",
  selected: null,
  detail: null,
  overview: null,
  runsError: "",
  logName: null,
  logOffset: 0,
  logTail: "",
  timers: [],
  compare: null,
  compareMode: false,
  comparePicked: new Set(),
  reviewAttempt: null,
  detailTab: null,
  yamlSource: null,
  templateImage: null,
  scopeRequest: null,
  scopeSelection: null,
  gallery: null,
  galleryDirty: false,
  galleryBlocked: false,
  galleryAdvanced: false,
  galleryCustom: false,
  galleryStarting: false,
};
