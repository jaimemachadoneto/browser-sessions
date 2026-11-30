#!/usr/bin/env bash
# Open the real site in a local Chromium. An agent can connect to it, to compare a driver
# with the live pages when the fake site (tests/fake_educamos.py) can be wrong. Log in one
# time: the profile in .local/ keeps the session. The debug port is on this machine only.
#
#   scripts/live-browser.sh https://<school>.educamos.com/
#   then, from Python: playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")
set -euo pipefail
url="${1:?give the start address, for example https://<school>.educamos.com/}"
port="${LIVE_BROWSER_PORT:-9222}"
cd "$(dirname "$0")/.."
# The profile holds the real sign-in of the site: only this user can read it.
mkdir -p .local/live-profile && chmod 700 .local/live-profile
chrome="$(python -c 'from playwright.sync_api import sync_playwright as s; p = s().start(); print(p.chromium.executable_path); p.stop()')"
# The project shell sets LD_LIBRARY_PATH for its own libraries. Chromium has its own
# libraries, so remove the variable for it.
exec env -u LD_LIBRARY_PATH "$chrome" \
  --user-data-dir="$PWD/.local/live-profile" \
  --remote-debugging-address=127.0.0.1 --remote-debugging-port="$port" \
  --ozone-platform="$([ -n "${WAYLAND_DISPLAY:-}" ] && echo wayland || echo x11)" --no-first-run --no-default-browser-check \
  "$url"
