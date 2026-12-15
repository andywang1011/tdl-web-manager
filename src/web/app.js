"use strict";

const $ = (id) => document.getElementById(id);

async function api(path, options) {
  const res = await fetch(path, options);
  // 访问鉴权会话过期：服务端返回 401，跳转到鉴权入口
  if (res.status === 401) {
    location.replace("/gate?next=" + encodeURIComponent(location.pathname));
    throw new Error("unauthorized");
  }
  return await res.json();
}

function fmt(obj) {
  return JSON.stringify(obj, null, 2);
}

function escapeHtml(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function escapeAttr(s) {
  return escapeHtml(s).replace(/"/g, "&quot;");
}

// ISO 8601 (2026-12-13T21:38:16+08:00) -> 2026-12-13 21:38
function formatTime(s) {
  if (!s) return "—";
  const m = String(s).match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/);
  return m ? m[1] + " " + m[2] : String(s);
}

// ---- 账号信息：显示在顶栏 auth-status（whoami 实时查询，不显示手机号）----
// 仅做展示层拆分：ID 段包进 .account-id，≤380px 由 CSS 隐藏；文本内容保持不变。
function renderAccount(d) {
  const el = $("auth-status");
  if (!d.authorized) {
    el.textContent = "会话已失效，请重新登录";
    return;
  }
  const name = [d.first_name, d.last_name].filter(Boolean).join(" ") || d.username || "";
  const bits = [
    name ? name : null,
    d.username ? "@" + d.username : null,
  ].filter(Boolean);
  el.textContent = bits.join(" · ") || "已登录";
  if (d.id) {
    const idSpan = document.createElement("span");
    idSpan.className = "account-id";
    idSpan.textContent = (bits.length ? " · " : "") + "ID: " + d.id;
    el.appendChild(idSpan);
  }
}

async function loadAccount() {
  try {
    const d = await api("/api/account");
    renderAccount(d);
    if (!d.authorized) location.replace("/login");
  } catch (err) {
    $("auth-status").textContent = "账号信息加载失败";
  }
}

// ---- 提交下载 ----
// 已上传成功的 JSON 文件名（供合并下载 -f 使用）
let uploadedFiles = [];

// 把 File 读为 base64（不含 data URL 前缀）
function readAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
    reader.onerror = () => reject(new Error("读取文件失败：" + file.name));
    reader.readAsDataURL(file);
  });
}

// 上传用户在文件框里选中的 JSON；返回服务端保存后的文件名列表
async function uploadJsonFiles(out) {
  const input = $("json-file");
  const files = Array.from(input.files || []);
  const saved = [];
  for (const file of files) {
    out.textContent = "正在上传 " + file.name + " ...";
    const data = await readAsBase64(file);
    const res = await api("/api/upload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: file.name, data }),
    });
    if (!res.ok) throw new Error(res.error || "上传失败：" + file.name);
    saved.push(res.file);
  }
  if (saved.length) {
    uploadedFiles = Array.from(new Set(uploadedFiles.concat(saved)));
    renderUploadedFiles();
  }
  // 清空文件框，避免重复上传
  input.value = "";
  return saved;
}

function renderUploadedFiles() {
  const el = $("uploaded-files");
  if (!uploadedFiles.length) {
    el.textContent = "未上传 JSON 文件。";
    return;
  }
  el.textContent = "已就绪：" + uploadedFiles.join("、");
}

function collectOptions() {
  const num = (id, fallback) => {
    const n = parseInt($(id).value, 10);
    return Number.isFinite(n) ? n : fallback;
  };
  return {
    threads: num("opt-threads", 8),
    limit: num("opt-limit", 2),
    skip_same: $("opt-skip-same").checked,
    desc: $("opt-desc").checked,
    group: $("opt-group").checked,
    takeout: $("opt-takeout").checked,
    files: uploadedFiles.slice(),
  };
}

async function submitDownload() {
  const out = $("download-output");
  const urls = $("urls").value
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);
  try {
    // 先上传新选中的 JSON 文件
    await uploadJsonFiles(out);
    const options = collectOptions();
    if (!urls.length && !options.files.length) {
      out.textContent = "请填写至少一个链接，或上传一个 JSON 文件。";
      return;
    }
    out.textContent = "正在提交任务...";
    const data = await api("/api/download", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ urls, options }),
    });
    out.textContent = fmt(data);
    // 提交成功后清空已用过的文件清单与链接框
    uploadedFiles = [];
    renderUploadedFiles();
    $("urls").value = "";
    await refreshTasks();
  } catch (err) {
    out.textContent = "请求失败：" + err;
  }
}

$("btn-download").addEventListener("click", submitDownload);

// ---- 任务列表 ----
const STATUS_LABELS = {
  pending: "等待中",
  running: "下载中",
  success: "已完成",
  failed: "失败",
  interrupted: "已中断",
};

