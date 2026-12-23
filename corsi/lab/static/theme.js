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
    function updateButton() {
      button.setAttribute("aria-pressed", String(root.dataset.theme === "light"));
    }
    updateButton();
    button.addEventListener("click", () => {
      root.dataset.theme = root.dataset.theme === "light" ? "dark" : "light";
      updateButton();
      try {
        localStorage.setItem(key, root.dataset.theme);
      } catch {
        // The active theme still works if the host disallows storage.
      }
    });
  });
})();
