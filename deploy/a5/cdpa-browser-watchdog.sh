#!/usr/bin/env bash
# CDPA browser watchdog (a5-docker systemd deployment).
# Fights Cloudflare challenges on the headed CDP browsers:
#  - periodic restart of each browser unit (default every 6h, configurable)
#  - challenge detection: polls CDP /json/list for interstitial titles/URLs
#    ("Just a moment", "Attention Required", "Verifying you are human",
#    challenge-platform / challenges.cloudflare.com patterns); on a hit it
#    restarts the unit and re-opens the default URL.
# Every event is logged to the unit journal and to
# /opt/cdpa/.runtime/challenge-events.log. Restarts reuse the same profile
# dir, so logins persist.
set -euo pipefail

REPO="${CDPA_REPOSITORY:-/opt/cdpa}"
CHECK_INTERVAL="${CDPA_WATCHDOG_INTERVAL_SECONDS:-60}"
RESTART_INTERVAL="${CDPA_BROWSER_RESTART_INTERVAL_SECONDS:-21600}"
DEFAULT_URL="${CDPA_DEFAULT_URL:-https://chatgpt.com/}"
EVENT_LOG="$REPO/.runtime/challenge-events.log"
# Space-separated suffix:cdp_port pairs.
BROWSERS="${CDPA_WATCHDOG_BROWSERS:-a:9202 b:9212}"

mkdir -p "$(dirname "$EVENT_LOG")"

log_event() {
  printf '%s %s\n' "$(date -u +%FT%TZ)" "$1" | tee -a "$EVENT_LOG"
}

reopen_url() {
  local port="$1"
  (
    for _ in $(seq 1 150); do
      if curl -fsS "http://127.0.0.1:${port}/json/list" >/dev/null 2>&1; then
        curl -fsS -X PUT "http://127.0.0.1:${port}/json/new?${DEFAULT_URL}" >/dev/null 2>&1 || true
        exit 0
      fi
      sleep 0.2
    done
  ) &
}

declare -A LAST_RESTART
NOW="$(date +%s)"
for spec in $BROWSERS; do
  LAST_RESTART["${spec%%:*}"]=$NOW
done

while true; do
  NOW="$(date +%s)"
  for spec in $BROWSERS; do
    suffix="${spec%%:*}"
    port="${spec##*:}"
    unit="cdpa-browser-${suffix}"

    if (( NOW - LAST_RESTART["$suffix"] >= RESTART_INTERVAL )); then
      log_event "periodic-restart suffix=$suffix unit=$unit"
      systemctl restart "$unit" || log_event "restart-failed suffix=$suffix unit=$unit"
      LAST_RESTART["$suffix"]=$NOW
      reopen_url "$port"
      continue
    fi

    targets="$(curl -fsS "http://127.0.0.1:${port}/json/list" 2>/dev/null)" || continue
    [[ -n "$targets" ]] || continue
    hit="$(python3 - "$targets" <<'PY'
import json, sys
pages = json.loads(sys.argv[1])
PATTERNS = (
    "just a moment",
    "attention required",
    "verifying you are human",
    "challenge-platform",
    "challenges.cloudflare.com",
)
for page in pages:
    if page.get("type") != "page":
        continue
    title = (page.get("title") or "").lower()
    url = (page.get("url") or "").lower()
    if any(pat in title or pat in url for pat in PATTERNS):
        print(page.get("url", ""))
        break
PY
)"
    if [[ -n "$hit" ]]; then
      log_event "challenge suffix=$suffix url=$hit"
      systemctl restart "$unit" || log_event "restart-failed suffix=$suffix unit=$unit"
      LAST_RESTART["$suffix"]=$NOW
      reopen_url "$port"
    fi
  done
  sleep "$CHECK_INTERVAL"
done