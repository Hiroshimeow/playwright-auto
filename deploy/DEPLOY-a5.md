# DEPLOY-a5: CDPA stack as systemd services on a5-docker

Deployment of the CDPA stack onto the remote docker container **a5-docker**
(`ssh root@100.89.105.60`, alias in `~/.ssh/config`, key auth). Direction
decided by owner: run **directly as systemd services** inside the container —
no docker-in-docker. The compose draft that once lived in `deploy/` is not
present in this tree on any branch; it stays reference-only and is not used.

## Target container facts (verified 2026-12-14)

- Ubuntu 22.04.5, systemd is PID 1 (degraded), privileged with full caps
- 36 cores, 125 GiB RAM (mostly used by another model — do not disturb)
- RTX A5000 24 GB (VRAM partly used by another model — do not disturb)
- apt works, GitHub reachable; Xvfb/xvfb-run, git, node, python3.10, curl preinstalled
- Installed by this deployment: uv, python 3.12 (uv-managed), google-chrome-stable,
  rsync, nginx, x11-utils, x11vnc, noVNC + websockify (via `scripts/install-novnc.sh`)

## Final port map (owner-confirmed)

| Service | Display | CDP | x11vnc | noVNC web | websockify (internal) |
|---|---|---|---|---|---|
| cdpa-browser-a (account A) | :100 | 9202 | 5901 | 9222 | 9231 |
| cdpa-browser-b (account B) | :101 | 9212 | 5902 | 9223 | 9233 |
| cdpa-dashboard | — | — | — | 9224 (viewer) | — |
| dashboard API | — | — | — | 9225 (loopback) | — |

Public access is over Tailscale:

- Browser A viewer: `http://100.89.105.60:9222`
- Browser B viewer: `http://100.89.105.60:9223`
- Dashboard: `http://100.89.105.60:9224` and public `https://cdpa-a5.hcu-lab.me`

No Cloudflare tunnel is required for Tailscale access. To publish a viewer or
the dashboard publicly later, run the same `hport` mechanism the container
already uses for `a5-api.hcu-lab.me` (see "hport publishing" below), e.g.
`hport 9222 -s cdpa-a5-browser-a -y`, or add a cloudflared tunnel ingress.

## 1. Container prerequisites

```sh
# uv (installs to /root/.local/bin)
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12

# google-chrome-stable from Google's own package feed
wget -q -O /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
apt-get update && apt-get install -y /tmp/chrome.deb rsync nginx x11-utils
google-chrome-stable --version

# noVNC assets + websockify venv under /opt/cdpa/.runtime
cd /opt/cdpa && /root/.local/bin/uv run scripts/install-novnc.sh 2>/dev/null \
  || UV_BIN=/root/.local/bin/uv scripts/install-novnc.sh
```

## 2. Repository

```sh
git clone https://github.com/Hiroshimeow/playwright-auto.git /opt/cdpa
cd /opt/cdpa
UV_PYTHON=3.12 uv sync
```

## 3. Browser profile seeds

ChatGPT login state is carried over from g8 by rsync over ssh. Both accounts
start from the same g8 profile seed; account B may need a fresh login through
its VNC viewer (`http://100.89.105.60:9223`):

```sh
ssh a5-docker 'mkdir -p /root/Workspace'
rsync -a --exclude 'Singleton*' \
  ~/Workspace/playwright-profile/ \
  a5-docker:/root/Workspace/playwright-profile-a/
rsync -a --exclude 'Singleton*' \
  ~/Workspace/playwright-profile/ \
  a5-docker:/root/Workspace/playwright-profile-b/
```

`Singleton*` locks are excluded so a stale lock from the source machine cannot
block Chrome. Profiles persist across restarts, so logins survive watchdog
restarts.

## 4. systemd units

Unit files and start scripts live in `deploy/a5/` of this repo:

```sh
cp /opt/cdpa/deploy/a5/*.service /etc/systemd/system/
chmod +x /opt/cdpa/deploy/a5/*.sh
systemctl daemon-reload
systemctl enable --now cdpa-browser-a cdpa-browser-b cdpa-browser-watchdog \
  cdpa-worker cdpa-dashboard cdpa-hport
```

- **cdpa-browser-a / cdpa-browser-b** — run `deploy/a5/cdpa-browser-start.sh`
  configured purely by env vars (`CDPA_BROWSER_SUFFIX`, `CDPA_DISPLAY`,
  `CDPA_CDP_PORT`, `CDPA_VNC_PORT`, `CDPA_WEBSOCKET_PORT`,
  `CDPA_VIEWER_PORT`, `CDPA_PROFILE_DIR`): Xvfb on the unit's display,
  x11vnc via `scripts/vnc-start.sh`, noVNC viewer via `scripts/novnc-start.sh`
  (nginx serves the viewer port, proxies `/websockify` to the internal
  websockify port), then headed Chrome with CDP and anti-automation flags
  (`--disable-blink-features=AutomationControlled`, `--no-sandbox` for root in
  the privileged container, persisted profile, 1920x1080 window, en-US locale),
  opening the default URL through CDP like
  `scripts/browser-gui.sh` does. All processes share the unit cgroup, so
  `Restart=always` restarts the whole browser stack together.
- **cdpa-browser-watchdog** — runs `deploy/a5/cdpa-browser-watchdog.sh`:
  periodic restart of each browser unit (default 6 h,
  `CDPA_BROWSER_RESTART_INTERVAL_SECONDS`) and Cloudflare challenge detection
  (polls CDP `/json/list` every 60 s for "Just a moment", "Attention Required",
  "Verifying you are human", challenge-platform/challenges.cloudflare.com
  patterns). On a hit it logs the event, restarts the unit, and re-opens the
  default URL. Events go to the unit journal and
  `/opt/cdpa/.runtime/challenge-events.log`.
