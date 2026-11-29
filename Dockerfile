# Chromium and its system libraries come from Playwright's own image. Its tag
# must match the `playwright` version pinned in pyproject.toml.
FROM mcr.microsoft.com/playwright/python:v1.61.0-noble

# Virtual display, VNC server, keyboard input for paste, and the noVNC web client.
RUN apt-get update \
 && apt-get install -y --no-install-recommends xvfb x11vnc xdotool xclip novnc \
 && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

RUN mkdir -p /data && chown pwuser:pwuser /data
ENV PATH=/app/.venv/bin:$PATH \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    BWS_NOVNC_DIR=/usr/share/novnc \
    BWS_DATA_DIR=/data \
    BWS_PORT=8080

USER pwuser
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
CMD ["python", "-m", "browser_sessions"]
