# syntax=docker/dockerfile:1.7
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv

COPY --from=ghcr.io/astral-sh/uv:0.9.11 /uv /usr/local/bin/uv

# curl is what the compose healthcheck runs; python:3.12-slim doesn't ship it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY server ./server
COPY schema ./schema
COPY client ./client
COPY ingest ./ingest

ENV KNOWITALL_DATA_DIR=/data \
    KNOWITALL_HOST=0.0.0.0 \
    KNOWITALL_PORT=8765 \
    PATH=/opt/venv/bin:$PATH

EXPOSE 8765
VOLUME ["/data"]

CMD ["uvicorn", "--factory", "server.app:create_app", "--host", "0.0.0.0", "--port", "8765"]
