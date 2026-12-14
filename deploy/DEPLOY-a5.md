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
- Missing and installed by this deployment: uv, python 3.12 (uv-managed), google-chrome-stable

## 1. Container prerequisites

```sh
# uv (installs to /root/.local/bin)
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"
uv python install 3.12

# google-chrome-stable from Google's own package feed
wget -q -O /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
apt-get update && apt-get install -y /tmp/chrome.deb
google-chrome-stable --version
```

xvfb is kept as-is (preinstalled).

## 2. Repository

```sh
git clone https://github.com/Hiroshimeow/playwright-auto.git /opt/cdpa
cd /opt/cdpa
UV_PYTHON=3.12 uv sync
```

## 3. Browser profile seed

ChatGPT login state is carried over from g8 by rsync over ssh:

```sh
rsync -a --exclude 'Singleton*' \
  ~/Workspace/playwright-profile/ \
  a5-docker:/root/Workspace/playwright-profile/
```

`Singleton*` locks are excluded so a stale lock from the source machine cannot
block Chrome. The profile lives at `/root/Workspace/playwright-profile`.

## 4. systemd units

Unit files and start scripts live in `deploy/a5/` of this repo and are
installed into the container as follows:

```sh
cp /opt/cdpa/deploy/a5/*.service /etc/systemd/system/
chmod +x /opt/cdpa/deploy/a5/*.sh
systemctl daemon-reload
systemctl enable --now cdpa-browser cdpa-worker cdpa-dashboard
```

- **cdpa-browser** — runs `deploy/a5/cdpa-browser-start.sh`: Xvfb on `:100`
  plus `google-chrome-stable --remote-debugging-port=9222
  --user-data-dir=/root/Workspace/playwright-profile --no-first-run
  --disable-dev-shm-usage`, then opens the default URL through CDP exactly
  like `scripts/browser-gui.sh` does (no g8-only WARP proxy flags). Xvfb is
  killed with Chrome via the unit cgroup.
- **cdpa-worker** — `python -m playwright_auto.cdpa_worker --repository
  /opt/cdpa --config cdpa.yaml` from `/opt/cdpa/.venv`.
- **cdpa-dashboard** — runs `deploy/a5/cdpa-dashboard-start.sh`: the
  interactive dashboard (port 9224 from `cdpa.yaml`) and the dashboard API
  (port 9225) as one unit; if either exits, the unit restarts.

All three units use `Restart=always`, journal logging (systemd default), and
`WantedBy=multi-user.target`. Existing container services (strata, voicebot,
etc.) are untouched.

## 5. CDP endpoint mapping (9222 vs 9202)

`cdpa.yaml` ships two browser bindings:

- `browser.cdp_url = http://127.0.0.1:9222` — the main ChatGPT browser.
- `retrospective.evolution_browser_endpoint_id = http://127.0.0.1:9202` — a
  dedicated second browser for self-evolution tasks on g8.

`src/playwright_auto/cdpa_config.py` now resolves both through environment
overrides, so deployments are config/env driven instead of hardcoded:

- `CDPA_CDP_URL` overrides `browser.cdp_url`; the override also flows into
  the seeded endpoint registry so `config.cdp_url` and the legacy endpoint
  address never disagree.
- `CDPA_EVOLUTION_BROWSER_ENDPOINT_ID` overrides
  `retrospective.evolution_browser_endpoint_id`.

a5-docker runs a **single** browser, so `cdpa-worker.service` sets both to
`http://127.0.0.1:9222`: evolution tasks bind to the same endpoint instead of
waiting on a nonexistent 9202 browser. Tests:
`tests/test_cdpa_config_env_overrides.py`.

## 6. Deployed config tweak

`/opt/cdpa/cdpa.yaml` on the container adds `/opt/cdpa` to
`repositories.allowed_roots` (the packaged values are g8 Windows paths).
Without this, task creation with `repository=/opt/cdpa` is rejected by the
worker's allowed-roots check. This is a container-side edit; the repo config
is unchanged.

## 7. Evidence

```sh
ssh a5-docker 'systemctl is-active cdpa-browser cdpa-worker cdpa-dashboard'
ssh a5-docker 'curl -fsS http://127.0.0.1:9222/json/version'
ssh a5-docker 'journalctl -u cdpa-worker -n 50 --no-pager'   # browser attachment lines
ssh a5-docker 'curl -fsS -o /dev/null -w "%{http_code}\n" http://127.0.0.1:9224/'
```

Expected: all three units `active`; CDP version JSON from Chrome; worker log
showing the browser endpoint attached; dashboard answering on 9224.

## 8. Constraints honored

- g8 pm2 stack keeps running untouched (parallel validation).
- Additive repo changes only: `deploy/` is new; `cdpa_config.py` gains env
  overrides with fallback to file values; new test file only.
- Existing tests unchanged and passing.