function statusCell(task) {
  const status = task.status;
  const raw = String(status == null ? "" : status);
  const known = Object.prototype.hasOwnProperty.call(STATUS_LABELS, raw);
  const label = known ? STATUS_LABELS[raw] : raw;
  const cls = /^[a-z]+$/.test(raw) ? raw : "pending";
  let html =
    '<span class="status-badge status-' + escapeAttr(cls) + '">' +
    escapeHtml(label || "—") +
    "</span>";
  // 失败任务附带简短错误码（如 CHAT_ID_INVALID），完整错误仍在详情日志中
  if (raw === "failed" && task.error_code) {
    html += '<span class="status-error-code" title="' +
      escapeAttr(String(task.error_code)) + '">' +
      escapeHtml(String(task.error_code)) + "</span>";
  }
  return html;
}

// 把后端 progress 渲染成进度条 + 速度/剩余时间摘要
function progressCell(task) {
  const p = task.progress || {};
  const items = Object.values(p.items || {});
  if (!items.length) {
    return '<span class="muted">—</span>';
  }
  const avg = items.reduce((s, f) => s + (Number(f.percent) || 0), 0) / items.length;
  const pct = Math.max(0, Math.min(100, avg));
  const active = items.filter((f) => !f.done);
  const shown = active.length ? active : items;
  const speeds = shown.map((f) => f.speed).filter(Boolean);
  const speed = speeds.length ? speeds[speeds.length - 1] : "";
  const etas = shown.map((f) => f.eta).filter(Boolean);
  const eta = etas.length ? etas[etas.length - 1] : "";
  const doneCount = items.filter((f) => f.done).length;
  const meta = [
    speed ? speed : "",
    eta ? "剩余 " + eta : "",
    items.length > 1 ? doneCount + "/" + items.length + " 完成" : "",
  ].filter(Boolean).join(" · ");
  return (
    '<div class="progress-cell" title="' + escapeAttr(meta || pct.toFixed(1) + "%") + '">' +
    '<div class="progress-track"><div class="progress-fill" style="width:' + pct.toFixed(1) + '%"></div></div>' +
    '<div class="progress-meta">' + pct.toFixed(1) + "%" + (meta ? " · " + meta : "") + "</div>" +
    "</div>"
  );
}

async function refreshTasks() {
  const tbody = $("tasks-body");
  try {
    const data = await api("/api/tasks");
    const tasks = data.tasks || [];
    if (!tasks.length) {
      tbody.innerHTML = '<tr><td colspan="6">尚无任务。</td></tr>';
      return;
    }
    tbody.innerHTML = tasks
      .map((t) => {
        const id = t.id == null ? "" : String(t.id);
        const shortId = id.slice(0, 8);
        const urls = (t.urls || []).map((u) => escapeHtml(String(u))).join("<br>");
        const fullUrls = (t.urls || []).join("\n");
        return (
          "<tr>" +
          '<td class="mono" data-label="任务 ID">' +
          '<button class="link-btn" data-id="' + escapeAttr(id) +
          '" aria-label="查看任务详情 ' + escapeAttr(id) +
          '" aria-expanded="' + (currentDetailId === id ? "true" : "false") +
          '" aria-controls="task-detail">' + escapeHtml(shortId) + "</button>" +
          "</td>" +
          '<td data-label="状态">' + statusCell(t) + "</td>" +
          '<td data-label="进度">' + progressCell(t) + "</td>" +
          '<td class="mono" data-label="链接" title="' + escapeAttr(fullUrls) +
          '"><span class="task-url">' + urls + "</span></td>" +
          '<td class="mono" data-label="创建时间" title="' + escapeAttr(t.created_at || "") +
          '">' + formatTime(t.created_at) + "</td>" +
          '<td data-label="操作">' +
          '<button class="link-btn" data-del="' + escapeAttr(id) +
          '" aria-label="删除任务 ' + escapeAttr(id) + '">删除</button>' +
          "</td>" +
          "</tr>"
        );
      })
      .join("");

    tbody.querySelectorAll("button[data-id]").forEach((btn) => {
      btn.addEventListener("click", () => showTaskDetail(btn.dataset.id));
    });
    tbody.querySelectorAll("button[data-del]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api("/api/tasks/" + btn.dataset.del, { method: "DELETE" });
        if (currentDetailId === btn.dataset.del) closeTaskDetail();
        await refreshTasks();
      });
    });
  } catch (err) {
    tbody.innerHTML = '<tr><td colspan="6">请求失败：' + escapeHtml(String(err)) + "</td></tr>";
  }
}

// ---- 任务详情（自动刷新 + 收起）----
let currentDetailId = null;
let detailTimer = null;

