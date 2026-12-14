# tdl Web 管理框架
# 运行阶段基于 python:3.12-alpine，仅用 Python 标准库。
# 前后端源码合并进单一 src/ 目录并 COPY 进镜像：镜像自带一份可独立运行的代码。
# compose 再把 ./src 映射到 /app 覆盖，改代码后 restart 即热加载。
# tdl 二进制(bin/)与会话/任务/下载数据(data/、downloads/)均不进镜像，减小体积，由卷映射提供。

FROM python:3.12-alpine

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    TDL_PORT=3000 \
    TDL_BIN=/usr/local/bin/tdl \
    TDL_DATA_DIR=/app/data \
    TDL_DOWNLOAD_DIR=/app/downloads \
    TDL_WEB_DIR=/app/web

WORKDIR /app

# 代码打包进镜像：src/server.py -> /app/server.py，src/web/* -> /app/web/*
# 排除 __pycache__ 等缓存，避免把本地编译产物带入镜像
COPY src/ /app/

# 仅创建挂载点占位目录；bin/tdl、data、downloads 的实际内容不 COPY 进镜像
RUN mkdir -p /app/data /app/downloads /root/.tdl/extensions/tdl-whoami

EXPOSE 3000

# 映射进来的二进制可能丢失可执行位，启动前补一次 chmod
CMD ["sh", "-c", "chmod +x \"$TDL_BIN\" 2>/dev/null || true; exec python /app/server.py"]
