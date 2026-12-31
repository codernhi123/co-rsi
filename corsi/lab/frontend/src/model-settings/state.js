// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Pure state, normalization, validation, and serialization helpers for model settings.
// Must remain DOM-free at module top level so Node ESM unit tests can import directly.

import { ROLE_KEYS, ROLE_META } from "./constants.js";

export function isPlannerCliBackend(backend) {
  return (
    String(backend || "")
      .trim()
      .toLowerCase() === "codex"
  );
}

export function isWorkerCliBackend(backend) {
  const norm = String(backend || "")
    .trim()
    .toLowerCase();
  return norm === "codex" || norm === "workswarm";
}

export function generateProfileId(existingIds) {
  const letters = "abcdefghijklmnopqrstuvwxyz";
  const chars = "abcdefghijklmnopqrstuvwxyz0123456789";
  for (let attempt = 0; attempt < 32; attempt += 1) {
    let id = letters[Math.floor(Math.random() * letters.length)];
    for (let i = 0; i < 6; i += 1) {
      id += chars[Math.floor(Math.random() * chars.length)];
    }
    if (!existingIds.has(id)) {
      return id;
    }
  }
  return `p${Date.now().toString(36).slice(-6)}`;
}

export function normalizeRuntimes(rawRuntimes) {
  if (!Array.isArray(rawRuntimes) || rawRuntimes.length === 0) {
    return [];
  }
  return rawRuntimes
    .filter((item) => item && typeof item === "object" && typeof item.id === "string" && item.id.trim())
    .map((item) => ({
      id: item.id.trim(),
      label: typeof item.label === "string" && item.label.trim() ? item.label.trim() : item.id.trim(),
      available: item.available !== false,
      reason: typeof item.reason === "string" ? item.reason.trim() : "",
    }));
}

export function normalizeHarnesses(rawHarnesses) {
  const src = rawHarnesses && typeof rawHarnesses === "object" ? rawHarnesses : {};
  const revision = typeof src.revision === "string" ? src.revision : "";
  const rawItems = Array.isArray(src.items) ? src.items : [];
  const seen = new Set();
  const items = [];
  for (const item of rawItems) {
    if (!item || typeof item !== "object" || typeof item.id !== "string" || !item.id.trim()) {
      continue;
    }
    const id = item.id.trim();
    if (seen.has(id)) {
      continue;
    }
    seen.add(id);
    const roles = Array.isArray(item.roles)
      ? [...new Set(item.roles.map((r) => String(r || "").trim()).filter((r) => ROLE_KEYS.includes(r)))]
      : [];
    const ready = Array.isArray(item.ready)
      ? [...new Set(item.ready.map((r) => String(r || "").trim()).filter((r) => ROLE_KEYS.includes(r)))]
      : [];
    const reasons = {};
    if (item.reasons && typeof item.reasons === "object") {
      for (const rk of ROLE_KEYS) {
        if (typeof item.reasons[rk] === "string" && item.reasons[rk].trim()) {
          reasons[rk] = item.reasons[rk].trim();
        }
      }
    }
    items.push({
      id,
      label: typeof item.label === "string" && item.label.trim() ? item.label.trim() : id,
      builtin: Boolean(item.builtin),
      connected: Boolean(item.connected),
      version: typeof item.version === "string" ? item.version.trim() : "",
      roles,
      ready,
      reasons,
      managedInstalled: item.managed_installed === true,
      plannerEnvironment: typeof item.planner_environment === "string" ? item.planner_environment : null,
      guide: typeof item.guide === "string" ? item.guide.trim() : "",
      profile: typeof item.profile === "string" ? item.profile.trim() : "",
    });
  }
  return { revision, items };
}

export function usableRolesForHarness(item) {
  if (!item) {
    return [];
  }
  return item.roles.filter((r) => item.ready.includes(r));
}

export function normalizeProfile(raw, isNew = false) {
  const hasKeyKnown = typeof raw?.has_key === "boolean";
  return {
    id: typeof raw?.id === "string" ? raw.id.trim() : "",
    name: typeof raw?.name === "string" ? raw.name : "",
    base_url: typeof raw?.base_url === "string" ? raw.base_url : "",
    model: typeof raw?.model === "string" ? raw.model : "",
    hasKeyKnown,
    has_key: hasKeyKnown ? raw.has_key : undefined,
    api_key: "",
    isNew,
    showKey: false,
  };
}

