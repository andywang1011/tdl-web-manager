"use strict";

const $ = (id) => document.getElementById(id);

let currentMode = "qr";
let pollTimer = null;
let lastWaiting = null;
let succeeded = false;
let stopping = Promise.resolve();  // 串行化 stop 与 start，避免竞态

const PROMPTS = {
  phone: {
    title: "输入手机号",
    hint: "请输入带国家区号的手机号，例如 +8613800138000。",
    placeholder: "+8613800138000",
  },
  code: {
    title: "输入验证码",
    hint: "Telegram 会向你的账号发送登录验证码，填入后提交。",
    placeholder: "验证码",
  },
  password: {
    title: "输入两步验证密码",
    hint: "若账号启用了两步验证（2FA），请填入密码。",
    placeholder: "2FA 密码",
  },
  none: {
    title: "等待登录",
    hint: "请在设备上完成授权，页面会自动跳转。",
    placeholder: "暂不需要输入",
  },
};

function resetLoginUI() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  lastWaiting = null;
  succeeded = false;
  $("btn-start").disabled = false;
  $("btn-submit-input").disabled = true;
  $("qr-output").textContent = "启动二维码登录后自动显示。";
  $("login-output").textContent = "尚未启动登录。";
  $("login-input").value = "";
  $("input-title").textContent = "输入";
  $("input-hint").textContent = "按提示填写后提交。";
}

async function stopLogin() {
  stopping = stopping.then(async () => {
    try {
      await api("/api/login/stop", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
    } catch (err) {
      // 停止失败不阻断切换；后端 start_login 本身也会替换旧进程
    }
    resetLoginUI();
  });
  return stopping;
}

function setMode(mode) {
  if (mode !== currentMode) {
    // 切换登录方式前先停掉旧进程，避免 "login already running"
    stopLogin();
    $("auth-status").textContent = "已切换登录方式，请重新启动登录。";
  }
  currentMode = mode;
  $("mode-qr").className = mode === "qr" ? "primary" : "secondary";
  $("mode-code").className = mode === "code" ? "primary" : "secondary";
  $("mode-hint").textContent =
    mode === "qr"
      ? "二维码登录：用 Telegram App 扫描下方二维码完成授权。"
      : "手机号登录：依次输入手机号、验证码（及两步验证密码）。";
  $("qr-section").style.display = mode === "qr" ? "" : "none";
  $("input-section").style.display = mode === "code" ? "" : "none";
}

$("mode-qr").addEventListener("click", () => setMode("qr"));
$("mode-code").addEventListener("click", () => setMode("code"));

async function api(path, options) {
  const res = await fetch(path, options);
  return await res.json();
}

async function startLogin() {
  // 等待切换方式触发的 stop 完成，避免旧 stop 清掉刚启动的状态
  await stopping;
  $("btn-start").disabled = true;
  try {
    const data = await api("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode: currentMode }),
    });
    if (!data.ok) {
      $("auth-status").textContent = "启动失败：" + data.message;
      $("btn-start").disabled = false;
      return;
    }
    $("auth-status").textContent = "登录已启动，请按提示操作。";
    $("qr-output").textContent = "正在等待二维码...";
    $("login-output").textContent = "";
    lastWaiting = null;
    startPolling();
  } catch (err) {
    $("auth-status").textContent = "启动失败：" + err;
    $("btn-start").disabled = false;
  }
}

$("btn-start").addEventListener("click", startLogin);

function applyPrompt(waiting) {
  if (waiting === lastWaiting) return;
  lastWaiting = waiting;
  const cfg = PROMPTS[waiting] || PROMPTS.none;
  $("input-title").textContent = cfg.title;
  $("input-hint").textContent = cfg.hint;
  $("login-input").placeholder = cfg.placeholder;
  $("btn-submit-input").disabled = !waiting;
  if (waiting) $("login-input").focus();
}

async function submitInput() {
  const text = $("login-input").value.trim();
  if (!text) {
    $("auth-status").textContent = "请先输入内容。";
    return;
  }
  try {
    const data = await api("/api/login/input", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ input: text }),
    });
    if (data.ok) {
      $("login-input").value = "";
      $("auth-status").textContent = "已提交，等待下一步...";
    } else {
      $("auth-status").textContent = "提交失败：" + data.message;
    }
  } catch (err) {
    $("auth-status").textContent = "提交失败：" + err;
  }
}

$("btn-submit-input").addEventListener("click", submitInput);
$("login-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") submitInput();
});

function finishSuccess() {
  if (succeeded) return;
  succeeded = true;
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  $("auth-status").textContent = "登录成功（进程退出码 0），正在跳转...";
  location.replace("/tasks");
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  succeeded = false;

  // 只轮询登录进度（二维码/输入提示/日志），登录成功与否由后端退出码判定，
  // 登录态后续统一由 /api/account（whoami）校验。
  pollTimer = setInterval(async () => {
    try {
      const p = await api("/api/login/prompt");
      applyPrompt(p.waiting);

      // 退出码 0 = tdl login 进程正常结束 = 登录成功
      if (p.exit_code === 0) {
        finishSuccess();
        return;
      }
      // 进程已结束但退出码非 0 = 登录失败
      if (p.exited && p.exit_code !== null && p.exit_code !== 0) {
        if (pollTimer) {
          clearInterval(pollTimer);
          pollTimer = null;
        }
        $("auth-status").textContent =
          "登录失败（进程退出码 " + p.exit_code + "），请查看日志或重试。";
        $("btn-start").disabled = false;
        return;
      }

      if (currentMode === "qr") {
        const q = await api("/api/login/qr");
        if (q.qr && q.qr.length) {
          const box = $("qr-output");
          const next = q.qr.join("\n");
          // 轮询期间内容未变则不写 DOM；变化时保留用户手动滚动的位置
          if (box.textContent !== next) {
            const left = box.scrollLeft;
            const top = box.scrollTop;
            box.textContent = next;
            box.scrollLeft = left;
            box.scrollTop = top;
          }
        }
      }
      const out = await api("/api/login/output");
      $("login-output").textContent = (out.lines || []).join("\n");
    } catch (err) {
      // 轮询期间忽略瞬时网络错误
    }
  }, 1500);
}

// 页面加载：若已登录则直接进任务页，否则停留登录页
(async function init() {
  setMode("qr");
  $("btn-submit-input").disabled = true;
  try {
    const d = await api("/api/account?_=" + Date.now());
    if (d.authorized === true) {
      $("auth-status").textContent = "已登录，正在跳转到任务管理...";
      location.replace("/tasks");
      return;
    }
    $("auth-status").textContent = "未登录，请选择登录方式。";
  } catch (err) {
    $("auth-status").textContent = "状态校验失败，请重新刷新页面。";
  }
})();
