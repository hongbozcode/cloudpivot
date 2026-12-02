ARG CLOUDPIVOT_PYTHON_IMAGE=python:3.11.14-slim-bookworm
ARG CLOUDPIVOT_DOCKER_CLI_IMAGE=docker:26.1.4-cli
FROM ${CLOUDPIVOT_DOCKER_CLI_IMAGE} AS docker-cli
FROM ${CLOUDPIVOT_PYTHON_IMAGE}
USER root
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/opt/cloudpivot-venv \
    UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/cloudpivot-venv/bin:$PATH \
    CLOUDPIVOT_LOG_FILE="" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

COPY --from=docker-cli --chmod=0755 /usr/local/bin/docker /usr/local/bin/docker
COPY pyproject.toml uv.lock ./
RUN --mount=type=bind,source=docker/deploy,target=/build \
    if [ -d /build/wheelhouse ]; then \
        export PIP_NO_INDEX=1 PIP_FIND_LINKS=/build/wheelhouse UV_NO_INDEX=1 UV_FIND_LINKS=/build/wheelhouse; \
    fi && \
    /usr/local/bin/python -m venv /tmp/uv && \
    /tmp/uv/bin/pip install --no-cache-dir uv==0.12.9 && \
    /tmp/uv/bin/uv sync --locked --no-dev --no-install-project --no-cache && \
    rm -rf /tmp/uv

COPY api /app/api
COPY connection /app/connection
COPY content /app/content
COPY core /app/core
COPY utils /app/utils
COPY main.py /app/main.py
COPY docker/deploy/web /app/web
RUN install -d -o 10001 -g 10001 /agent_files && \
    touch /agent_files/.volume && chown 10001:10001 /agent_files/.volume
USER 10001:10001
ENTRYPOINT ["/opt/cloudpivot-venv/bin/python", "-m", "uvicorn"]
CMD ["main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--loop", "api.bootstrap:event_loop", "--timeout-graceful-shutdown", "10"]
