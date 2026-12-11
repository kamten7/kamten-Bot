# 构建可部署的服务镜像，API 与独立 worker 共用同一入口。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY frontend ./frontend
RUN pip install --no-cache-dir .

# 媒体文件放在持久卷里，容器重建后仍可读取。
ENV KAMTEN_MEDIA_ROOT=/data/media
RUN mkdir -p /data/media
VOLUME ["/data"]

EXPOSE 8765
# 默认启动单进程网页与 API；worker 用同一镜像覆盖命令。
CMD ["python", "-m", "kamten", "web", "--port", "8765"]
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=6 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4)"]
