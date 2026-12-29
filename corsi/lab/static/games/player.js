/* The component receives JSON only; all executable code comes from trusted assets. */
(() => {
  let port = null;
  let mounted = false;
  let failed = false;
  const game = document.documentElement.dataset.game;
  // Descriptive labels for reviewed legacy policies, keyed by immutable source
  // identity. New replay metadata takes precedence; role IDs are never renamed.
  const policyNames = {
    d489e259f95450e741a185df3975b8f73979c562e2062ecc9a40d05ee12bae8d: "加速抢星规则状态机",
    e142abdddcfe2a4ff26b91fe8c925e26b0b1512429d194ee4c2722c0f1513dbd: "DAgger 多头神经网络",
    "7f32671a02eb32440d1845dbbbb527bf0409a896a6800ca545c5c696f730cb42": "时空风险束搜索",
    "5009ffa4b8f12a8597c51d0f9f7f3f15e3c3a9b1327287ff411fbef114ca87e1": "期望收益风险规划",
  };
  const report = (message) => {
    failed = true;
    if (port) port.postMessage({ type: "error", message });
    let error = document.getElementById("component-error");
    if (!error) {
      error = document.createElement("p");
      error.id = "component-error";
      error.setAttribute("role", "alert");
      document.body.prepend(error);
    }
    error.textContent = message;
  };
  window.addEventListener("error", (event) => report(`播放器绘制失败：${event.message || "资源未能加载"}`));
  window.addEventListener("message", (event) => {
    if (event.source !== window.parent || event.data?.type !== "corsi-game-connect" || port || event.ports.length !== 1)
      return;
    port = event.ports[0];
    port.onmessage = ({ data }) => {
      if (mounted || data?.type !== "replay") return;
      if (data.game_id !== game || !data.replay || typeof data.replay !== "object") {
        report("回放数据与播放器不匹配");
        return;
      }
      mounted = true;
      const labels = { ...data.replay.player_labels };
      for (const player of data.replay.roster || data.replay.record?.config?.players || []) {
        const name = player.display_name || labels[player.id] || policyNames[player.source_sha256];
        if (typeof name === "string" && name.trim()) labels[player.id] = name.trim().slice(0, 80);
      }
      data.replay.player_labels = labels;
      document.getElementById("data").textContent = JSON.stringify(data.replay);
      // Classic external scripts work in an opaque-origin sandbox without
      // executing API-provided HTML or depending on inline-script permission.
      const script = document.createElement("script");
      script.src = `${game}.js`;
      script.onload = () => {
        if (!failed) port.postMessage({ type: "ready" });
      };
      script.onerror = () => report("播放器代码加载失败，请刷新插件页面");
      document.body.append(script);
    };
    port.start();
    port.postMessage({ type: "connected" });
  });
})();