export function normalizeRoles(rawRoles, hasPlanner, harnessState = null) {
  const src = rawRoles && typeof rawRoles === "object" ? rawRoles : {};
  const pSrc = src.planner && typeof src.planner === "object" ? src.planner : {};
  const tSrc = src.target && typeof src.target === "object" ? src.target : {};
  const wSrc = src.worker && typeof src.worker === "object" ? src.worker : {};

  let plannerBackend = typeof pSrc.backend === "string" && pSrc.backend.trim() ? pSrc.backend.trim() : "";
  if (!plannerBackend && !harnessState) plannerBackend = "liteagent";

  const plannerProfile =
    hasPlanner && isPlannerCliBackend(plannerBackend)
      ? ""
      : typeof pSrc.profile === "string"
        ? pSrc.profile.trim()
        : "";

  const targetBackend = typeof tSrc.backend === "string" ? tSrc.backend.trim() : "";
  const targetProfile = typeof tSrc.profile === "string" ? tSrc.profile.trim() : "";

  const workerBackend = typeof wSrc.backend === "string" ? wSrc.backend.trim() : "";
  const workerProfile = isWorkerCliBackend(workerBackend)
    ? ""
    : typeof wSrc.profile === "string"
      ? wSrc.profile.trim()
      : "";

  return {
    planner: { backend: plannerBackend, profile: plannerProfile },
    target: { backend: targetBackend, profile: targetProfile },
    worker: { backend: workerBackend, profile: workerProfile },
  };
}

export function isBlankNewDraft(profile) {
  return (
    profile.isNew &&
    !profile.name.trim() &&
    !profile.base_url.trim() &&
    !profile.model.trim() &&
    !profile.api_key.trim()
  );
}

export function canonicalSnapshot(profiles, defaultId, roles, hasPlanner, seededEmptyDraft) {
  const effectiveProfiles =
    seededEmptyDraft && profiles.length === 1 && isBlankNewDraft(profiles[0])
      ? []
      : profiles.map((p) => ({
          id: p.id,
          name: p.name.trim(),
          base_url: p.base_url.trim(),
          model: p.model.trim(),
          has_key_input: Boolean(p.api_key.trim()),
          isNew: Boolean(p.isNew),
        }));

  const effectiveDefaultId = effectiveProfiles.length === 0 ? "" : defaultId;
  const effectiveRoles = {
    planner: hasPlanner
      ? {
          backend: roles.planner.backend,
          profile: isPlannerCliBackend(roles.planner.backend) ? "" : roles.planner.profile,
        }
      : {
          backend: roles.planner.backend,
          profile: roles.planner.profile,
        },
    target: {
      backend: roles.target.backend,
      profile: roles.target.profile,
    },
    worker: {
      backend: roles.worker.backend,
      profile: isWorkerCliBackend(roles.worker.backend) ? "" : roles.worker.profile,
    },
  };

  return JSON.stringify({
    profiles: effectiveProfiles,
    default_id: effectiveDefaultId,
    roles: effectiveRoles,
  });
}

export function isDirty(profiles, defaultId, roles, hasPlanner, seededEmptyDraft, baseline) {
  return canonicalSnapshot(profiles, defaultId, roles, hasPlanner, seededEmptyDraft) !== baseline;
}

export function shortUrlLabel(rawUrl) {
  const trimmed = String(rawUrl || "").trim();
  if (!trimmed) {
    return "";
  }
  try {
    const parsed = new URL(trimmed);
    return `${parsed.host}${parsed.pathname === "/" ? "" : parsed.pathname}`;
  } catch {
    return trimmed;
  }
}

