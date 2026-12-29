// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "../../..");
const bundlePath = path.join(repoRoot, "corsi/lab/static/model-settings.js");
const bundleCode = fs.readFileSync(bundlePath, "utf8");

function createFakeElement(tagName) {
  const attrs = new Map();
  const listeners = new Map();
  const children = [];
  const classNames = new Set();
  const element = {
    tagName: String(tagName).toUpperCase(),
    children,
    style: {},
    dataset: {},
    textContent: "",
    value: "",
    type: "",
    checked: false,
    disabled: false,
    hidden: false,
    open: false,
    id: "",
    get className() {
      return [...classNames].join(" ");
    },
    set className(val) {
      classNames.clear();
      for (const token of String(val || "").split(/\s+/)) {
        if (token) {
          classNames.add(token);
        }
      }
    },
    classList: {
      add(...tokens) {
        for (const token of tokens) {
          if (token) {
            classNames.add(token);
          }
        }
      },
      remove(...tokens) {
        for (const token of tokens) {
          classNames.delete(token);
        }
      },
      toggle(token, force) {
        if (force === undefined) {
          if (classNames.has(token)) {
            classNames.delete(token);
            return false;
          }
          classNames.add(token);
          return true;
        }
        if (force) {
          classNames.add(token);
        } else {
          classNames.delete(token);
        }
        return Boolean(force);
      },
      contains(token) {
        return classNames.has(token);
      },
    },
    setAttribute(name, value) {
      attrs.set(name, String(value));
      if (name === "id") {
        element.id = String(value);
      }
    },
    getAttribute(name) {
      return attrs.has(name) ? attrs.get(name) : null;
    },
    removeAttribute(name) {
      attrs.delete(name);
    },
    appendChild(child) {
      children.push(child);
      return child;
    },
    append(...nodes) {
      children.push(...nodes);
    },
    replaceChildren(...nodes) {
      children.length = 0;
      children.push(...nodes);
    },
    addEventListener(type, fn) {
      const list = listeners.get(type) || [];
      list.push(fn);
      listeners.set(type, list);
    },
    removeEventListener(type, fn) {
      const list = listeners.get(type);
      if (!list) {
        return;
      }
      const idx = list.indexOf(fn);
      if (idx >= 0) {
        list.splice(idx, 1);
      }
    },
    querySelector() {
      return null;
    },
    querySelectorAll() {
      return [];
    },
    contains(node) {
      return (
        node === element ||
        children.some((child) => child && typeof child.contains === "function" && child.contains(node))
      );
    },
    focus() {},
    scrollIntoView() {},
  };
  return element;
}

function loadModelSettings() {
  const fakeDocument = {
    createElement(tag) {
      return createFakeElement(tag);
    },
    createElementNS(_ns, tag) {
      return createFakeElement(tag);
    },
    createTextNode(text) {
      return { textContent: String(text) };
    },
    getElementById() {
      return null;
    },
    querySelector() {
      return null;
    },
    activeElement: null,
  };
  const fakeWindow = {
    document: fakeDocument,
    location: { href: "http://127.0.0.1:8080/#/settings", hash: "#/settings" },
    addEventListener() {},
    removeEventListener() {},
  };
  const sandbox = {
    window: fakeWindow,
    document: fakeDocument,
    console,
    setTimeout,
    clearTimeout,
    Promise,
    Map,
    Set,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Math,
    Date,
    Error,
    TypeError,
    RegExp,
    JSON,
    URL,
  };
  vm.runInNewContext(bundleCode, sandbox, { filename: "model-settings.js" });
  return { window: fakeWindow };
}

test("model-settings bundle exposes window.rsiModelSettings.mount and rejects non-DOM host", () => {
  const { window } = loadModelSettings();
  assert.equal(typeof window.rsiModelSettings?.mount, "function");
  assert.throws(() => window.rsiModelSettings.mount(null), TypeError);
  assert.throws(() => window.rsiModelSettings.mount({}), TypeError);
});

test("model-settings mount renders .ms-root, tracks dirty state, and cleans up on destroy", () => {
  const { window } = loadModelSettings();
  const host = createFakeElement("section");
  const handle = window.rsiModelSettings.mount(host, {
    config: { profiles: [], default_id: "", roles: {} },
    runtimes: [],
  });
  assert.equal(typeof handle.isDirty, "function");
  assert.equal(typeof handle.destroy, "function");
  assert.equal(handle.isDirty(), false);
  assert.ok(host.children.length > 0);
  assert.equal(host.children[0].className, "ms-root");

  handle.destroy();
  assert.equal(host.children.length, 0);
  // Second destroy is a safe no-op.
  handle.destroy();
  assert.equal(host.children.length, 0);
});

