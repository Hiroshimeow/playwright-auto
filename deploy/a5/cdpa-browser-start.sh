#!/usr/bin/env bash
# CDPA browser unit start script (a5-docker systemd deployment).
# One instance per account browser, configured entirely through environment
# variables (CDPA_BROWSER_SUFFIX selects the profile/ports). Starts Xvfb,
# x11vnc, the noVNC web viewer (nginx + websockify, reusing the repo scripts),
# then Chrome with CDP enabled, and opens the default URL through CDP once the
# debug endpoint is live (same approach as scripts/browser-gui.sh).
set -euo pipefail

REPO="${CDPA_REPOSITORY:-/opt/cdpa}"
SUFFIX="${CDPA_BROWSER_SUFFIX:-a}"
DISPLAY_NUM="${CDPA_DISPLAY:-:100}"
DISPLAY_NUMBER="${DISPLAY_NUM#:}"
CDP_PORT="${CDPA_CDP_PORT:-9202}"
VNC_PORT="${CDPA_VNC_PORT:-5901}"
WEBSOCKET_PORT="${CDPA_WEBSOCKET_PORT:-9231}"
VIEWER_PORT="${CDPA_VIEWER_PORT:-9230}"
PROFILE_DIR="${CDPA_PROFILE_DIR:-/root/Workspace/playwright-profile-${SUFFIX}}"
DEFAULT_URL="${CDPA_DEFAULT_URL:-https://chatgpt.com/}"
CHROMIUM_BIN="${CHROMIUM_BIN:-google-chrome-stable}"

mkdir -p "$PROFILE_DIR" "$REPO/.runtime"
chmod 700 "$PROFILE_DIR"
export DISPLAY="$DISPLAY_NUM"

# X display
DISPLAY_NUMBER="$DISPLAY_NUMBER" "$REPO/scripts/xvfb-start.sh" &
for _ in $(seq 1 100); do
  [ -S "/tmp/.X11-unix/X${DISPLAY_NUMBER}" ] && break
  sleep 0.1
done

# x11vnc mirroring that display
PLAYWRIGHT_DISPLAY="$DISPLAY_NUM" PLAYWRIGHT_VNC_PORT="$VNC_PORT" \
  "$REPO/scripts/vnc-start.sh" &
for _ in $(seq 1 60); do
  (exec 3<>"/dev/tcp/127.0.0.1/$VNC_PORT") 2>/dev/null && break
  sleep 0.5
done

# noVNC web viewer (nginx serves VIEWER_PORT, proxies /websockify to WEBSOCKET_PORT).
# Per-suffix nginx config/pid so two browser units do not collide.
PLAYWRIGHT_VNC_PORT="$VNC_PORT" PLAYWRIGHT_WEBSOCKET_PORT="$WEBSOCKET_PORT" \
  PLAYWRIGHT_VIEWER_PORT="$VIEWER_PORT" \
  NGINX_CONFIG="$REPO/.runtime/novnc-nginx-$SUFFIX.conf" \
  NGINX_PID_FILE="$REPO/.runtime/novnc-nginx-$SUFFIX.pid" \
  "$REPO/scripts/novnc-start.sh" &

# Open the default URL through CDP once Chrome is up, then close the blank tab.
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

# Headed Chrome on Xvfb with anti-automation hardening; the profile persists
# logins across restarts.
exec "$CHROMIUM_BIN" \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port="$CDP_PORT" \
  --user-data-dir="$PROFILE_DIR" \
  --no-first-run \
  --no-default-browser-check \
  --no-sandbox \
  --disable-dev-shm-usage \
  --disable-blink-features=AutomationControlled \
  --window-size=1920,1080 \
  --lang=en-US \
  --accept-lang=en-US \
  about:blank