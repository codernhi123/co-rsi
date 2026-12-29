// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Entry point for the standalone RSI Lab environment configuration view.

import { mount } from "./render.js";

export { mount };

if (typeof window !== "undefined") {
  window.rsiModelSettings = { mount };
}
