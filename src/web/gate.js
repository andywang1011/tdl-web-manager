"use strict";

// 访问鉴权页逻辑：提交密码 -> 写入会话 Cookie -> 回跳原始目标。
(function () {
  var form = document.getElementById("gate-form");
  var input = document.getElementById("gate-password");
  var submit = document.getElementById("gate-submit");
  var errorEl = document.getElementById("gate-error");
  var hint = document.getElementById("gate-hint");

  // 仅接受以 / 开头且非 // 开头的相对路径，防开放重定向
  function safeNext(raw) {
    if (!raw || typeof raw !== "string") return "/";
    if (raw.charAt(0) !== "/" || raw.charAt(1) === "/") return "/";
    return raw;
  }
  var next = safeNext(new URLSearchParams(location.search).get("next"));

  function setBusy(busy) {
    submit.disabled = busy;
    input.disabled = busy;
    submit.textContent = busy ? "验证中..." : "进入工作台";
  }

  function showError(msg) {
    errorEl.textContent = msg || "";
  }

  form.addEventListener("submit", async function (e) {
    e.preventDefault();
    var password = input.value;
    if (!password) {
      showError("请输入访问密码");
      input.focus();
      return;
    }
    showError("");
    hint.textContent = "正在验证，请稍候...";
    setBusy(true);
    try {
      var res = await fetch("/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: password })
      });
      var data = await res.json().catch(function () { return {}; });
      if (res.ok && data.ok) {
        location.replace(next);
        return;
      }
      showError(data.error || "验证失败，请重试");
      input.value = "";
      input.focus();
    } catch (err) {
      showError("网络异常，请重试");
    } finally {
      hint.textContent = "本工作台受密码保护，请输入访问密码后继续。";
      setBusy(false);
    }
  });

  input.focus();
})();
