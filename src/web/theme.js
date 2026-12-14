/* 主题切换：从各页面内联脚本抽取，统一由 CSP script-src 'self' 加载 */
(function () {
  "use strict";
  var KEY = "tdl-theme";
  var mq = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  function storedTheme() {
    try {
      var v = window.localStorage.getItem(KEY);
      return v === "light" || v === "dark" ? v : null;
    } catch (e) { return null; }
  }

  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    var btn = document.getElementById("theme-toggle");
    if (!btn) return;
    var label = theme === "dark" ? "切换到浅色主题" : "切换到深色主题";
    btn.setAttribute("aria-label", label);
    btn.title = label;
    var sun = btn.querySelector(".theme-icon-sun");
    var moon = btn.querySelector(".theme-icon-moon");
    if (sun) sun.hidden = theme !== "dark";
    if (moon) moon.hidden = theme === "dark";
  }

  // 首屏尽早应用，避免主题闪烁
  applyTheme(storedTheme() || (mq && mq.matches ? "dark" : "light"));

  // 跟随系统主题（用户未手动选择时）
  if (mq) {
    var onSchemeChange = function (e) {
      if (!storedTheme()) applyTheme(e.matches ? "dark" : "light");
    };
    if (mq.addEventListener) mq.addEventListener("change", onSchemeChange);
    else if (mq.addListener) mq.addListener(onSchemeChange);
  }

  // 绑定切换按钮（登录页/鉴权页可能没有该按钮，容错跳过）
  document.addEventListener("DOMContentLoaded", function () {
    applyTheme(document.documentElement.dataset.theme === "dark" ? "dark" : "light");
    var btn = document.getElementById("theme-toggle");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
      applyTheme(next);
      try { window.localStorage.setItem(KEY, next); } catch (e) {}
    });
  });
})();
