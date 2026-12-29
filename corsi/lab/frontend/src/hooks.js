// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Shared dispatch registry enabling clean ESM module boundaries and test overrides
// without circular-import failures or production global namespace pollution.

export const hooks = {};

export function registerHooks(entries) {
  Object.assign(hooks, entries);
}
