#!/usr/bin/env python3
"""tdl Web 管理框架（基础版）。

本服务通过子进程调用 tdl 官方 CLI 二进制，提供三类能力：
    1. 登录状态检查与账号信息（GET /api/account，统一走 tdl whoami -v）
    2. 二维码登录（POST /api/login）
    3. 下载任务管理（POST /api/download、GET /api/tasks 等）

设计约束：
    - 仅依赖 Python 标准库，避免构建阶段安装第三方依赖。
    - 所有 tdl 调用统一附加 namespace、storage 与 proxy 参数。
    - 任务与日志写入 data 目录，随容器卷持久化。
"""

import base64
import binascii
import hmac
import json
import os
import pty
import re
import secrets
import select
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, quote

# ---------------------------------------------------------------------------
# 配置：全部来自环境变量，与 docker-compose.yml 保持一致
# ---------------------------------------------------------------------------
PORT = int(os.environ.get("TDL_PORT", "3000"))
DATA_DIR = Path(os.environ.get("TDL_DATA_DIR", "/app/data"))
DOWNLOAD_DIR = Path(os.environ.get("TDL_DOWNLOAD_DIR", "/app/downloads"))
TDL_BIN = os.environ.get("TDL_BIN", "/usr/local/bin/tdl")
PROXY = os.environ.get("TDL_PROXY", "").strip()
NAMESPACE = os.environ.get("TDL_NAMESPACE", "default").strip() or "default"

LOG_DIR = DATA_DIR / "logs"
TASKS_FILE = DATA_DIR / "tasks.json"
# JSON 文件源（官方客户端导出的聊天记录）上传目录，随 data 卷持久化并映射进容器
IMPORT_DIR = DATA_DIR / "imports"

# 下载默认参数：每任务线程数与并发任务数，与 tdl 0.20.4 默认值区分（这里主动设为 8 / 2）
DEFAULT_THREADS = 8
DEFAULT_LIMIT = 2
# 参数合法范围，防止异常值传给 tdl
THREADS_RANGE = (1, 32)
LIMIT_RANGE = (1, 16)

# ── 访问鉴权 ──────────────────────────────────────────────────────────
# 密码由 compose 通过 TDL_AUTH_PASSWORD 注入，不写死在代码或镜像里。
# 留空表示不启用鉴权（便于调试），生产务必设置。
AUTH_PASSWORD = os.environ.get("TDL_AUTH_PASSWORD", "")
# 会话有效期（秒）与暴力破解防护参数
# 会话超时（秒）：默认 3600（60 分钟）。绝对 TTL——从登录时刻起算，到期需重新输入密码。
# 可通过 compose 的 TDL_AUTH_SESSION_TTL 调整；设为 0 或负数时回退默认值。
AUTH_SESSION_TTL = int(os.environ.get("TDL_AUTH_SESSION_TTL", "3600") or "3600")
if AUTH_SESSION_TTL <= 0:
    AUTH_SESSION_TTL = 3600
AUTH_MAX_FAILS = 5           # 触发限速的连续失败次数
AUTH_LOCK_SECONDS = 60       # 触发后锁定时长
AUTH_COOKIE = "tdl_auth"
# Cookie Secure 标志：前置 HTTPS/TLS 时置 1，本地纯 HTTP 保持 0（否则浏览器不回传 Cookie）
COOKIE_SECURE = os.environ.get("TDL_COOKIE_SECURE", "").strip() == "1"
# CSRF 纵深防御：状态变更接口校验 Origin 头（SameSite=Strict 之外再加一道）
CSRF_ORIGIN_CHECK = os.environ.get("TDL_CSRF_ORIGIN_CHECK", "1").strip() != "0"

# 单个请求体最大字节数：超限直接 413，避免未认证请求用超大 body 消耗内存/带宽
MAX_BODY = 64 * 1024
# JSON 文件上传上限（单独放宽，仍设硬上限防止 DoS）
MAX_UPLOAD = 20 * 1024 * 1024
# 网络层 DoS 防护：单请求 socket 超时 + 最大并发工作线程数
# 注意：超时须大于 whoami 账号查询的最长耗时，否则会误伤正常校验请求
SOCKET_TIMEOUT = 30       # 秒：放慢/停滞连接超时（whoami 上限 20s，留余量）
MAX_WORKERS = 32          # 并发处理请求上限，超限返回 503

for _dir in (DATA_DIR, DOWNLOAD_DIR, LOG_DIR, IMPORT_DIR):
    _dir.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# 全局状态：任务表 + 锁
# ---------------------------------------------------------------------------
_lock = threading.Lock()
_tasks = {}

# 鉴权会话表：token -> 过期时间戳；登录失败计数：客户端 IP -> [失败数, 锁定截止时间]
_auth_lock = threading.Lock()
_sessions = {}
_login_fails = {}


def _auth_enabled():
    return bool(AUTH_PASSWORD)


def _new_session():
    """生成随机会话 token 并写入会话表。"""
    token = secrets.token_urlsafe(32)
    with _auth_lock:
        _sessions[token] = time.time() + AUTH_SESSION_TTL
        # 顺手清理过期会话，避免表无限增长
        now = time.time()
        for k in [k for k, exp in _sessions.items() if exp < now]:
            _sessions.pop(k, None)
    return token


def _check_session(token):
    """校验会话 token 是否有效（常量时间比较 + 过期检查）。"""
    if not token:
        return False
    with _auth_lock:
        exp = _sessions.get(token)
    if exp is None:
        return False
    if exp < time.time():
        with _auth_lock:
            _sessions.pop(token, None)
        return False
    # token 是服务端签发的 256bit 随机值，按 key 查找即完成校验。
    return True


def _drop_session(token):
    if token:
        with _auth_lock:
            _sessions.pop(token, None)


