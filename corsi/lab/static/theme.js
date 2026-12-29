// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
(() => {
  const key = "rsiLabTheme";
  const root = document.documentElement;
  try {
    root.dataset.theme = localStorage.getItem(key) === "light" ? "light" : "dark";
  } catch {
    root.dataset.theme = "dark";
  }

  document.addEventListener("DOMContentLoaded", () => {
    const button = document.getElementById("themeToggle");
    if (!button) return;
    function updateButton() {
      const light = root.dataset.theme === "light";
      const action = light ? "切换至暗色主题" : "切换至亮色主题";
      button.title = action;
      button.setAttribute("aria-label", action);
      button.firstElementChild.textContent = light ? "☾" : "☀";
      button.lastElementChild.textContent = light ? "暗色" : "亮色";
    }
    updateButton();
    window.addEventListener("rsi-lab-ready", updateButton);
    button.addEventListener("click", () => {
      root.dataset.theme = root.dataset.theme === "light" ? "dark" : "light";
      updateButton();
      // Native clicks may flush microtasks between listeners. Refresh after the DOM change.
      window.rsiAgent?.refreshTheme?.();
      try {
        localStorage.setItem(key, root.dataset.theme);
      } catch {
        // The active theme still works if the host disallows storage.
      }
    });
  });
})();