// 同步任务 ID 按钮的展开状态，保证 aria-expanded 与当前详情一致
function syncDetailButtons() {
  document.querySelectorAll("#tasks-body button[data-id]").forEach((b) => {
    b.setAttribute("aria-expanded", String(currentDetailId === b.dataset.id));
  });
}

function renderDetailBody(data) {
  const items = Object.values((data.progress || {}).items || {});
  let progressHtml = "";
  if (items.length) {
    const rows = items
      .map((f) => {
        const pct = Number(f.percent) || 0;
        const bits = [f.size, f.speed, f.eta ? "剩余 " + f.eta : null, f.done ? "完成" : null]
          .filter(Boolean).join(" · ");
        // 优先显示真实文件名，下面用小字标注消息标识；无真实文件名时只显示 name
        const nameCell = f.file_name
          ? '<div class="detail-filename">' + escapeHtml(f.file_name) + "</div>" +
            '<div class="detail-msgid">' + escapeHtml(f.name) + "</div>"
          : escapeHtml(f.name);
        return (
          "<tr><td>" + nameCell + "</td>" +
          '<td class="progress-inline"><div class="progress-track"><div class="progress-fill" style="width:' + pct + '%"></div></div></td>' +
          "<td>" + pct.toFixed(1) + "%</td>" +
          "<td>" + escapeHtml(bits) + "</td></tr>"
        );
      })
      .join("");
    progressHtml =
      '<table class="progress-table"><thead><tr><th>文件</th><th>进度</th><th>百分比</th><th>详情</th></tr></thead>' +
      "<tbody>" + rows + "</tbody></table>";
  }
  const header = {
    status: data.status,
    error: data.error,
    created_at: data.created_at,
    started_at: data.started_at,
    finished_at: data.finished_at,
  };
  const clean = (data.log || [])
    .map((l) => l.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, ""))
    .filter((l) => {
      const s = l.trim();
      return s && !/^\[[#. ]+\]/.test(s) && !/^CPU:/.test(s);
    });
  return (
    progressHtml +
    "<pre>" + escapeHtml(fmt(header) + "\n\n--- 日志（已过滤进度刷新行）---\n" + clean.slice(-60).join("\n")) + "</pre>"
  );
}

async function refreshTaskDetail() {
  const id = currentDetailId;
  if (!id) return;
  const content = $("detail-content");
  if (!content) return;
  try {
    const data = await api("/api/tasks/" + id);
    if (currentDetailId !== id) return; // 期间已收起或切换任务
    content.innerHTML = renderDetailBody(data);
  } catch (err) {
    if (currentDetailId === id) {
      content.innerHTML = "<pre>请求失败：" + escapeHtml(String(err)) + "</pre>";
    }
  }
}

function closeTaskDetail() {
  currentDetailId = null;
  if (detailTimer) {
    clearInterval(detailTimer);
    detailTimer = null;
  }
  syncDetailButtons();
  const box = $("task-detail");
  if (box) box.innerHTML = "";
}

async function showTaskDetail(id) {
  // 点击同一个任务 ID 时切换收起/展开
  if (currentDetailId === id) {
    closeTaskDetail();
    return;
  }
  const box = $("task-detail");
  currentDetailId = id;
  if (detailTimer) {
    clearInterval(detailTimer);
    detailTimer = null;
  }
  syncDetailButtons();
  box.innerHTML =
    '<div class="detail-head"><h3>任务详情 ' + escapeHtml(id.slice(0, 8)) + '</h3>' +
    '<button class="link-btn" id="btn-detail-close">收起</button></div>' +
    '<div id="detail-content"><pre>加载中...</pre></div>';
  $("btn-detail-close").addEventListener("click", closeTaskDetail);
  await refreshTaskDetail();
  // await 期间用户可能已收起或切换任务：校验后再建定时器，避免孤儿定时器
  if (currentDetailId !== id) return;
  // 详情独立定时刷新，使运行中的进度自动更新
  detailTimer = setInterval(refreshTaskDetail, 3000);
}

$("btn-tasks").addEventListener("click", refreshTasks);

$("auto-refresh").addEventListener("change", (e) => {
  if (window._timer) {
    clearInterval(window._timer);
    window._timer = null;
  }
  if (e.target.checked) {
    window._timer = setInterval(refreshTasks, 5000);
  }
});

// ---- 退出访问验证：清除会话后回到鉴权入口 ----
$("btn-logout").addEventListener("click", async () => {
  try {
    await fetch("/auth/logout", { method: "POST" });
  } catch (err) {
    // 即使请求失败也跳转，由鉴权入口重新判定
  }
  location.replace("/gate");
});

// ---- 初始化：先做登录守卫，通过后再加载任务页 ----
(async function init() {
  const ok = await guardAuth();
  if (!ok) return;
  loadAccount();
  if ($("auto-refresh").checked) {
    window._timer = setInterval(refreshTasks, 5000);
  }
  refreshTasks();
})();