- **cdpa-worker** — `python -m playwright_auto.cdpa_worker --repository
  /opt/cdpa --config cdpa.yaml` from `/opt/cdpa/.venv`.
- **cdpa-dashboard** — runs `deploy/a5/cdpa-dashboard-start.sh`: the
  interactive dashboard (port 9224 from `cdpa.yaml`) and the dashboard API
  (port 9225) as one unit; if either exits, the unit restarts.
- **cdpa-hport** — `hport 9224 -s cdpa-a5 -y`, publishing the dashboard at
  `https://cdpa-a5.hcu-lab.me` (see below).

All units use `Restart=always`, journal logging (systemd default), and
`WantedBy=multi-user.target`. Existing container services (strata, voicebot,
pm2 apps, their cloudflared tunnels) are untouched.

## 5. CDP endpoint mapping (env/config driven)

`cdpa.yaml` ships `browser.cdp_url` and
`retrospective.evolution_browser_endpoint_id`. `src/playwright_auto/cdpa_config.py`
resolves both through environment overrides, so nothing is hardcoded:

- `CDPA_CDP_URL` overrides `browser.cdp_url`; the override also flows into the
  seeded endpoint registry so `config.cdp_url` and the legacy endpoint address
  never disagree.
- `CDPA_EVOLUTION_BROWSER_ENDPOINT_ID` overrides
  `retrospective.evolution_browser_endpoint_id`.

a5 runs two browsers. `cdpa-worker.service` sets
`CDPA_CDP_URL=http://127.0.0.1:9202` (account A, the default endpoint) and
`CDPA_EVOLUTION_BROWSER_ENDPOINT_ID=http://127.0.0.1:9212` (self-evolution on
account B). The deployed `/opt/cdpa/cdpa.yaml` seeds both endpoints through
`browser.endpoints`:

```json
"browser": {
  "cdp_url": "http://127.0.0.1:9202",
  "endpoints": [
    {"endpoint_id": "a", "cdp_url": "http://127.0.0.1:9202", "is_default": true},
    {"endpoint_id": "b", "cdp_url": "http://127.0.0.1:9212"}
  ]
}
```

Teams/roles pin an endpoint with their task's `browser_endpoint_id` (`a` or
`b`); the worker resolves it through the endpoint registry. Tests:
`tests/test_cdpa_config_env_overrides.py`.

## 6. Deployed config tweaks

Container-side edits to `/opt/cdpa/cdpa.yaml` (repo config unchanged):

- `repositories.allowed_roots` gains `/opt/cdpa` (packaged values are g8
  Windows paths); without this, task creation with `repository=/opt/cdpa` is
  rejected by the worker's allowed-roots check.
- `browser.endpoints` as above.

## 7. hport publishing (https://cdpa-a5.hcu-lab.me)

a5 already publishes services with `hport <port> -s <subdomain> -y` under pm2
(`hport-api-a5` runs `8316 -s api-a5 -y`, `hport-mcp-docker` runs
`8101 -s mcp-docker -y`; each spawns a token-based cloudflared tunnel). The
CDPA dashboard mirrors that pattern as a systemd unit:

```sh
# deploy/a5/cdpa-hport.service
ExecStart=/usr/bin/hport 9224 -s cdpa-a5 -y
```

Verify: `curl -fsS https://cdpa-a5.hcu-lab.me` returns the dashboard HTML.

Known issue at deploy time (2026-12-14): freshly registered hport tunnels can
return `503 Service unavailable` from the edge for a while after registration
(the connector, DNS CNAME target, and audit all agree on the same healthy
tunnel; a same-day test tunnel from g8 routed immediately). The unit keeps
retrying via `Restart=always`; re-check with the curl above. If it stays 503,
`systemctl restart cdpa-hport` re-registers the tunnel and DNS.

## 8. g8 cutover

The local g8 CDPA stack is deprecated and was stopped as part of the cutover:

```sh
pm2 stop playwright-cdpa-worker hport-cdpa playwright-dashboard \
  playwright-dashboard-api playwright-browser playwright-display
```

After stopping, the g8 profile was rsynced once more (final delta) so a5
carries the latest login state; browser units were restarted to pick it up.

## 9. Evidence

```sh
ssh a5-docker 'systemctl is-active cdpa-browser-a cdpa-browser-b cdpa-browser-watchdog cdpa-worker cdpa-dashboard cdpa-hport'
ssh a5-docker 'curl -fsS http://127.0.0.1:9202/json/version; curl -fsS http://127.0.0.1:9212/json/version'
ssh a5-docker 'journalctl -u cdpa-worker -n 50 --no-pager'   # browser attachment lines
ssh a5-docker 'curl -fsS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:9224/'
ssh a5-docker 'curl -fsS -o /dev/null -w "%{http_code}\n" https://cdpa-a5.hcu-lab.me'
ssh a5-docker 'cd /opt/cdpa && .venv/bin/python deploy/a5/cdpa-verify.py'  # titles + screenshots
ssh a5-docker 'cat /opt/cdpa/.runtime/challenge-events.log'   # challenge-log state
```

Expected: all units `active`; CDP version JSON from both browsers; worker log
showing endpoint attachment; dashboard answering on 9224; public URL serving
the dashboard; screenshots under `/opt/cdpa/.runtime/evidence/` with no
challenge pages.

## 10. Constraints honored

- Additive repo changes only: `deploy/` is new; `cdpa_config.py` gains env
  overrides with fallback to file values; new test file only.
- Existing tests unchanged and passing.
- Container's existing services (strata, voicebot, pm2 apps, tunnels) untouched.