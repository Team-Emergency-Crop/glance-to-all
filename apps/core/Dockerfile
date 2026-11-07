FROM ghcr.io/astral-sh/uv:0.13.1 AS uv
FROM python:3.11-slim-bookworm

COPY --from=uv /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PATH="/app/apps/core/.venv/bin:$PATH"
WORKDIR /app/apps/core

COPY contracts/python /app/contracts/python
COPY apps/core/pyproject.toml apps/core/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY apps/core/src ./src
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev
COPY scripts/smoke.py /app/scripts/smoke.py
COPY apps/core/scripts/export_turn_records.py /app/scripts/export_turn_records.py
# core-data 볼륨(/data)이 비루트 사용자에게 쓰기 가능하도록 소유권을 미리 맞춘다.
RUN mkdir -p /data && chown 10001:10001 /data

USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "glance_core.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
