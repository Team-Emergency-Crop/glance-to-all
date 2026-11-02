# GPU base image/dependencies will be selected after the server is available.
FROM ghcr.io/astral-sh/uv:0.13.1 AS uv
FROM python:3.11-slim-bookworm

COPY --from=uv /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    PATH="/app/apps/vision/.venv/bin:$PATH" \
    VISION_HOST=0.0.0.0
WORKDIR /app/apps/vision

COPY contracts/python /app/contracts/python
COPY apps/vision/pyproject.toml apps/vision/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY apps/vision/src ./src
# 모델·DB 파일은 이미지에 넣지 않는다. 인식하려면 /app/data/artifacts/vision에 읽기 전용으로 마운트한다.
# 없으면 서버는 인식 없이 뜨고 RecognizeFrame은 UNIMPLEMENTED로 응답한다.
COPY apps/vision/config ./config
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev

USER 10001:10001
EXPOSE 50051
CMD ["python", "-m", "glance_vision.grpc_server"]
