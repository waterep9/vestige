FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VESTIGE_DATA_DIR=/data \
    VESTIGE_DB=/data/vestige.db \
    PORT=8080

WORKDIR /app

# 先装依赖再拷代码，利用镜像层缓存
COPY pyproject.toml README.md ./
COPY vestige/__init__.py vestige/__init__.py
RUN pip install --no-cache-dir "fastapi>=0.110" "uvicorn[standard]>=0.27"

COPY vestige ./vestige
COPY scripts ./scripts
RUN pip install --no-cache-dir --no-deps .

RUN useradd --create-home --uid 10001 vestige \
    && mkdir -p /data && chown -R vestige:vestige /data /app
USER vestige

EXPOSE 8080
HEALTHCHECK --interval=20s --timeout=3s --start-period=8s \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"

CMD ["sh", "-c", "python -m vestige.cli seed && exec uvicorn vestige.main:create_app --factory --host 0.0.0.0 --port ${PORT}"]
