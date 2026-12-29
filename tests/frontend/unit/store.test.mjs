// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import assert from "node:assert/strict";
import test from "node:test";
import { labStorage, STAGES, STATUS } from "../../../corsi/lab/frontend/src/state/store.js";

function withLocalStorage(mockStorage, fn) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    enumerable: true,
    writable: true,
    value: mockStorage,
  });
  try {
    fn();
  } finally {
    if (previous) {
      Object.defineProperty(globalThis, "localStorage", previous);
    } else {
      delete globalThis.localStorage;
    }
  }
}

test("labStorage reads, writes, and removes through localStorage in normal mode", () => {
  const backing = new Map();
  const mockStorage = {
    getItem(key) {
      return backing.has(key) ? backing.get(key) : null;
    },
    setItem(key, value) {
      backing.set(key, String(value));
    },
    removeItem(key) {
      backing.delete(key);
    },
  };
  withLocalStorage(mockStorage, () => {
    const key = "corsi.test.normal";
    backing.set(key, "preexisting");
    assert.equal(labStorage.getItem(key), "preexisting");

    labStorage.setItem(key, 123);
    assert.equal(backing.get(key), "123");
    assert.equal(labStorage.getItem(key), "123");

    labStorage.removeItem(key);
    assert.equal(backing.has(key), false);
    assert.equal(labStorage.getItem(key), null);
  });
});

test("labStorage falls back to in-memory map when localStorage throws SecurityError", () => {
  const previous = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "localStorage", {
    configurable: true,
    enumerable: true,
    get() {
      const error = new Error("The document is sandboxed and lacks the allow-same-origin flag.");
      error.name = "SecurityError";
      throw error;
    },
  });
  try {
    const key = "corsi.test.sandbox";
    assert.equal(labStorage.getItem(key), null);

    labStorage.setItem(key, "dark");
    assert.equal(labStorage.getItem(key), "dark");

    labStorage.removeItem(key);
    assert.equal(labStorage.getItem(key), null);
  } finally {
    if (previous) {
      Object.defineProperty(globalThis, "localStorage", previous);
    } else {
      delete globalThis.localStorage;
    }
  }
});

test("STATUS and STAGES expose stable workbench invariants", () => {
  const allowedChips = new Set(["busy", "ok", "idle", "bad", "warn"]);
  for (const [key, entry] of Object.entries(STATUS)) {
    assert.ok(key.length > 0);
    assert.ok(Array.isArray(entry));
    assert.equal(entry.length, 2);
    assert.equal(typeof entry[0], "string");
    assert.ok(allowedChips.has(entry[1]), `Unexpected chip kind for ${key}: ${entry[1]}`);
  }
  assert.deepEqual(
    STAGES.map(([id]) => id),
    ["select", "rollout", "diagnose", "optimize", "filter", "gate"],
  );
  for (const [id, label] of STAGES) {
    assert.equal(label, id.toUpperCase());
  }
});
