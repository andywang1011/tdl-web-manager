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
    // 加时间戳避免缓存，verify=1 触发调用 tdl chat ls --filter false
    const res = await fetch("/api/status?verify=1&_=" + Date.now());
    // 访问鉴权会话过期（401）优先跳鉴权入口，而非 Telegram 登录页
    if (res.status === 401) {
      location.replace("/gate?next=" + encodeURIComponent(location.pathname));
      return false;
    }
    const data = await res.json();
    if (data.authorized === true) {
      setStatus("正在加载账号信息...");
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
