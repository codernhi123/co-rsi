// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
// Standalone uses native fetch. This is the same page as the WorkSwarm plugin.
((window, document) => {
  async function connect(retry = false) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 10000);
    let response;
    let meta;
    try {
      response = await window.fetch("/api/meta", { signal: controller.signal });
      if (!retry || response.status < 500) meta = await response.json();
    } catch (error) {
      if (controller.signal.aborted) throw new Error("连接 Lab 服务超时，请检查服务是否在运行。");
      if (!retry || error.name !== "TypeError") {
        throw new Error("无法读取 Lab 服务信息，请检查服务是否在运行。");
      }
    } finally {
      clearTimeout(timeout);
    }
    if (!meta && retry) {
      // A restart can briefly interrupt the read-only metadata request.
      await new Promise((resolve) => setTimeout(resolve, 400));
      return connect();
    }
    if (!response.ok || !meta?.success) throw new Error(meta?.error || "Lab 服务不可用");
    window.rsiLabHost.capabilities = meta.capabilities;
    window.rsiLabHost.frontendRoot = meta.frontend_root;
    window.rsiLabHost.registeredWorkspaces = Array.isArray(meta.registered_workspaces)
      ? meta.registered_workspaces
      : [];
    const node = document.getElementById("hostState");
    if (node) {
      node.textContent = "Lab 服务就绪";
      node.className = "chip ok";
    }
    return meta;
  }
  window.rsiLabHost = {
    connect,
    defaultRoot: async () => (await connect(true)).default_root,
    isReady: () => true,
    runtime: "standalone",
  };
})(window, document);