export function validateHttpUrl(value) {
  const trimmed = String(value || "").trim();
  if (!trimmed) {
    return "请填写服务地址 BASE_URL";
  }
  try {
    const url = new URL(trimmed);
    if (url.protocol !== "http:" && url.protocol !== "https:") {
      return "服务地址必须使用 http:// 或 https://";
    }
    if (!url.host) {
      return "服务地址格式不正确";
    }
    return "";
  } catch {
    return "服务地址格式不正确（示例：https://api.deepseek.com/v1）";
  }
}

export function formatVersionTag(version) {
  const trimmed = String(version || "").trim();
  if (!trimmed) {
    return "";
  }
  return /^v/i.test(trimmed) ? trimmed : `v${trimmed}`;
}

export function findProfileById(profiles, id) {
  return profiles.find((p) => p.id === id) || null;
}

export function findHarnessById(harnessState, id) {
  return harnessState.items.find((h) => h.id === id) || null;
}

export function validHarnessesForRole(harnessState, roleKey) {
  return harnessState.items.filter((h) => h.connected && h.roles.includes(roleKey) && h.ready.includes(roleKey));
}

export function getRoleBackendIssue(roleKey, { roles, harnessState, hasHarnesses }) {
  if (!hasHarnesses) {
    return null;
  }
  const backend = roles[roleKey].backend;
  if (!backend) return null;
  const item = findHarnessById(harnessState, backend);
  if (!item) {
    return {
      kind: "missing",
      message: `原配置后端「${backend}」不在当前支持的 Harness 目录中，请切换为其他已就绪后端。`,
      harnessId: backend,
    };
  }
  if (!item.connected) {
    return {
      kind: "disconnected",
      message: `当前配置的「${item.label}」尚未接入（已断开），请切换后端或前往「Harness 管理」重新接入。`,
      harnessId: item.id,
    };
  }
  if (!item.roles.includes(roleKey)) {
    return {
      kind: "unsupported",
      message: `「${item.label}」不支持 ${ROLE_META[roleKey].title}（${ROLE_META[roleKey].tag}）角色，请切换后端。`,
      harnessId: item.id,
    };
  }
  if (!item.ready.includes(roleKey)) {
    const reason = item.reasons[roleKey] || "未通过环境检测";
    return {
      kind: "unready",
      message: `「${item.label}」当前未就绪（${reason}），请前往「Harness 管理」按引导修复并重检，或切换其他已就绪后端。`,
      harnessId: item.id,
    };
  }
  return null;
}

export function getRoleProfileIssue(roleKey, { roles, profiles }) {
  const backend = roles[roleKey].backend;
  if (roleKey === "planner" && isPlannerCliBackend(backend)) {
    return null;
  }
  if (roleKey === "worker" && isWorkerCliBackend(backend)) {
    return null;
  }
  const profId = roles[roleKey].profile;
  if (profId && !findProfileById(profiles, profId)) {
    return {
      message: `引用的模型连接「${profId}」已不存在，请重新选择或改为沿用默认。`,
    };
  }
  return null;
}

export function countRoleIssues({ roles, profiles, harnessState, hasHarnesses, hasPlanner }) {
  let issues = 0;
  for (const rk of ROLE_KEYS) {
    if (rk === "planner" && !hasPlanner) {
      continue;
    }
    if (
      getRoleBackendIssue(rk, { roles, harnessState, hasHarnesses }) ||
      getRoleProfileIssue(rk, { roles, profiles })
    ) {
      issues += 1;
    }
  }
  return issues;
}

export function getRoleReferencesFor(profileId, { roles, hasPlanner }) {
  const refs = [];
  if (hasPlanner && !isPlannerCliBackend(roles.planner.backend) && roles.planner.profile === profileId) {
    refs.push("规划助手 (Planner)");
  }
  if (roles.target.profile === profileId) {
    refs.push("优化目标 (Target)");
  }
  if (!isWorkerCliBackend(roles.worker.backend) && roles.worker.profile === profileId) {
    refs.push("优化执行器 (Worker)");
  }
  return refs;
}

export function getHarnessReferencesFor(profileId, { harnessState, hasHarnesses }) {
  if (!hasHarnesses) {
    return [];
  }
  return harnessState.items.filter((h) => h.connected && h.profile === profileId).map((h) => h.label);
}

