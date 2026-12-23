// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Standalone uses native fetch. This is the same page as the WorkSwarm plugin.
(function (window, document) {
  "use strict";
  async function connect() {
    const response = await window.fetch("/api/meta");
    const meta = await response.json();
    if (!response.ok || !meta.success) throw new Error(meta.error || "Lab 服务不可用");
    window.rsiLabHost.capabilities = meta.capabilities;
    const node = document.getElementById("hostState");
    if (node) { node.textContent = "Lab 服务就绪"; node.className = "chip ok"; }
    return meta;
  }
  window.rsiLabHost = {
    connect,
    defaultRoot: async () => (await connect()).default_root,
    isReady: () => true,
    runtime: "standalone",
  };
})(window, document);
