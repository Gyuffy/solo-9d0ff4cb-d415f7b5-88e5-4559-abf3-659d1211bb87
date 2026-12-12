FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PENALTY_HOST=0.0.0.0 \
    PENALTY_PORT=8080 \
    PENALTY_DB=/data/penalty.db

WORKDIR /app

# 纯标准库实现，无需第三方依赖；只复制应用代码。
COPY app ./app

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8080

# 容器内 WORKDIR 在 sys.path 上，可直接用 -m 启动。
HEALTHCHECK --interval=10s --timeout=3s --start-period=3s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).status==200 else 1)"

CMD ["python", "-m", "app.main"]