export function getShortRefsFor(profileId, { roles, hasPlanner, harnessState, hasHarnesses }) {
  const refs = [];
  if (hasPlanner && !isPlannerCliBackend(roles.planner.backend) && roles.planner.profile === profileId) {
    refs.push("Planner");
  }
  if (roles.target.profile === profileId) {
    refs.push("Target");
  }
  if (!isWorkerCliBackend(roles.worker.backend) && roles.worker.profile === profileId) {
    refs.push("Worker");
  }
  for (const hLabel of getHarnessReferencesFor(profileId, { harnessState, hasHarnesses })) {
    refs.push(`Harness:${hLabel}`);
  }
  return refs;
}

export function getDefaultProfileLabel(profiles, defaultId) {
  const def = findProfileById(profiles, defaultId);
  if (!def) {
    return "沿用默认（未设置默认连接）";
  }
  const label = def.name.trim() || def.model.trim() || def.id;
  return `沿用默认（${label}）`;
}

export function getRoleDefaultProfileLabel(roleBackend, { profiles, defaultId, harnessState, hasHarnesses }) {
  if (hasHarnesses && roleBackend) {
    const h = findHarnessById(harnessState, roleBackend);
    if (h?.connected && h.profile) {
      const hp = findProfileById(profiles, h.profile);
      const label = hp ? hp.name.trim() || hp.model.trim() || hp.id : h.profile;
      return `沿用 ${h.label} 默认（${label}）`;
    }
  }
  return getDefaultProfileLabel(profiles, defaultId);
}

export function checkDeleteProfile(profileId, { profiles, defaultId, roles, hasPlanner, hasHarnesses, harnessState }) {
  const target = findProfileById(profiles, profileId);
  if (!target) {
    return { allowed: false, reason: "missing", message: "" };
  }
  const label = target.name.trim() || target.id;
  const roleRefs = getRoleReferencesFor(profileId, { roles, hasPlanner });
  if (roleRefs.length > 0) {
    return {
      allowed: false,
      reason: "role-ref",
      message: `无法删除「${label}」：当前正被 ${roleRefs.join("、")} 引用，请先在「角色配置」中切换为其他连接或“沿用默认”。`,
    };
  }
  const harnessRefs = getHarnessReferencesFor(profileId, { harnessState, hasHarnesses });
  if (harnessRefs.length > 0) {
    return {
      allowed: false,
      reason: "harness-ref",
      message: `无法删除「${label}」：当前正被已接入 Harness（${harnessRefs.join("、")}）设为默认模型，请先在「Harness 管理」中更换并更新。`,
    };
  }
  if (defaultId === profileId && profiles.length > 1) {
    return {
      allowed: false,
      reason: "default",
      message: `无法删除「${label}」：该连接当前为默认连接，请先将其他连接设为默认后再删除。`,
    };
  }
  return { allowed: true };
}

