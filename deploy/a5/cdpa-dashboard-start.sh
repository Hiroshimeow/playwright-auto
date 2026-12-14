#!/usr/bin/env bash
# CDPA dashboard unit start script (a5-docker systemd deployment).
# Runs the interactive dashboard (port from cdpa.yaml dashboard.port) and the
# dashboard API (dashboard.api_port) as one systemd unit; if either process
# exits, the other is killed and the unit restarts.
set -euo pipefail

REPO="${CDPA_REPOSITORY:-/opt/cdpa}"
cd "$REPO"

.venv/bin/python -m playwright_auto.dashboard \
  --host "${DASHBOARD_HOST:-0.0.0.0}" \
  --config cdpa.yaml &
DASHBOARD_PID=$!

.venv/bin/python -m playwright_auto.dashboard_api \
  --repository "$REPO" \
  --config cdpa.yaml &
API_PID=$!

trap 'kill "$DASHBOARD_PID" "$API_PID" 2>/dev/null || true' EXIT TERM INT

wait -n "$DASHBOARD_PID" "$API_PID"