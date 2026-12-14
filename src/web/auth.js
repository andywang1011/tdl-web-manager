"use strict";

// 公共登录守卫：进入页面时在线校验 Telegram 授权状态。
// 未授权 -> 跳转登录页；已授权 -> 继续执行页面自身初始化。
async function guardAuth() {
  const status = document.getElementById("auth-status");
  const setStatus = (msg) => {
    if (status) status.textContent = msg;
  };
  setStatus("正在校验登录状态...");
  try {
    // 统一用 whoami 校验（/api/account）：一次调用既判定会话有效性又拿账号信息
    const res = await fetch("/api/account?_=" + Date.now());
    // 访问鉴权会话过期（401）优先跳鉴权入口，而非 Telegram 登录页
    if (res.status === 401) {
      location.replace("/gate?next=" + encodeURIComponent(location.pathname));
      return false;
    }
    const data = await res.json();
    if (data.authorized === true) {
      setStatus("已登录");
      return true;
    }
    setStatus("未登录，正在跳转到登录页...");
    // 未授权（含 verify 失败/超时）统一跳登录页
    location.replace("/login");
    return false;
  } catch (err) {
    setStatus("校验失败，正在跳转到登录页...");
    location.replace("/login");
    return false;
  }
}