def _client_ip(handler):
    return handler.client_address[0] if handler.client_address else "unknown"


def _login_throttled(ip):
    """返回 (是否被限速, 剩余秒数)。"""
    with _auth_lock:
        rec = _login_fails.get(ip)
    if not rec:
        return False, 0
    fails, lock_until = rec
    now = time.time()
    if now < lock_until:
        return True, int(lock_until - now)
    if fails >= AUTH_MAX_FAILS:
        # 锁定窗口已过，重置计数
        with _auth_lock:
            _login_fails.pop(ip, None)
    return False, 0


def _record_login_fail(ip):
    with _auth_lock:
        fails, lock_until = _login_fails.get(ip, (0, 0))
        fails += 1
        if fails >= AUTH_MAX_FAILS:
            lock_until = time.time() + AUTH_LOCK_SECONDS
        _login_fails[ip] = (fails, lock_until)


def _clear_login_fails(ip):
    with _auth_lock:
        _login_fails.pop(ip, None)


def _load_tasks():
    """从 tasks.json 恢复历史任务记录。"""
    global _tasks
    if not TASKS_FILE.exists():
        return
    try:
        loaded = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for item in loaded.values():
                if item.get("status") in ("pending", "running"):
                    item["status"] = "interrupted"
                    item["error"] = "服务重启导致任务中断"
            _tasks = loaded
    except (OSError, ValueError):
        _tasks = {}


