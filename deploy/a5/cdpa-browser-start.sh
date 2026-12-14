#!/usr/bin/env bash
# CDPA browser unit start script (a5-docker systemd deployment).
# Starts Xvfb on the configured display, then Chrome with CDP enabled, and
# opens the default URL through CDP once the debug endpoint is live (same
# approach as scripts/browser-gui.sh, without the g8-only WARP proxy flags).
set -euo pipefail

DISPLAY_NUM="${CDPA_DISPLAY:-:100}"
CDP_PORT="${CDPA_CDP_PORT:-9222}"
PROFILE_DIR="${CDPA_PROFILE_DIR:-/root/Workspace/playwright-profile}"
DEFAULT_URL="${CDPA_DEFAULT_URL:-https://chatgpt.com/}"
CHROMIUM_BIN="${CHROMIUM_BIN:-google-chrome-stable}"
SCREEN="${CDPA_SCREEN:-1920x1080x24}"

mkdir -p "$PROFILE_DIR"
chmod 700 "$PROFILE_DIR"
export DISPLAY="$DISPLAY_NUM"

Xvfb "$DISPLAY_NUM" -screen 0 "$SCREEN" -nolisten tcp &
# Xvfb lives in this unit's cgroup; systemd kills it with Chrome on exit.
sleep 1

(
  for _ in $(seq 1 150); do
    if TARGETS="$(curl -fsS "http://127.0.0.1:${CDP_PORT}/json/list" 2>/dev/null)"; then
      BLANK_ID="$(python3 -c 'import json,sys; pages=json.load(sys.stdin); print(next((p["id"] for p in pages if p.get("type")=="page" and p.get("url")=="about:blank"), ""))' <<<"$TARGETS")"
      curl -fsS -X PUT "http://127.0.0.1:${CDP_PORT}/json/new?${DEFAULT_URL}" >/dev/null
      sleep 0.2
      if [[ -n "$BLANK_ID" ]]; then
        curl -fsS -X PUT "http://127.0.0.1:${CDP_PORT}/json/close/$BLANK_ID" >/dev/null 2>&1 || true
      fi
      exit 0
    fi
    sleep 0.2
  done
) &

exec "$CHROMIUM_BIN" \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port="$CDP_PORT" \
  --user-data-dir="$PROFILE_DIR" \
  --no-first-run \
  --no-default-browser-check \
  --disable-dev-shm-usage \
  about:blank