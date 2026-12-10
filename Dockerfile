# MiRouterRestartHelper
#
# 构建：
#   docker build -t mi-router-restart-helper:1.0.0 .
#
# 运行（推荐用 docker-compose.yml）：
#   docker run -d --name mi-router-restart-helper \
#     --network host \
#     -e TZ=Asia/Shanghai \
#     -v "$PWD/config.yml:/app/config.yml:ro" \
#     -v "$PWD/.router-password:/app/.router-password:ro" \
#     -v "$PWD/logs:/app/logs" \
#     -v "$PWD/data:/app/data" \
#     mi-router-restart-helper:1.0.0

FROM python:3.11-slim

# tzdata 必须装：内置调度器靠 time.localtime() 判断「今天 06:00 到没到」，
# 没有时区数据库的话 TZ 环境变量不生效，会按 UTC 算，差 8 小时。
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 依赖单独一层，改代码不用重装
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 只拷运行需要的文件（.dockerignore 已排除配置/密码/日志/截图）
# --chmod 必须加：COPY 会保留源文件权限，宿主机上这些文件是 700，
# 拷进镜像后非 root 用户就变成 Permission denied。
COPY --chmod=0644 mi_router_restart.py panel.py VERSION config.example.yml ./
COPY --chmod=0644 static ./static

# 非 root 运行。uid/gid 可在 docker-compose.yml 里用 user: 覆盖
RUN useradd --system --uid 1000 --user-group --home-dir /app app \
    && mkdir -p /app/logs /app/data \
    && chmod -R a+rX /app \
    && chown -R app:app /app
USER app

# 面板端口（容器内监听；用 host 网络时直接占宿主端口）
EXPOSE 17865

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import urllib.request,sys; \
sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:17865/api/session', timeout=3).status==200 else 1)"

# --schedule：启用进程内定时器，容器里不需要 systemd
CMD ["python3", "panel.py", "--schedule", "--auth-file", "/app/data/panel-auth.json"]