test("model-settings mount tolerates missing callbacks and non-object config", () => {
  const { window } = loadModelSettings();
  const host = createFakeElement("section");
  const handle = window.rsiModelSettings.mount(host, {
    config: "invalid",
    onSave: "not-a-function",
    onCancel: 123,
    onHarness: null,
  });
  assert.equal(handle.isDirty(), false);
  assert.ok(host.children.length > 0);
  handle.destroy();
});

test("model-settings state module enforces URL, harness, dirty, role, delete, and payload contracts", async () => {
  const stateMod = await import("../../../corsi/lab/frontend/src/model-settings/state.js");
  const {
    buildPayload,
    canonicalSnapshot,
    checkDeleteProfile,
    getRoleBackendIssue,
    getRoleProfileIssue,
    isBlankNewDraft,
    isDirty,
    normalizeHarnesses,
    normalizeProfile,
    normalizeRoles,
    validateHttpUrl,
    validateProfilesAndRoles,
  } = stateMod;

  // URL validation
  assert.equal(validateHttpUrl("https://api.example.com/v1"), "");
  assert.equal(validateHttpUrl("http://127.0.0.1:8000"), "");
  assert.ok(validateHttpUrl("ftp://invalid.example.com"));
  assert.ok(validateHttpUrl("not a url"));
  assert.equal(validateHttpUrl(""), "请填写服务地址 BASE_URL");

  // Harness normalization deduplicates by id
  const harnessState = normalizeHarnesses({
    revision: "rev-3",
    items: [
      {
        id: "liteagent",
        label: "LiteAgent",
        connected: true,
        roles: ["planner", "worker"],
        ready: ["planner", "worker"],
      },
      { id: "liteagent", label: "Duplicate", connected: false, roles: ["planner"], ready: [] },
    ],
  });
  assert.equal(harnessState.revision, "rev-3");
  assert.equal(harnessState.items.length, 1);
  assert.equal(harnessState.items[0].id, "liteagent");

  // Blank draft detection and dirty tracking
  const emptyDraft = normalizeProfile({ id: "p-new" }, true);
  assert.equal(isBlankNewDraft(emptyDraft), true);
  const emptyRoles = normalizeRoles({}, true, harnessState);
  const emptyBaseline = canonicalSnapshot([], "", emptyRoles, true, true);
  assert.equal(isDirty([emptyDraft], "", emptyRoles, true, true, emptyBaseline), false);

  // Validation rejects missing harness and missing profile bindings
  const validProfile = normalizeProfile(
    {
      id: "p1",
      name: "Main",
      base_url: "https://api.example.com/v1",
      model: "gpt-4.1",
      has_key: true,
    },
    false,
  );
  const badRoles = normalizeRoles(
    { planner: { backend: "missing-harness", profile: "missing-profile" } },
    true,
    harnessState,
  );
  assert.equal(getRoleBackendIssue("planner", { roles: badRoles, harnessState, hasHarnesses: true })?.kind, "missing");
  assert.ok(getRoleProfileIssue("planner", { roles: badRoles, profiles: [validProfile] }));

  // Delete check protects referenced profile
  const cleanRoles = normalizeRoles({ planner: { backend: "liteagent", profile: "p1" } }, true, harnessState);
  const deleteCheck = checkDeleteProfile("p1", {
    profiles: [validProfile],
    defaultId: "p1",
    roles: cleanRoles,
    hasPlanner: true,
    hasHarnesses: true,
    harnessState,
  });
  assert.equal(deleteCheck.allowed, false);
  assert.equal(deleteCheck.reason, "role-ref");

  // Validation passes and buildPayload produces clean API structure
  const result = validateProfilesAndRoles({
    profiles: [validProfile],
    defaultId: "p1",
    roles: cleanRoles,
    hasPlanner: true,
    hasHarnesses: true,
    harnessState,
    seededEmptyDraft: false,
  });
  assert.equal(result.ok, true);
  const payload = buildPayload({
    profiles: [validProfile],
    defaultId: "p1",
    roles: cleanRoles,
    revision: "rev-3",
    hasPlanner: true,
  });
  assert.equal(payload.default_id, "p1");
  assert.equal(payload.revision, "rev-3");
  assert.equal(payload.profiles.length, 1);
  assert.equal(payload.profiles[0].id, "p1");
  assert.equal(payload.roles.planner.profile, "p1");
  // Empty api_key must be omitted while preserving has_key: true
  assert.equal("api_key" in payload.profiles[0], false);
  assert.equal(payload.profiles[0].has_key, true);

  // Entering api_key includes secret and flips has_key to true; hasKeyKnown=false omits has_key
  const updatedProfile = normalizeProfile(
    { id: "p2", name: "Alt", base_url: "https://alt.example.com/v1", model: "m2" },
    true,
  );
  updatedProfile.api_key = "sk-secret";
  const payloadWithSecret = buildPayload({
    profiles: [updatedProfile],
    defaultId: "p2",
    roles: normalizeRoles({ worker: { backend: "codex", profile: "p2" } }, true, harnessState),
    revision: "rev-4",
    hasPlanner: true,
  });
  assert.equal(payloadWithSecret.profiles[0].api_key, "sk-secret");
  assert.equal("has_key" in payloadWithSecret.profiles[0], false);
  assert.equal(payloadWithSecret.roles.worker.profile, "");

  // isDirty transitions to true when editing profile, defaultId, or role
  const savedBaseline = canonicalSnapshot([validProfile], "p1", cleanRoles, true, false);
  assert.equal(isDirty([validProfile], "p1", cleanRoles, true, false, savedBaseline), false);
  assert.equal(isDirty([{ ...validProfile, name: "Renamed" }], "p1", cleanRoles, true, false, savedBaseline), true);
  assert.equal(isDirty([validProfile], "p2", cleanRoles, true, false, savedBaseline), true);
  assert.equal(
    isDirty(
      [validProfile],
      "p1",
      { ...cleanRoles, target: { backend: "liteagent", profile: "p1" } },
      true,
      false,
      savedBaseline,
    ),
    true,
  );

  // checkDeleteProfile covers missing, harness-ref, default (multi-profile), and allowed
  const unusedProfile = normalizeProfile(
    { id: "p-free", name: "Free", base_url: "https://free.example.com/v1", model: "m", has_key: true },
    false,
  );
  const harnessWithRef = normalizeHarnesses({
    revision: "rev-5",
    items: [
      { id: "liteagent", label: "LiteAgent", connected: true, roles: ["planner"], ready: ["planner"], profile: "p-h" },
    ],
  });
  const harnessRefProfile = normalizeProfile(
    { id: "p-h", name: "HarnessModel", base_url: "https://h.example.com/v1", model: "m", has_key: true },
    false,
  );
  assert.equal(
    checkDeleteProfile("nope", {
      profiles: [validProfile],
      defaultId: "p1",
      roles: cleanRoles,
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
    }).reason,
    "missing",
  );
  assert.equal(
    checkDeleteProfile("p-h", {
      profiles: [harnessRefProfile, unusedProfile],
      defaultId: "p-h",
      roles: normalizeRoles({}, true, harnessWithRef),
      hasPlanner: true,
      hasHarnesses: true,
      harnessState: harnessWithRef,
    }).reason,
    "harness-ref",
  );
  assert.equal(
    checkDeleteProfile("p-free", {
      profiles: [unusedProfile, validProfile],
      defaultId: "p-free",
      roles: normalizeRoles({}, true, harnessState),
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
    }).reason,
    "default",
  );
  assert.equal(
    checkDeleteProfile("p-free", {
      profiles: [unusedProfile, validProfile],
      defaultId: "p1",
      roles: normalizeRoles({}, true, harnessState),
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
    }).allowed,
    true,
  );

  // validateProfilesAndRoles covers all error reasons
  assert.equal(
    validateProfilesAndRoles({
      profiles: [],
      defaultId: "",
      roles: cleanRoles,
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
      seededEmptyDraft: false,
    }).reason,
    "no-profiles",
  );
  assert.equal(
    validateProfilesAndRoles({
      profiles: [emptyDraft],
      defaultId: "",
      roles: emptyRoles,
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
      seededEmptyDraft: true,
    }).reason,
    "blank-draft",
  );
  const newNoKey = normalizeProfile(
    { id: "p-nokey", name: "NoKey", base_url: "https://nokey.example.com/v1", model: "m" },
    true,
  );
  assert.equal(
    validateProfilesAndRoles({
      profiles: [newNoKey],
      defaultId: "p-nokey",
      roles: emptyRoles,
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
      seededEmptyDraft: false,
    }).reason,
    "invalid-profile",
  );
  assert.equal(
    validateProfilesAndRoles({
      profiles: [validProfile],
      defaultId: "missing",
      roles: emptyRoles,
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
      seededEmptyDraft: false,
    }).reason,
    "missing-default",
  );
  assert.equal(
    validateProfilesAndRoles({
      profiles: [validProfile],
      defaultId: "p1",
      roles: badRoles,
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
      seededEmptyDraft: false,
    }).reason,
    "role-backend-issue",
  );
  assert.equal(
    validateProfilesAndRoles({
      profiles: [validProfile],
      defaultId: "p1",
      roles: normalizeRoles({ planner: { backend: "liteagent", profile: "missing-p" } }, true, harnessState),
      hasPlanner: true,
      hasHarnesses: true,
      harnessState,
      seededEmptyDraft: false,
    }).reason,
    "role-profile-issue",
  );
});
