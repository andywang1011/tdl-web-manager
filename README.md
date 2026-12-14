# tdl-pyweb

基于 Docker Compose 部署的 [iyear/tdl](https://github.com/iyear/tdl) Web 管理系统。后端为 Python 标准库实现的轻量 HTTP 服务，前端为原生 HTML/CSS/JS，无第三方运行时依赖。通过子进程调用 tdl 官方 CLI 完成 Telegram 登录、授权校验与下载任务管理，并提供任务进度、日志、真实文件名展示与访问鉴权。

> 项目地址：https://github.com/andywang1011/tdl-web-manager （私有仓库）

---

## 功能特性

- **Telegram 登录**：支持二维码扫码登录与手机号 + 2FA 登录，登录过程输出实时回显
- **授权状态检查**：统一通过 `/api/account` 调用 `tdl whoami -v` 实时校验会话有效性，`authorized=false` 时跳转登录页（不再使用 `chat ls`）
- **账号信息展示**：同一次 `whoami` 调用一并读取当前会话的 ID / Username（不显示手机号），校验与展示共用同一接口
- **下载任务管理**：批量提交消息链接与官方客户端导出的 JSON，异步下载，任务列表持久化
- **下载参数可调**：默认每任务 8 线程、2 个并发任务、自动跳过相同文件；页面高级选项可调整线程/并发，并启用反序下载、相册/组合消息、Takeout 会话；支持 JSON 合并下载与新参数透传
- **进度与日志**：按文件解析下载进度，任务详情 3 秒自动刷新，可点击任务 ID 收起/展开
- **真实文件名**：将 tdl 落盘的 `<频道ID>_<消息ID>_文件名` 还原为真实文件名展示
- **访问鉴权**：密码登录、会话超时、失败限速，保护 Web 界面不被未授权访问
- **现代商务风 UI**：明暗双主题、响应式布局、卡片式信息层级
- **轻量镜像**：基于 `python:3.12-alpine`，后端仅用标准库；tdl 二进制与数据由卷映射提供，不进镜像

---

## 架构

```
浏览器  ──HTTP──>  server.py (容器 3000)  ──subprocess──>  tdl CLI (bin/tdl)
                        │                                    │
                        ├── 静态资源 src/web/*                └── Telegram
                        └── 任务/日志/会话  data/  downloads/
```

- 宿主机端口 `127.0.0.1:3001` 映射到容器 `3000`，默认仅本机可访问
- Web 服务配置为 bridge 网络，通过 `host.docker.internal` 访问宿主机代理
- 前后端源码统一放在 `src/`，Dockerfile 将其 COPY 进镜像；compose 再将 `./src` 映射到 `/app`，改代码后重启容器即可热加载

---

## 快速开始

### 1. 前置要求

- Docker 与 Docker Compose v2
- 可访问的 Telegram 网络环境（本项目通过代理访问）
- tdl 官方 CLI 二进制（本仓库已提供，也可自行获取，见下文）

### 2. 准备 tdl 二进制

`bin/` 目录已随本仓库提供 Linux amd64 版本的 tdl CLI 与 whoami 扩展，克隆仓库后即可直接使用，无需另行下载：

| 文件 | 说明 | 上游仓库 |
|---|---|---|
| `bin/tdl` | tdl 主程序（Linux amd64） | [iyear/tdl](https://github.com/iyear/tdl) |
| `bin/tdl-whoami` | whoami 扩展，用于查询账号 ID / Username | [iyear/tdl-whoami](https://github.com/iyear/tdl-whoami) |

如需更新到最新版本或自行编译，可从上述上游仓库获取：

- **tdl CLI**：从 [iyear/tdl Releases](https://github.com/iyear/tdl/releases) 下载对应平台版本，重命名为 `tdl` 放入 `bin/`
- **whoami 扩展**：按 [tdl-whoami 文档](https://github.com/iyear/tdl-whoami#installation) 安装（`tdl extension install iyear/tdl-whoami`），将生成的二进制放入 `bin/`

> 二进制需为 Linux 可执行版本；容器启动时会自动补一次可执行权限。
> 若宿主机为 Windows，请使用仓库自带的 Linux 版本或自行下载 Linux 版本，因为容器运行在 Linux 中。

### 3. 配置访问密码

复制示例配置并修改密码：

```bash
cp .env.example .env
```

编辑 `.env`，至少设置 `TDL_AUTH_PASSWORD` 为强密码：

```env
TDL_AUTH_PASSWORD=your-strong-password
TDL_PROXY=socks5://host.docker.internal:7899
```

> `.env` 含明文口令，已被 `.gitignore` 忽略，**切勿提交到版本库**。

### 4. 启动服务

```bash
docker compose up -d --build
```

首次构建会拉取 `python:3.12-alpine` 基础镜像。查看运行状态：

```bash
docker compose ps
docker compose logs -f
```

### 5. 访问与登录

浏览器打开 <http://127.0.0.1:3001>：

1. 输入 `.env` 中设置的访问密码进入工作台
2. 进入「账号状态」，若未登录则点击「重新登录」
3. 选择二维码扫码或手机号登录；如需 2FA，在提示框输入验证码
4. 登录成功后，「已登录，命名空间：default」表示会话有效

---

## 代理配置

默认使用 `socks5://host.docker.internal:7899`，适用于 **Docker Desktop（Windows/macOS）** 与 **Linux bridge 模式**。

| 运行环境 | 网络模式 | 代理地址 | 说明 |
|---|---|---|---|
| Docker Desktop（Windows/macOS） | bridge | `socks5://host.docker.internal:7899` | 容器内 `127.0.0.1` 指向 VM 自身，必须用 `host.docker.internal` 才能访问宿主机代理 |
| Linux 原生 Docker | bridge | `socks5://host.docker.internal:7899` | 默认配置即可，compose 已通过 `extra_hosts` 解析 `host.docker.internal` |
| Linux 原生 Docker | host | `socks5://127.0.0.1:7899` | 容器与宿主机共享网络栈，`127.0.0.1` 即宿主机；需同步删除 `ports`、`extra_hosts` 并将 `TDL_PORT` 改为 `3001` |

> **注意**：Windows Docker Desktop 不支持 host 模式，切勿在其上切换。
> 修改 `.env` 中的代理地址后需重建容器：`docker compose up -d --force-recreate`。

---

## 配置参考

所有配置均通过环境变量注入，主要项在 `docker-compose.yml` 中定义。

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `TDL_AUTH_PASSWORD` | 无（必填） | 访问密码，未设置时 compose 拒绝启动 |
| `TDL_AUTH_SESSION_TTL` | `3600` | 会话有效期（秒），从登录时刻起算，到期需重新输入密码 |
| `TDL_COOKIE_SECURE` | `0` | 前置 HTTPS/TLS 反代时设为 `1`；纯 HTTP 保持 `0`，否则浏览器不回传 Cookie |
| `TDL_CSRF_ORIGIN_CHECK` | `1` | 状态变更接口校验 Origin 头；兼容特殊客户端可设为 `0` |
| `TDL_PROXY` | `socks5://host.docker.internal:7899` | tdl 访问 Telegram 使用的代理 |
| `TDL_PORT` | `3000` | 容器内监听端口 |
| `TDL_BIN` | `/usr/local/bin/tdl` | 容器内 tdl 二进制路径 |
| `TDL_DATA_DIR` | `/app/data` | 会话、任务与日志目录 |
| `TDL_DOWNLOAD_DIR` | `/app/downloads` | 下载文件落盘目录 |
| `TDL_WEB_DIR` | `/app/web` | 前端静态资源目录 |
| `TDL_NAMESPACE` | `default` | tdl 会话命名空间 |

---

## 卷映射说明

| 宿主机路径 | 容器路径 | 必需性 | 用途 |
|---|---|---|---|
| `./src` | `/app` | 非必须（热加载） | 镜像已内置代码，映射仅为改码后 restart 生效 |
| `./bin/tdl` | `/usr/local/bin/tdl` | 必须 | 实际执行的 CLI，体积考虑不内置 |
| `./bin/tdl-whoami` | `/root/.tdl/extensions/tdl-whoami/tdl-whoami` | 必须 | 账号 ID / Username 查询依赖 |
| `./data` | `/app/data` | 必须 | 会话、任务历史与日志，重建容器免扫码 |
| `./downloads` | `/app/downloads` | 必须 | 下载文件落盘宿主机，便于取用与长期保存 |

---

## API 接口

服务同时提供页面路由与 JSON API。所有接口默认需要鉴权（公开路由除外）。

### 鉴权

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/gate` | 密码登录页（公开） |
| GET | `/auth/status` | 查询鉴权状态（公开） |
| POST | `/auth/login` | 校验密码并签发会话 Cookie（公开） |
| POST | `/auth/logout` | 登出，清除服务端会话 |

### 状态与登录

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/status` | 会话文件、命名空间、代理等本地状态（不做在线授权校验） |
| GET | `/api/account` | 调用 `tdl whoami -v` 实时查询账号 ID / Username，并以 `authorized` 判定会话有效性（唯一登录态校验入口） |
| POST | `/api/login` | 发起登录，`mode=qr` 或 `code` |
| GET | `/api/login/qr` | 获取最新二维码 |
| GET | `/api/login/prompt` | 获取登录过程提示 |
| POST | `/api/login/2fa` | 提交 2FA / 登录输入 |
| GET | `/api/login/output` | 获取登录过程实时输出 |

### 下载任务

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/upload` | 上传官方客户端导出的 JSON（base64），保存到 `data/imports/`，返回可用于下载的文件名 |
| POST | `/api/download` | 提交下载任务，请求体 `{"urls": [...], "options": {...}}`（见下表） |
| GET | `/api/tasks` | 任务列表 |
| GET | `/api/tasks/{id}` | 单个任务详情（含进度与真实文件名） |
| DELETE | `/api/tasks/{id}` | 删除任务及其日志文件 |

### 下载参数（options）

| 字段 | 类型 | 默认 | 对应 tdl 参数 | 说明 |
|---|---|---|---|---|
| `threads` | int | `8` | `-t` | 每任务线程数（1–32） |
| `limit` | int | `2` | `-l` | 并发任务数（1–16） |
| `skip_same` | bool | `true` | `--skip-same` | 跳过同名同大小的已存在文件 |
| `desc` | bool | `false` | `--desc` | 从新到旧反序下载 |
| `group` | bool | `false` | `--group` | 自动识别相册/组合消息并整组下载 |
| `takeout` | bool | `false` | `--takeout` | 使用 Takeout 会话，适合大量下载、降低 Flood Wait |
| `files` | string[] | `[]` | `-f` | 已上传的 JSON 文件名，与链接合并下载 |

> `urls` 与 `files` 至少提供一个。页面「高级选项」为可折叠面板，默认参数即 8 线程 / 2 并发 / 跳过相同。
> 参数说明参考 [tdl 下载文档](https://docs.iyear.me/tdl/guide/download/)。

---

## 目录结构

```
tdl-pyweb/
├── docker-compose.yml        # 服务编排、端口、环境变量、卷映射
├── Dockerfile                # 镜像构建（python:3.12-alpine）
├── .env.example              # 配置样例
├── .env                      # 实际配置（含密码，忽略提交）
├── bin/                      # tdl CLI 与 whoami 扩展二进制（随仓库提供）
│   ├── tdl
│   └── tdl-whoami
├── data/                     # 会话、任务、日志（忽略提交）
├── downloads/                # 下载文件（忽略提交）
├── docs/                     # 安全审查等文档（忽略提交）
├── backup/                   # 变更备份（忽略提交）
└── src/                      # 前后端源码（打包进镜像并映射热加载）
    ├── server.py             # HTTP 服务与 tdl 调用
    └── web/
        ├── index.html        # 工作台主页
        ├── login.html        # 登录页
        ├── gate.html         # 访问鉴权页
        ├── app.js / auth.js / login.js / gate.js / theme.js
        └── style.css
```

---

## 安全设计

- **访问鉴权**：密码使用 `hmac.compare_digest` 常量时间比较；会话为 256bit 随机 token，服务端签发，带绝对 TTL
- **暴力破解防护**：单 IP 连续失败 5 次锁定 60 秒
- **Cookie 安全**：`HttpOnly`、`SameSite=Strict`，HTTPS 场景可启用 `Secure`
- **CSRF 防护**：状态变更接口校验 Origin 头
- **CSP**：严格内容安全策略，禁止内联脚本
- **请求体限制**：单请求最大 64KB，超限返回 413
- **并发与超时**：最大并发 32，单请求 socket 超时 30 秒，超限快速返回 503
- **静态路径校验**：防止路径穿越
- **子进程安全**：`shell=False`，参数白名单，无命令注入

> 详细审查报告见 `docs/SECURITY-REVIEW.md`。生产环境建议将服务置于 HTTPS 反向代理之后并启用 `TDL_COOKIE_SECURE=1`。

---

## 开发 / 热加载

前后端源码位于 `src/`，已打包进镜像并由 compose 映射到 `/app`。修改代码后无需重建镜像：

```bash
docker compose restart
```

若要让环境变量变更生效，需重建容器：

```bash
docker compose up -d --force-recreate
```

后端仅使用 Python 标准库，无需 `pip install`。本地可直接运行调试（需自行准备 tdl 二进制与目录）：

```bash
python src/server.py
```

---

## 常见问题

**Q：访问页面提示需要密码？**
在 `.env` 中设置 `TDL_AUTH_PASSWORD`，重建容器后使用设置的密码登录。

**Q：登录状态检查显示未登录？**
会话可能已失效，点击「重新登录」完成扫码或 2FA。登录态统一通过 `tdl whoami -v`（`/api/account`）实时校验，不依赖持久化缓存；`authorized=false` 时自动跳转登录页。

**Q：看不到账号 ID / Username？**
确认 `bin/tdl-whoami` 已正确放置。账号信息依赖 whoami 扩展实时读取当前会话。

**Q：下载没有进度？**
进度由任务日志解析得到，任务详情每 3 秒自动刷新；真实文件名在文件落盘后由下载目录扫描补充。

**Q：容器内代理不通？**
确认宿主机代理软件运行且监听端口正确。Docker Desktop 必须用 `host.docker.internal`，不能用 `127.0.0.1`。

---

## 许可证

本项目遵循上游 [iyear/tdl](https://github.com/iyear/tdl) 的相关许可。本仓库仅提供 Web 管理与部署封装。
