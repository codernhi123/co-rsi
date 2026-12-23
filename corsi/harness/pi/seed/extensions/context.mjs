// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export default function (pi) {
  pi.on("before_agent_start", (event) => ({
    systemPrompt: event.systemPrompt + "\nCO-RSI Pi extension is active."
  }));
}