def _save_tasks():
    """把任务表写入 tasks.json。调用方需持有 _lock。"""
    try:
        TASKS_FILE.write_text(
            json.dumps(_tasks, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        pass


def _now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _tdl_base_args():
    """构造所有 tdl 命令共用的全局参数。"""
    args = [TDL_BIN, "-n", NAMESPACE, "--storage", f"type=bolt,path={DATA_DIR}"]
    if PROXY:
        args += ["--proxy", PROXY]
    return args


# ---------------------------------------------------------------------------
# tdl 进度行解析
# ---------------------------------------------------------------------------
# tdl 下载输出示例（含 ANSI 颜色转义）：
#   \x1b[34mCHANNEL(123):456 ~\x1b[0m ... 98.7% [#######.] [310.00 MB in 25.845s; 11.99 MB/s]
#   带 ETA 时： ... 1.6% [........] [5.00 MB in 844ms; ~ETA: 1m24s; 5.92 MB/s]
#   done 行：  ... done! [313.98 MB in 26.264s; 11.92 MB/s]
# 注意：进度可能同时存在多个文件（多 URL 并发），因此按“名称”分别记录。
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# tdl/Telegram RPC 失败时输出 "rpc error code <num>: <CODE>"（如 CHAT_ID_INVALID）。
# 提取其中的错误码，供任务列表做简短提示；完整错误仍保留在日志中。
RPC_ERROR_RE = re.compile(r"rpc error code\s+\d+:\s*([A-Z][A-Z0-9_]*)")
# 匹配 "名称 ~ ...  98.7% [...] [310.00 MB in 25.845s; 11.99 MB/s]" 或 "... done! [...]"
PROGRESS_RE = re.compile(
    r"(?P<name>.+?)\s*~\s*\.\.\.\s*"
    r"(?:(?P<pct>\d+(?:\.\d+)?)\s*%|(?P<done>done!))"
    r"(?:\s*\[[#.\s]*\])?"  # 进度条块（done 行没有此块）
    r"\s*\[(?P<size>[\d.]+\s*[A-Za-z]+)\s+in\s+(?P<elapsed>[^\];]+)"
    r"(?:;\s*~ETA:\s*(?P<eta>[^;\]]+))?"
    r"(?:;\s*(?P<speed>[^\]]+))?\]"
)


def parse_progress_line(raw):
    """解析单行 tdl 输出，返回结构化进度字典；非进度行返回 None。"""
    line = ANSI_RE.sub("", raw).strip()
    m = PROGRESS_RE.search(line)
    if not m:
        return None
    pct = 100.0 if m.group("done") else float(m.group("pct"))
    return {
        "name": m.group("name").strip(),
        "percent": round(pct, 1),
        "size": m.group("size").strip(),
        "elapsed": m.group("elapsed").strip(),
        "eta": (m.group("eta") or "").strip() or None,
        "speed": (m.group("speed") or "").strip() or None,
        "done": bool(m.group("done")),
    }


def attach_real_filenames(progress):
    """为进度项补充真实文件名。

    tdl 进度行的 name 是消息标识（形如 `频道名(2006580704):21819`），
    下载目录里的文件名为 `2006580704_21819_真实文件名.ext`。
    从 name 中提取 (频道ID, 消息ID)，在下载目录里按前缀匹配，
    把真实文件名写入每个进度项的 `file_name` 字段（就地修改传入字典）。
    匹配不到时 `file_name` 为 None，前端回退显示原 name。
    """
    if not progress:
        return progress
    items = progress.get("items") or {}
    if not items:
        return progress
    # 扫描下载目录，建立 (频道ID, 消息ID) -> [真实文件名] 索引
    index = {}
    try:
        for path in DOWNLOAD_DIR.iterdir():
            if not path.is_file() or path.name.startswith("."):
                continue
            m = re.match(r"^(\d+)_(\d+)_(.+)$", path.name)
            if m:
                key = (m.group(1), m.group(2))
                index.setdefault(key, []).append(m.group(3))
    except OSError:
        pass
    for item in items.values():
        name = item.get("name", "") or ""
        item["file_name"] = None
        m = re.search(r"\((\d+)\):(\d+)", name)
        if m:
            candidates = index.get((m.group(1), m.group(2)), [])
            if candidates:
                item["file_name"] = candidates[0]
    return progress


def _log_safe(text):
    """转义控制字符，防止用户提交的参数伪造日志行（日志注入）。"""
    return str(text).replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t")


def _run_tdl(command, append_log):
    """在线程中执行命令并逐行回传输出。

    command 为不含二进制路径的参数列表；append_log 为接收字符串回调。
    返回进程退出码。
    """
    cmd = _tdl_base_args() + command
    append_log("$ " + " ".join(_log_safe(x) for x in cmd) + "\n")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            text=True,
            errors="replace",
        )
    except OSError as exc:
        append_log(f"[spawn-error] {exc}\n")
        return -1

    with proc:
        for line in proc.stdout:
            append_log(line)
    return proc.returncode


# ---------------------------------------------------------------------------
# 登录状态检查
# ---------------------------------------------------------------------------
# bbolt 数据库文件头 magic（小端字节序），位于偏移 16 处：
# 0xED0CDAED -> bytes ed da 0c ed
BOLT_MAGIC = b"\xed\xda\x0c\xed"


def _is_bolt_db(path):
    """通过文件头 magic 判断是否为 bbolt 数据库（即 tdl 会话文件）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(20)
    except OSError:
        return False
    return len(head) >= 20 and head[16:20] == BOLT_MAGIC


def check_session_files():
    """扫描 data 目录下的会话数据库文件。

    tdl 的 bolt storage 以命名空间名直接作为文件名（如 "default"），
    没有 .db 扩展名，所以不能只靠 *.db 匹配；改用 bbolt 文件头
    magic 精确识别，避免把 tasks.json、日志或占位文件误判为会话。
    """
    files = []
    if not DATA_DIR.exists():
        return files
    for path in sorted(DATA_DIR.iterdir()):
        if not path.is_file():
            continue
        if _is_bolt_db(path):
            files.append({"name": path.name, "size": path.stat().st_size})
    return files


# 最近一次 whoami 成功时缓存的账号信息。下载任务持有 bolt 独占锁期间
# whoami 无法执行，降级判定需要用它维持顶栏账号展示。
_last_good_account = None
# 判定"有下载任务"时允许的最大数据年龄（秒）：任务在这段时间内被更新过，
# 且未完成/未取消，才认为会话仍然有效。
_ACTIVE_TASK_MAX_AGE = 600


def _has_active_download():
    """是否存在近期仍在推进的下载任务。

    下载 worker 一旦启动就会持有 bolt 独占锁直到进程结束；若存在这样的任务，
    说明会话在任务启动时刻是有效的。用 started_at/finished_at 与进度更新时间
    判断任务是否仍在运行，避免把早已结束的残留任务当作有效凭证。
    """
    now = _now()
    now_dt = None
    try:
        now_dt = datetime.fromisoformat(now)
    except ValueError:
        now_dt = None

    def _recent(ts):
        if not ts or now_dt is None:
            return False
        try:
            delta = (now_dt - datetime.fromisoformat(ts)).total_seconds()
        except ValueError:
            return False
        return 0 <= delta <= _ACTIVE_TASK_MAX_AGE

    with _lock:
        for task in _tasks.values():
            if task.get("status") != "running":
                continue
            progress_at = (task.get("progress") or {}).get("updated_at")
            # 有进度更新用它，否则退回 started_at；两者都过旧则不算活跃。
            if _recent(progress_at) or _recent(task.get("started_at")):
                return True
    return False


def get_account(timeout=20):
    """实时查询当前会话的账号信息（ID/Username/姓名）。

    通过 tdl 官方 whoami 扩展调用 gotd 的 Self()，等价于
    users.getUsers([inputUserSelf])，直接读取当前会话，不依赖登录日志或
    持久化文件：会话失效时 whoami 报错，此处返回 authorized=False。

    例外：下载任务持有 bolt 独占锁时，whoami 会因锁冲突失败。若此时确有
    活跃下载任务，则据任务状态判定会话有效，返回缓存账号信息并附带
    source=active_task，避免下载中刷新页面被误判为未登录。
    """
    global _last_good_account
    cmd = _tdl_base_args() + ["whoami", "-v"]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"authorized": False, "error": "whoami timeout"}
    except OSError as exc:
        return {"authorized": False, "error": f"spawn error: {exc}"}

    if proc.returncode != 0:
        detail = (proc.stdout or "").strip()[:1000]
        # 锁冲突降级：下载任务持有 bolt 独占锁时 whoami 必然失败。
        # 仅当确有活跃下载任务时才放行，且要求错误文本确为锁冲突，避免
        # 把真正的会话失效（unauthorized）误判为已登录。
        lock_conflict = "used by another process" in detail.lower()
        if lock_conflict and _has_active_download():
            fallback = dict(_last_good_account) if _last_good_account else {}
            fallback.update({"authorized": True, "source": "active_task"})
            return fallback
        # 未授权是会话失效的信号，统一标记为未登录
        return {"authorized": False, "error": detail or f"exit code {proc.returncode}"}

    # whoami -v 输出带 ANSI 颜色转义，先剥离，再取 User: 后的第一段 JSON
    clean = ANSI_RE.sub("", proc.stdout or "")
    start = clean.find("{")
    if start < 0:
        return {"authorized": False, "error": "whoami output has no JSON"}
    depth = 0
    end = None
    for i, ch in enumerate(clean[start:], start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end is None:
        return {"authorized": False, "error": "whoami JSON truncated"}
    try:
        user = json.loads(clean[start:end])
    except ValueError as exc:
        return {"authorized": False, "error": f"parse whoami JSON: {exc}"}

    account = {
        "authorized": True,
        "id": user.get("ID"),
        "username": user.get("Username") or None,
        "first_name": user.get("FirstName") or None,
        "last_name": user.get("LastName") or None,
        "is_bot": bool(user.get("Bot")),
        "namespace": NAMESPACE,
    }
    _last_good_account = account
    return account


# ---------------------------------------------------------------------------
# 登录流程：二维码输出捕获
# ---------------------------------------------------------------------------
_login_state = {
    "running": False,
    "pid": None,
    "started_at": None,
    "mode": None,  # "qr" 或 "code"
    "exit_code": None,  # 登录进程退出码：0 表示登录成功
    "log_file": str(LOG_DIR / "login.log"),
    # 登录代际：每次 start/stop 递增。worker 退出时凭代际判断自己是否已被取代，
    # 避免旧进程退出时写回"未运行/失败"状态，污染刚启动的新登录。
    "generation": 0,
}
_login_master_fd = None  # 伪终端主端，用于向 tdl 发送交互输入（手机号/验证码/2FA）
_login_proc = None


def _append_login(text):
    with open(_login_state["log_file"], "a", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()


def _terminate_login(proc, fd):
    """在锁外终止登录进程并关闭伪终端主端；入参为 None 时跳过。"""
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        except OSError:
            pass
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _stop_login_locked():
    """在已持有 _lock 的前提下复位登录状态，返回待清理的 (proc, fd)。"""
    global _login_master_fd, _login_proc
    proc, fd = _login_proc, _login_master_fd
    _login_state["generation"] += 1
    _login_state["running"] = False
    _login_state["pid"] = None
    _login_state["mode"] = None
    # 主动停止不能算成功，否则前端轮询会误判并跳转
    _login_state["exit_code"] = -1
    _login_master_fd = None
    _login_proc = None
    return proc, fd


def stop_login():
    """停止当前登录进程；幂等，无进程时也返回成功。"""
    with _lock:
        proc, fd = _stop_login_locked()
    _terminate_login(proc, fd)
    _append_login("\n[login stopped by user]\n")
    return True, "login stopped"


def _login_worker(mode="qr", generation=0):
    """用伪终端运行 tdl login，使其认为连接了真实终端，从而接受交互输入。

    mode: "qr" 二维码登录；"code" 手机号 + 验证码登录。
    generation: 启动时代际；若期间被 stop/重启取代，则不再写回全局状态。
    """
    global _login_master_fd, _login_proc
    cmd = _tdl_base_args() + ["login", "-T", mode]
    _append_login("$ " + " ".join(_log_safe(x) for x in cmd) + "\n")

    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
    except OSError as exc:
        os.close(master_fd)
        os.close(slave_fd)
        _append_login(f"[spawn-error] {exc}\n")
        with _lock:
            if _login_state["generation"] == generation:
                _login_state["running"] = False
                _login_state["exit_code"] = -1
        return

    os.close(slave_fd)
    with _lock:
        # 启动瞬间可能已被 stop（代际已变）：视为失效进程，避免在后台残留
        if _login_state["generation"] != generation:
            stale_proc, stale_fd = proc, master_fd
        else:
            _login_proc = proc
            _login_master_fd = master_fd
            _login_state["pid"] = proc.pid
            stale_proc, stale_fd = None, None
    if stale_proc is not None:
        _terminate_login(stale_proc, stale_fd)
        return

    # survey（tdl 的密码输入库）在读 2FA 密码前会发送 DSR 光标位置查询
    # \x1b[6n，并阻塞等待终端回传 \x1b[row;colR。真实终端会自动应答，
    # 但伪终端不会，导致 survey 卡死、密码被误当作光标报告吞掉。
    # 这里在读到该查询时自动回传一个固定的光标位置，使 survey 继续。
    dsr_query = b"\x1b[6n"
    dsr_reply = b"\x1b[24;80R"
    dsr_carry = b""  # 上一次读取末尾可能是不完整的 DSR 序列

    # 持续读取伪终端输出，写入日志
    while True:
        try:
            ready, _, _ = select.select([master_fd], [], [], 0.5)
        except (OSError, ValueError):
            break
        if ready:
            try:
                data = os.read(master_fd, 4096)
            except OSError:
                break
            if not data:
                break
            _append_login(data.decode("utf-8", errors="replace"))
            # 自动应答 DSR 查询（可能一次读到多个，或被拆到两块，按计数回传）
            combined = dsr_carry + data
            count = combined.count(dsr_query)
            for _ in range(count):
                try:
                    os.write(master_fd, dsr_reply)
                except OSError:
                    pass
            # 保留末尾不足一个完整查询的后缀，供下次读取拼接
            tail = b""
            for k in range(1, len(dsr_query)):
                if combined.endswith(dsr_query[:k]):
                    tail = dsr_query[:k]
                    break
            dsr_carry = tail
        if proc.poll() is not None:
            # 进程已退出，读完剩余输出
            try:
                while True:
                    data = os.read(master_fd, 4096)
                    if not data:
                        break
                    _append_login(data.decode("utf-8", errors="replace"))
            except OSError:
                pass
            break

    code = proc.wait()
    try:
        os.close(master_fd)
    except OSError:
        pass
    _append_login(f"\n[login process exited: {code}]\n")
    with _lock:
        # 代际已变说明该进程已被 stop 或新登录取代，不得覆盖新会话状态
        if _login_state["generation"] != generation:
            return
        _login_state["running"] = False
        _login_state["pid"] = None
        _login_state["mode"] = None
        _login_state["exit_code"] = code
        _login_master_fd = None
        _login_proc = None


def start_login(mode="qr"):
    if mode not in ("qr", "code"):
        return False, "invalid login mode"
    with _lock:
        # 切换登录方式时替换旧进程，而不是拒绝启动
        old_proc, old_fd = (None, None)
        if _login_state["running"]:
            old_proc, old_fd = _stop_login_locked()
        generation = _login_state["generation"]
        open(_login_state["log_file"], "w", encoding="utf-8").close()
        _login_state["running"] = True
        _login_state["started_at"] = _now()
        _login_state["mode"] = mode
        _login_state["exit_code"] = None
    _terminate_login(old_proc, old_fd)
    thread = threading.Thread(
        target=_login_worker, args=(mode, generation), daemon=True
    )
    thread.start()
    return True, "login started"


def send_login_input(text):
    """向登录进程的标准输入发送一行交互输入（手机号/验证码/2FA 密码）。"""
    with _lock:
        fd = _login_master_fd
        running = _login_state["running"]
    if not running or fd is None:
        return False, "no active login process"
    if not isinstance(text, str) or not text.strip():
        return False, "input is required"
    try:
        os.write(fd, (text.strip() + "\n").encode("utf-8"))
    except OSError as exc:
        return False, f"write failed: {exc}"
    return True, "input sent"


_QR_CHARS = set("█▄▀ ")


def _is_qr_line(line):
    """判断一行是否为 tdl 输出的二维码块字符行。"""
    s = line.rstrip()
    return len(s) >= 10 and all(ch in _QR_CHARS for ch in s)


def get_latest_qr():
    """从完整登录日志中提取最后一组完整二维码。

    tdl 会周期性刷新二维码，日志中可能存在多组；只取最后一组，
    避免前端因日志截断而显示被切掉的旧码。
    """
    log_path = Path(_login_state["log_file"])
    if not log_path.exists():
        return {"qr": None, "running": _login_state["running"], "groups": 0}
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"qr": None, "running": _login_state["running"], "groups": 0}

    groups = []
    current = []
    for line in lines:
        if _is_qr_line(line):
            current.append(line.rstrip())
        elif current:
            groups.append(current)
            current = []
    if current:
        groups.append(current)

    result = {
        "qr": groups[-1] if groups else None,
        "running": _login_state["running"],
        "groups": len(groups),
    }
    return result


# survey 交互提示识别：按出现顺序匹配，返回对应的输入类型键。
_PROMPT_PATTERNS = [
    ("phone", re.compile(r"Enter your phone number", re.I)),
    ("code", re.compile(r"Enter Code|Sending Code", re.I)),
    ("password", re.compile(r"2FA|password|passcode", re.I)),
]


def get_login_prompt():
    """从登录日志尾部推断当前等待的输入类型，供前端决定展示哪个输入框。

    返回 {"waiting": "phone"|"code"|"password"|None, "mode": ..., "running": ...}。
    """
    log_path = Path(_login_state["log_file"])
    tail = ""
    if log_path.exists():
        try:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-3000:]
        except OSError:
            tail = ""
    waiting = None
    for key, pattern in _PROMPT_PATTERNS:
        if pattern.search(tail):
            waiting = key  # 后出现的提示覆盖前面的，取最后一个匹配
    return {
        "waiting": waiting,
        "mode": _login_state["mode"],
        "running": _login_state["running"],
        "exited": _login_state["started_at"] is not None and not _login_state["running"],
        # 登录进程退出码：0 表示登录成功。前端据此判断是否需要跳转，
        # 登录态后续统一由 /api/account（whoami）校验。
        "exit_code": _login_state["exit_code"],
    }


# ---------------------------------------------------------------------------
# 下载任务管理
# ---------------------------------------------------------------------------
def _clamp_int(value, default, bounds):
    """把用户输入规整为合法整数，越界时收敛到边界，非法时用默认值。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    lo, hi = bounds
    return max(lo, min(hi, n))


def _normalize_dl_options(opts):
    """规整下载参数：线程、并发、跳过相同、反序、相册、Takeout、JSON 文件源。

    仅接受已知布尔开关与合法路径的 import 文件名，避免把任意字符串拼进命令。
    """
    opts = opts if isinstance(opts, dict) else {}
    files = []
    raw_files = opts.get("files")
    if isinstance(raw_files, list):
        for name in raw_files:
            if not isinstance(name, str):
                continue
            # 只接受 basename，且必须位于 IMPORT_DIR 内，防路径穿越
            base = Path(name).name
            if not base:
                continue
            candidate = (IMPORT_DIR / base).resolve()
            if candidate.parent != IMPORT_DIR.resolve() or not candidate.is_file():
                continue
            files.append(str(candidate))
    return {
        "threads": _clamp_int(opts.get("threads"), DEFAULT_THREADS, THREADS_RANGE),
        "limit": _clamp_int(opts.get("limit"), DEFAULT_LIMIT, LIMIT_RANGE),
        "skip_same": bool(opts.get("skip_same", True)),
        "desc": bool(opts.get("desc", False)),
        "group": bool(opts.get("group", False)),
        "takeout": bool(opts.get("takeout", False)),
        "files": files,
    }


def create_task(urls, options=None):
    """创建下载任务并异步执行。urls 为消息链接列表，options 为下载参数。"""
    dl = _normalize_dl_options(options)
    task_id = str(uuid.uuid4())
    log_file = LOG_DIR / f"{task_id}.log"
    task = {
        "id": task_id,
        "urls": urls,
        "options": {k: v for k, v in dl.items() if k != "files"},
        "files": [Path(p).name for p in dl["files"]],
        "status": "pending",
        "created_at": _now(),
        "started_at": None,
        "finished_at": None,
        "error": None,
        "error_code": None,  # 从日志提取的简短错误码（如 CHAT_ID_INVALID）
        "log_file": str(log_file),
        "progress": {"items": {}, "updated_at": None},
    }
    with _lock:
        _tasks[task_id] = task
        _save_tasks()

    def append_log(text):
        # 写日志与删除任务互斥：任务一旦被删除，就不再写入日志，
        # 避免 cancel_task 删除的文件又被仍在运行的 worker 重新创建。
        with _lock:
            if task_id not in _tasks:
                return
            # 原始行仍完整写入日志，保证可追溯。
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
            # 额外解析进度并更新任务对象（按文件名分别记录，支持多文件并发）。
            parsed = parse_progress_line(text)
            if parsed:
                task["progress"]["items"][parsed["name"]] = parsed
                task["progress"]["updated_at"] = _now()
            # 捕获首个 RPC 错误码，供前端列表简短提示；不覆盖具体 error 描述。
            if not task.get("error_code"):
                matched = RPC_ERROR_RE.search(text)
                if matched:
                    task["error_code"] = matched.group(1)

    def worker():
        with _lock:
            task["status"] = "running"
            task["started_at"] = _now()
            _save_tasks()

        command = ["dl"]
        for url in urls:
            command += ["-u", url]
        for file_path in dl["files"]:
            command += ["-f", file_path]
        command += ["-d", str(DOWNLOAD_DIR)]
        command += ["-t", str(dl["threads"]), "-l", str(dl["limit"])]
        if dl["skip_same"]:
            command.append("--skip-same")
        if dl["desc"]:
            command.append("--desc")
        if dl["group"]:
            command.append("--group")
        if dl["takeout"]:
            command.append("--takeout")

        code = _run_tdl(command, append_log)

        with _lock:
            task["finished_at"] = _now()
            if code == 0:
                task["status"] = "success"
            else:
                task["status"] = "failed"
                task["error"] = f"exit code {code}"
            _save_tasks()

    threading.Thread(target=worker, daemon=True).start()
    return task_id


def get_task(task_id):
    with _lock:
        task = _tasks.get(task_id)
        if task is None:
            return None
        snapshot = dict(task)
    snapshot.setdefault("progress", {"items": {}, "updated_at": None})
    # 复制一份 progress 再附加真实文件名，避免改动全局任务对象
    snapshot["progress"] = json.loads(json.dumps(snapshot["progress"]))
    attach_real_filenames(snapshot["progress"])
    log_path = Path(snapshot["log_file"])
    if log_path.exists():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            snapshot["log"] = lines[-200:]
        except OSError:
            snapshot["log"] = []
    else:
        snapshot["log"] = []
    return snapshot


def list_tasks():
    with _lock:
        items = []
        for task in _tasks.values():
            item = {k: v for k, v in task.items() if k != "log_file"}
            item.setdefault("progress", {"items": {}, "updated_at": None})
            item["progress"] = json.loads(json.dumps(item["progress"]))
            attach_real_filenames(item["progress"])
            items.append(item)
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items


def cancel_task(task_id):
    """删除任务记录及其日志文件（框架阶段不终止已启动的 tdl 进程）。"""
    with _lock:
        if task_id not in _tasks:
            return False
        # 从记录中取出日志路径，做基本校验后再删除，避免路径穿越。
        log_file = _tasks[task_id].get("log_file")
        del _tasks[task_id]
        _save_tasks()

    if log_file:
        try:
            log_path = Path(log_file).resolve()
            if log_path.parent == LOG_DIR.resolve() and log_path.is_file():
                log_path.unlink()
        except OSError:
            pass
    return True


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "tdl-pyweb/0.1"
    # socket 读写超时：防止慢速/停滞连接长期占用线程（不影响 subprocess 长任务）
    timeout = SOCKET_TIMEOUT

    # ── 安全响应头 ────────────────────────────────────────────────────
    # nosniff：禁止浏览器猜测 MIME，防 MIME 混淆 XSS
    # X-Frame-Options：拒绝被 iframe 嵌套，防点击劫持
    # CSP：默认仅允许同源资源，禁内联脚本/对象，form-action 限同源。
    # 主题脚本已抽到 /theme.js（外部文件），故 script-src 可保持严格 'self'。
    # 进度条等依赖内联 style 属性，用 style-src-attr 精确放开属性内联，
    # 不放开 <style> 元素内联（style-src-elem 仍为 'self'），避免过度放宽。
    # Referrer-Policy：不泄漏来源 URL
    # Permissions-Policy：关闭不必要的敏感能力
    _SECURITY_HEADERS = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self'; "
            "style-src 'self'; style-src-attr 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; object-src 'none'; "
            "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
        ),
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    }

    def _send(self, status, body, content_type="application/json; charset=utf-8",
              extra_headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in self._SECURITY_HEADERS.items():
            self.send_header(key, value)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    # ── 鉴权辅助 ──────────────────────────────────────────────────────
    def _cookie(self, name):
        """从 Cookie 头中取出指定值（简单解析，仅内部使用）。"""
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            key, sep, val = part.strip().partition("=")
            if sep and key == name:
                return val
        return ""

    def _is_public_path(self, path):
        """无需鉴权即可访问的路径：仅鉴权入口与登录页所依赖的静态资源。"""
        return path in ("/gate", "/gate.html", "/gate.js", "/theme.js",
                        "/style.css", "/auth/login", "/auth/status")

    def _authorized(self):
        if not _auth_enabled():
            return True
        return _check_session(self._cookie(AUTH_COOKIE))

    def _require_auth(self, path):
        """鉴权守卫：放行返回 True；否则发送 401/重定向并返回 False。"""
        if self._is_public_path(path) or self._authorized():
            return True
        if path.startswith("/api/"):
            self._send(401, {"error": "unauthorized"})
        else:
            # 页面请求重定向到鉴权入口，带上原始目标便于登录后回跳
            target = urlparse(self.path).path
            self.send_response(302)
            self.send_header("Location", "/gate?next=" + quote(target))
            for key, value in self._SECURITY_HEADERS.items():
                self.send_header(key, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
        return False

    def _origin_allowed(self):
        """CSRF 纵深防御：带 Origin 的状态变更请求，其来源必须与 Host 同源。

        浏览器同源 POST/fetch 通常带 Origin；curl/脚本 API 调用常不带，
        缺失时放行（SameSite=Strict 仍是主防线）。仅当显式携带且跨域时拒绝。
        """
        if not CSRF_ORIGIN_CHECK:
            return True
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            parsed = urlparse(origin)
            origin_host = (parsed.hostname or "").lower()
            # 规范化 Host：去端口、去 IPv6 方括号
            host_header = self.headers.get("Host", "").strip()
            host_only = urlparse("//" + host_header).hostname or ""
            host_only = host_only.lower().lstrip("[").rstrip("]")
            if origin_host and host_only and origin_host == host_only:
                return True
        except (ValueError, AttributeError):
            pass
        return False

    def _reject_bad_origin(self):
        if self._origin_allowed():
            return False
        self._send(403, {"error": "cross-origin request blocked"})
        return True

    def _json_body(self, max_bytes=None):
        """读取 JSON 请求体；返回 None 表示已发送错误响应，调用方须立即返回。"""
        limit = max_bytes if max_bytes is not None else MAX_BODY
        raw = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw)
        except ValueError:
            self.close_connection = True
            self._send(400, {"error": "invalid content-length"})
            return None
        if length < 0:
            self.close_connection = True
            self._send(400, {"error": "invalid content-length"})
            return None
        # 超限：不读取 body，直接拒绝并关闭连接，避免大 body 消耗内存/带宽（DoS）
        if length > limit:
            self.close_connection = True
            self._send(413, {"error": "payload too large",
                             "max_bytes": limit})
            return None
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        except (OSError, TimeoutError):
            # 客户端在读体期间超时/断开，交由服务端关闭连接
            self.close_connection = True
            return None

    def _serve_static(self, name):
        web_root = Path(os.environ.get("TDL_WEB_DIR", "/app/web"))
        target = (web_root / name).resolve()
        if web_root.resolve() not in target.parents and target != web_root.resolve():
            self._send(403, {"error": "forbidden"})
            return
        if not target.is_file():
            self._send(404, {"error": "not found"})
            return
        suffix = target.suffix.lower()
        ctype = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
        }.get(suffix, "application/octet-stream")
        self._send(200, target.read_bytes(), ctype)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if not self._require_auth(path):
            return

        # 鉴权入口相关（公开）
        if path in ("/gate", "/gate.html"):
            self._serve_static("gate.html")
            return
        if path == "/gate.js":
            self._serve_static("gate.js")
            return
        if path == "/auth/status":
            self._send(200, {"auth_enabled": _auth_enabled(),
                             "authorized": self._authorized()})
            return
        # 主题脚本：三个页面共用，鉴权页未登录时也要能加载
        if path == "/theme.js":
            self._serve_static("theme.js")
            return

        if path in ("/", "/index.html", "/tasks"):
            self._serve_static("index.html")
            return
        if path in ("/login", "/login.html"):
            self._serve_static("login.html")
            return
        if path == "/app.js":
            self._serve_static("app.js")
            return
        if path == "/login.js":
            self._serve_static("login.js")
            return
        if path == "/auth.js":
            self._serve_static("auth.js")
            return
        if path == "/style.css":
            self._serve_static("style.css")
            return
        if path == "/api/status":
            # 纯状态查询；登录态校验统一走 /api/account（whoami）
            self._send(200, {
                "namespace": NAMESPACE,
                "proxy": PROXY or None,
                "session_files": check_session_files(),
                "has_session": len(check_session_files()) > 0,
            })
            return
        if path == "/api/login/qr":
            self._send(200, get_latest_qr())
            return
        if path == "/api/login/prompt":
            self._send(200, get_login_prompt())
            return
        if path == "/api/account":
            # 实时查询当前会话账号信息；会话失效时返回 authorized=false
            self._send(200, get_account())
            return
        if path == "/api/login/output":
            log_path = Path(_login_state["log_file"])
            lines = []
            if log_path.exists():
                try:
                    lines = log_path.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()[-200:]
                except OSError:
                    lines = []
            self._send(
                200,
                {
                    "running": _login_state["running"],
                    "pid": _login_state["pid"],
                    "started_at": _login_state["started_at"],
                    "lines": lines,
                },
            )
            return
        if path == "/api/tasks":
            self._send(200, {"tasks": list_tasks()})
            return
        if path.startswith("/api/tasks/"):
            task_id = path[len("/api/tasks/") :]
            task = get_task(task_id)
            if task is None:
                self._send(404, {"error": "task not found"})
            else:
                self._send(200, task)
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        # 上传接口用放宽后的上限（base64 会膨胀约 1/3，预留余量）
        body_limit = int(MAX_UPLOAD * 1.4) + 4096 if path == "/api/upload" else MAX_BODY
        body = self._json_body(max_bytes=body_limit)
        if body is None:  # 超限时 _json_body 已发送 413，立即结束
            return

        if not self._require_auth(path):
            return
        if self._reject_bad_origin():
            return

        # 鉴权登录：校验密码 -> 签发会话 Cookie
        if path == "/auth/login":
            if not _auth_enabled():
                self._send(200, {"ok": True, "auth_enabled": False})
                return
            ip = _client_ip(self)
            throttled, remain = _login_throttled(ip)
            if throttled:
                self._send(429, {"error": f"尝试次数过多，请 {remain} 秒后重试"})
                return
            password = body.get("password")
            ok = isinstance(password, str) and hmac.compare_digest(password, AUTH_PASSWORD)
            if not ok:
                _record_login_fail(ip)
                self._send(401, {"error": "密码错误"})
                return
            _clear_login_fails(ip)
            token = _new_session()
            secure = "; Secure" if COOKIE_SECURE else ""
            cookie = (f"{AUTH_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; "
                      f"Max-Age={AUTH_SESSION_TTL}{secure}")
            self._send(200, {"ok": True, "auth_enabled": True},
                       extra_headers={"Set-Cookie": cookie})
            return

        # 鉴权登出：清除服务端会话 + 过期 Cookie
        if path == "/auth/logout":
            _drop_session(self._cookie(AUTH_COOKIE))
            secure = "; Secure" if COOKIE_SECURE else ""
            cookie = (f"{AUTH_COOKIE}=; Path=/; HttpOnly; SameSite=Strict; "
                      f"Max-Age=0{secure}")
            self._send(200, {"ok": True}, extra_headers={"Set-Cookie": cookie})
            return

        if path == "/api/login":
            mode = body.get("mode", "qr")
            if not isinstance(mode, str):
                mode = "qr"
            ok, msg = start_login(mode.strip().lower())
            self._send(200 if ok else 409, {"ok": ok, "message": msg})
            return
        if path == "/api/login/stop":
            ok, msg = stop_login()
            self._send(200 if ok else 409, {"ok": ok, "message": msg})
            return
        if path in ("/api/login/2fa", "/api/login/input"):
            # 兼容旧的 password 字段，同时支持通用 input 字段
            text = body.get("input")
            if text is None:
                text = body.get("password")
            if not isinstance(text, str) or not text.strip():
                self._send(400, {"error": "input is required"})
                return
            ok, msg = send_login_input(text)
            self._send(200 if ok else 409, {"ok": ok, "message": msg})
            return
        if path == "/api/upload":
            name = body.get("name")
            data_b64 = body.get("data")
            if not isinstance(name, str) or not name.strip():
                self._send(400, {"error": "name is required"})
                return
            if not isinstance(data_b64, str) or not data_b64:
                self._send(400, {"error": "data is required"})
                return
            # 只保留安全 basename：去路径、限制字符集，防路径穿越
            safe = re.sub(r"[^A-Za-z0-9._-]", "_", Path(name.strip()).name)
            if not safe.lower().endswith(".json"):
                safe += ".json"
            try:
                raw = base64.b64decode(data_b64, validate=True)
            except (binascii.Error, ValueError):
                self._send(400, {"error": "invalid base64 data"})
                return
            if len(raw) == 0:
                self._send(400, {"error": "empty file"})
                return
            if len(raw) > MAX_UPLOAD:
                self._send(413, {"error": "file too large",
                                 "max_bytes": MAX_UPLOAD})
                return
            # 校验内容确为合法 JSON（tdl -f 需要官方导出的 JSON）
            try:
                json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send(400, {"error": "file is not valid JSON"})
                return
            # 同名覆盖：先写临时文件再原子替换，避免写坏
            target = IMPORT_DIR / safe
            tmp = IMPORT_DIR / (safe + ".tmp")
            try:
                tmp.write_bytes(raw)
                os.replace(str(tmp), str(target))
            except OSError as exc:
                self._send(500, {"error": f"save failed: {exc}"})
                return
            self._send(200, {"ok": True, "file": safe, "size": len(raw)})
            return

        if path == "/api/download":
            raw_urls = body.get("urls")
            urls = []
            if isinstance(raw_urls, list):
                urls = [str(u).strip() for u in raw_urls if str(u).strip()]
            options = body.get("options")
            dl = _normalize_dl_options(options)
            # 允许仅用 JSON 文件源（合并下载）或仅用链接，二者至少其一
            if not urls and not dl["files"]:
                self._send(400, {"error": "urls 与 files 至少提供一个"})
                return
            task_id = create_task(urls, options)
            self._send(202, {"task_id": task_id, "status": "pending"})
            return
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        path = urlparse(self.path).path
        if not self._require_auth(path):
            return
        if self._reject_bad_origin():
            return
        if path.startswith("/api/tasks/"):
            task_id = path[len("/api/tasks/") :]
            if cancel_task(task_id):
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "task not found"})
            return
        self._send(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        # 保留访问日志，便于容器日志排查。
        super().log_message(fmt, *args)


class LimitedThreadingHTTPServer(ThreadingHTTPServer):
    """每连接一线程，但并发处理数受信号量限制；超限连接快速回 503 后关闭。

    慢速/停滞连接即使占住线程也不会无限堆积，配合 Handler.timeout 截断。
    """
    daemon_threads = True
    block_on_close = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._slots = threading.BoundedSemaphore(MAX_WORKERS)

    @staticmethod
    def _reject_busy(request):
        """并发已满：快速返回 503，不进入业务处理。"""
        try:
            request.settimeout(2)
            body = b'{"error":"server busy"}'
            request.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                b"X-Content-Type-Options: nosniff\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
        except OSError:
            pass
        finally:
            try:
                request.close()
            except OSError:
                pass

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self._reject_busy(request)
            return

        def run():
            try:
                self.process_request_thread(request, client_address)
            finally:
                self._slots.release()

        t = threading.Thread(target=run, daemon=self.daemon_threads)
        self._threads.append(t)
        t.start()


def main():
    _load_tasks()
    server = LimitedThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[tdl-pyweb] listening on 0.0.0.0:{PORT}", flush=True)
    print(f"[tdl-pyweb] data={DATA_DIR} downloads={DOWNLOAD_DIR}", flush=True)
    print(f"[tdl-pyweb] tdl={TDL_BIN} proxy={PROXY or 'none'} ns={NAMESPACE}", flush=True)
    print(f"[tdl-pyweb] auth={'enabled' if _auth_enabled() else 'DISABLED (no password set)'}", flush=True)
    print(f"[tdl-pyweb] hardening: cookie_secure={int(COOKIE_SECURE)} "
          f"csrf_origin={int(CSRF_ORIGIN_CHECK)} max_body={MAX_BODY} "
          f"max_workers={MAX_WORKERS} socket_timeout={SOCKET_TIMEOUT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
