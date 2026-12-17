FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLATFORM_MESH_HOST=0.0.0.0 \
    PLATFORM_MESH_PORT=8080 \
    PLATFORM_MESH_MODE=embedded

COPY pyproject.toml README.md ./
COPY migrations ./migrations
COPY static ./static
COPY src ./src

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir ".[postgres]"

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"

CMD ["platform-mesh", "serve", "--host", "0.0.0.0", "--port", "8080"]
