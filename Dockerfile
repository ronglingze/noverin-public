ARG NOVERIN_NODE_IMAGE=node:22.19.0-bookworm-slim
ARG NOVERIN_PYTHON_IMAGE=python:3.12-slim-bookworm
FROM ${NOVERIN_NODE_IMAGE} AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY frontend/ ./
RUN npm run build:web

FROM scratch AS desktop_assets
COPY --from=frontend /build/frontend/.build/dist/ /

FROM ${NOVERIN_NODE_IMAGE} AS file_tools
RUN npm install -g --prefix /opt/noverin-tools @earendil-works/pi-coding-agent@1.6.0 \
    && cp /usr/local/bin/node /opt/noverin-tools/bin/node

FROM scratch AS python_wheels

FROM ${NOVERIN_PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NOVERIN_HOST=0.0.0.0 \
    NOVERIN_PORT=8765 \
    NOVERIN_DATA_DIR=/var/lib/noverin/data \
    NOVERIN_WORKSPACE_DIR=/var/lib/noverin/workspace \
    NOVERIN_USER_SKILLS_DIR=/var/lib/noverin/skills \
    NOVERIN_WEB_DIR=/app/web

COPY --from=file_tools /opt/noverin-tools /opt/noverin-tools
ENV PATH=/opt/noverin-tools/bin:$PATH

WORKDIR /app/backend
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update \
    && apt-get -o Acquire::Retries=3 install -y --no-install-recommends git ripgrep libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY backend/pyproject.toml backend/constraints.txt backend/alembic.ini ./
COPY backend/src/ ./src/
RUN --mount=type=cache,target=/root/.cache/pip \
    --mount=from=python_wheels,target=/wheels \
    if [ -n "$(ls -A /wheels)" ]; then pip install -c constraints.txt --no-index --find-links=/wheels .; else pip install -c constraints.txt .; fi \
    && useradd --system --uid 10001 --create-home noverin \
    && mkdir -p /var/lib/noverin/data /var/lib/noverin/workspace /var/lib/noverin/skills \
    && chown -R noverin:noverin /var/lib/noverin
COPY --from=desktop_assets / /app/web
USER noverin
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=2)" || exit 1
CMD ["python", "-m", "noverin.server"]