export function validateProfilesAndRoles({
  profiles,
  defaultId,
  roles,
  hasPlanner,
  hasHarnesses,
  harnessState,
  seededEmptyDraft,
}) {
  const fieldErrors = new Map();

  if (!profiles.length) {
    return {
      ok: false,
      fieldErrors,
      reason: "no-profiles",
      tab: hasHarnesses ? "models" : null,
      message: "请至少添加一个默认模型连接。仅使用 CLI 规划时，可取消并在新对话中选择后端。",
    };
  }

  if (seededEmptyDraft && profiles.length === 1 && isBlankNewDraft(profiles[0])) {
    const only = profiles[0];
    fieldErrors.set(only.id, {
      name: "请填写连接名称",
      base_url: "请填写服务地址 BASE_URL",
      model: "请填写模型名",
      api_key: "新建连接必须填写 API Key",
    });
    return {
      ok: false,
      fieldErrors,
      reason: "blank-draft",
      tab: hasHarnesses ? "models" : null,
      focusProfileId: only.id,
      focusField: "name",
      message: "请完善默认模型连接信息后再保存。",
    };
  }

  let firstInvalidProfileId = "";
  let firstInvalidField = "";
  let firstErrorMessage = "";

  for (const p of profiles) {
    const errs = {};
    if (!p.name.trim()) {
      errs.name = "请填写连接名称";
    }
    const urlErr = validateHttpUrl(p.base_url);
    if (urlErr) {
      errs.base_url = urlErr;
    }
    if (!p.model.trim()) {
      errs.model = "请填写模型名";
    }
    if (p.isNew && !p.api_key.trim()) {
      errs.api_key = "新建连接必须填写 API Key";
    }

    if (Object.keys(errs).length > 0) {
      fieldErrors.set(p.id, errs);
      if (!firstInvalidProfileId) {
        firstInvalidProfileId = p.id;
        firstInvalidField = Object.keys(errs)[0];
        const label = p.name.trim() || (p.isNew ? "新建连接" : p.id);
        firstErrorMessage = `连接「${label}」存在未完成项：${errs[firstInvalidField]}`;
      }
    }
  }

  if (firstInvalidProfileId) {
    return {
      ok: false,
      fieldErrors,
      reason: "invalid-profile",
      tab: hasHarnesses ? "models" : null,
      focusProfileId: firstInvalidProfileId,
      focusField: firstInvalidField,
      message: firstErrorMessage,
    };
  }

  if (profiles.length > 0 && (!defaultId || !findProfileById(profiles, defaultId))) {
    return {
      ok: false,
      fieldErrors,
      reason: "missing-default",
      tab: hasHarnesses ? "models" : null,
      message: "请先将一个模型连接设为默认连接。",
    };
  }

  if (hasHarnesses) {
    for (const rk of ROLE_KEYS) {
      if (rk === "planner" && !hasPlanner) {
        continue;
      }
      const issue = getRoleBackendIssue(rk, { roles, harnessState, hasHarnesses });
      if (issue) {
        return {
          ok: false,
          fieldErrors,
          reason: "role-backend-issue",
          tab: "roles",
          focusRoleKey: rk,
          focusRoleKind: "backend",
          message: `${ROLE_META[rk].title} (${ROLE_META[rk].tag}) 配置需要修复：${issue.message}`,
        };
      }
    }
  }

  const roleChecks = [
    hasPlanner && !isPlannerCliBackend(roles.planner.backend)
      ? ["planner", "规划助手 (Planner)", roles.planner.profile]
      : null,
    ["target", "优化目标 (Target)", roles.target.profile],
    !isWorkerCliBackend(roles.worker.backend) ? ["worker", "优化执行器 (Worker)", roles.worker.profile] : null,
  ].filter(Boolean);

  for (const [roleKey, roleLabel, profId] of roleChecks) {
    if (profId && !findProfileById(profiles, profId)) {
      return {
        ok: false,
        fieldErrors,
        reason: "role-profile-issue",
        tab: hasHarnesses ? "roles" : null,
        focusRoleKey: roleKey,
        focusRoleKind: "profile",
        message: `${roleLabel} 引用了不存在的连接「${profId}」，请重新选择。`,
      };
    }
  }

  return { ok: true, fieldErrors };
}

export function buildPayload({ profiles, defaultId, roles, revision, hasPlanner }) {
  const outProfiles = profiles.map((p) => {
    const key = p.api_key.trim();
    const entry = {
      id: p.id,
      name: p.name.trim(),
      base_url: p.base_url.trim(),
      model: p.model.trim(),
    };
    if (p.hasKeyKnown) {
      entry.has_key = Boolean(p.has_key || key);
    }
    if (key) {
      entry.api_key = key;
    }
    return entry;
  });

  const outRoles = {
    planner: hasPlanner
      ? {
          backend: roles.planner.backend,
          profile: isPlannerCliBackend(roles.planner.backend) ? "" : roles.planner.profile,
        }
      : {
          backend: roles.planner.backend,
          profile: roles.planner.profile,
        },
    target: {
      backend: roles.target.backend,
      profile: roles.target.profile,
    },
    worker: {
      backend: roles.worker.backend,
      profile: isWorkerCliBackend(roles.worker.backend) ? "" : roles.worker.profile,
    },
  };

  return {
    profiles: outProfiles,
    default_id: outProfiles.length > 0 ? defaultId : "",
    roles: outRoles,
    revision,
  };
}
