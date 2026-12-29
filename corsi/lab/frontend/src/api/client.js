// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// HTTP/RPC transport wrapper bound to the current workspace root.

import { hooks, registerHooks } from "../hooks.js";
import { state } from "../state/store.js";

export function withRoot(params) {
  return { root: state.root, ...params };
}

export async function api(path, options) {
  const response = await fetch(path, options);
  let payload;
  try {
    payload = await response.json();
  } catch (cause) {
    const message = response.ok ? "无法解析 API 响应" : `HTTP ${response.status}`;
    throw new Error(message, { cause });
  }
  if (!response.ok || payload.success === false) {
    const error = new Error(payload.error || `HTTP ${response.status}`);
    error.code = payload.code;
    throw error;
  }
  return payload;
}

export function post(path, body) {
  return hooks.api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

registerHooks({ api, post });
