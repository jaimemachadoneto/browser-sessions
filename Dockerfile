# Chromium and its system libraries come from Playwright's own image. Its tag
# must match the `playwright` version pinned in pyproject.toml.
FROM mcr.microsoft.com/playwright/python:v1.61.0-noble

# Virtual display, VNC server, keyboard input for paste, and the noVNC web client.
# The upgrade gets the security fixes that the base image does not have yet. Ubuntu
# releases some fixes in phases; without the option, apt holds them back.
RUN apt-get update \
 && apt-get upgrade -y -o APT::Get::Always-Include-Phased-Updates=true \
 && apt-get install -y --no-install-recommends xvfb x11vnc xdotool xclip novnc \
 && rm -rf /var/lib/apt/lists/*

# The base image installs virtualenv with pip. The app runs from /app/.venv and does not
# use it, so remove it and the packages it needs: the scan finds vulnerabilities there.
RUN python3 -m pip uninstall -y --break-system-packages \
      virtualenv filelock distlib platformdirs python-discovery \
 && rm -rf /root/.cache/virtualenv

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
