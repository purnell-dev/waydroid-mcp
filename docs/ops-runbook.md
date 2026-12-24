# Ops runbook — Waydroid control HTTP + MCP

Operational notes for running the stack against a Waydroid (Fedora) host. Keep this document **host-agnostic**: no lab IPs, hostnames, or LAN topology.

## Incident post-mortem (loss of control / visibility)

Failure modes that repeatedly made computer-use consumers lose the stack:

### A) Connection refused on `:8765`

**Symptom:** `curl` to control HTTP fails with connection refused. Reverse SSH / host ping may still look fine.

**Root cause:** Control was started as an ad-hoc `nohup`/manual process. After a Waydroid session restart, reboot, or crash, nothing brought it back. ADB often also had no attached device until an explicit `adb connect`.

**Fix:** Run **Weston → session → preflight → control/MCP** under user systemd (`Restart=always` where appropriate). Preflight waits up to 90s for the guest IP, injects `adbkey.pub`, and connects ADB. The **healthcheck timer** restarts control when local `/health` is unreachable — but **not** when the body is `adb_unauthorized` or `container_frozen`.

### B) `/health` green but `/frame` / `/action` hang

**Symptom:** `/health` returns `ok:true` / `adb: device`, but `/frame` and `/action` hang with no body.

**Root cause:** Waydroid’s default `suspend_action = freeze` freezes the LXC payload on idle/screen-off. ADB TCP can still report `device`, so a shallow `get-state` looks healthy while `screencap`/`input` block forever.

**Fix (code):** Deep `/health` probe (`adb shell echo ok` with timeout) plus timeouts on all ADB ops (`504` `adb_timeout` instead of hanging). MCP `health` / `device_state` share the same driver.

**Fix (host):** Stay-on settings, and the **keep-unfrozen** timer that clears `cgroup.freeze` when set. Live path while running: `/sys/fs/cgroup/lxc.payload.waydroid/cgroup.freeze` (root-owned).

### C) Session needs a compositor

`waydroid session start` needs a Wayland display. On headless hosts, start Weston (`--backend=headless --renderer=pixman`) **before** the session. Control cannot recover a missing Android session by itself.

Weston `--width/--height` is **not** the tap coordinate space. Use `adb shell wm size` and PNG dimensions (this image reports `1080x1888` even when Weston is 1080×1920).

### D) `adb connect` stays `unauthorized`

**Symptom:** Guest IP is up, `adb connect <ip>:5555` shows `unauthorized`. `ro.adb.secure=1` and `auto_adb = False`.

**Fix:** Idempotently append host `~/.android/adbkey.pub` to guest `/data/misc/adb/adb_keys`, `chown root:shell`, `chmod 0640`, restart `adbd`, reconnect. `waydroid-preflight.sh` does this via `sudo -n waydroid shell -- …` (`--` is required on Waydroid 1.6.3 so `sh -c` is not parsed as CLI flags). The CLI may still exit 1 on Fedora 44 even when the guest command succeeded; preflight uses `|| true` and verifies via `adb get-state`. Keep keys off git.

### E) No UI tree / Unicode typing

`uiautomator dump` is broken on LineageOS 20 GApps (`Launcher.main` missing). `cmd clipboard` is unimplemented. Build and install `helper-apk/`, enable its AccessibilityService; preflight will `pm install -r -g` and `settings put secure` when an APK path is present.

## Deploy hardened stack (recommended)

Templates live under `deploy/systemd/`. Copy env you need to `$HOME/.config/waydroid-computer-use.env` (never commit secrets). `loginctl enable-linger` for the session user is recommended.

| File | Role |
|------|------|
| `waydroid-weston-start.sh` / `.service` | Headless Weston + pixman; `WESTON_WIDTH/HEIGHT`, `WAYLAND_DISPLAY=wayland-waydroid` |
| `waydroid-session.service` | `waydroid session start` against the Weston socket |
| `waydroid-session-gnome-start.sh` / `.service` | **Alternative:** GNOME/Mutter `wayland-0` (non-headless). Conflicts with Weston + headless session. Waits for `$XDG_RUNTIME_DIR/wayland-0`, sets `persist.waydroid.width`/`height` |
| `waydroid-preflight.sh` / `.service` | Wait ≤90s for guest IP, adb_keys, `adb connect`, helper APK |
| `waydroid-control-start.sh` / `.service` | Reconnect ADB, exec control HTTP (`127.0.0.1:8765`) |
| `waydroid-mcp-start.sh` / `.service` | FastMCP Streamable HTTP (`127.0.0.1:8766`); requires `WAYDROID_MCP_TOKEN` |
| `waydroid-mock-location.sh` / `.service` | Optional: loop `cmd location` test providers. `MOCK_LAT`/`MOCK_LON`/`MOCK_ACCURACY`/`MOCK_INTERVAL` (defaults `0.0,0.0`) |
| `waydroid-control-healthcheck.sh` / `{service,timer}` | Restart control if `/health` unreachable; skip unauthorized/frozen |
| `waydroid-keep-unfrozen.sh` / `{service,timer}` | Clear LXC `cgroup.freeze` when frozen |

```bash
mkdir -p "$HOME/bin" "$HOME/.config/systemd/user"

install -m 0755 deploy/systemd/waydroid-weston-start.sh "$HOME/bin/"
install -m 0755 deploy/systemd/waydroid-session-gnome-start.sh "$HOME/bin/"
install -m 0755 deploy/systemd/waydroid-preflight.sh "$HOME/bin/"
install -m 0755 deploy/systemd/waydroid-control-start.sh "$HOME/bin/"
install -m 0755 deploy/systemd/waydroid-mcp-start.sh "$HOME/bin/"
install -m 0755 deploy/systemd/waydroid-mock-location.sh "$HOME/bin/"
install -m 0755 deploy/systemd/waydroid-control-healthcheck.sh "$HOME/bin/"
install -m 0755 deploy/systemd/waydroid-keep-unfrozen.sh "$HOME/bin/"

install -m 0644 deploy/systemd/waydroid-weston.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-session.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-session-gnome.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-preflight.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-control.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-mcp.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-mock-location.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-control-healthcheck.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-control-healthcheck.timer "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-keep-unfrozen.service "$HOME/.config/systemd/user/"
install -m 0644 deploy/systemd/waydroid-keep-unfrozen.timer "$HOME/.config/systemd/user/"

systemctl --user daemon-reload
# Headless host (default): Weston + session.
systemctl --user enable --now waydroid-weston.service
systemctl --user enable --now waydroid-session.service
# GNOME laptop (instead of the two lines above):
# systemctl --user enable --now waydroid-session-gnome.service
systemctl --user enable --now waydroid-preflight.service
systemctl --user enable --now waydroid-control.service
systemctl --user enable --now waydroid-mcp.service
systemctl --user enable --now waydroid-control-healthcheck.timer
systemctl --user enable --now waydroid-keep-unfrozen.timer
# Optional, location-gated apps (set MOCK_LAT/MOCK_LON in the env file first):
# systemctl --user enable --now waydroid-mock-location.service
```

The launchers assume the repo at `$HOME/waydroid-computer-use`. Override with `WAYDROID_REPO` / `CONTROL_SCRIPT` in `~/.config/waydroid-computer-use.env` or a drop-in.

Passwordless `sudo -n waydroid shell` and `sudo -n tee` on the freeze file are required for preflight keys and unfreeze.

MCP HTTP **fails closed** without `WAYDROID_MCP_TOKEN` (do not put the token in git).

## Manual recovery

**Unfreeze LXC payload:**

```bash
sudo lxc-unfreeze -P /var/lib/waydroid/lxc -n waydroid
# or:
echo 0 | sudo tee /sys/fs/cgroup/lxc.payload.waydroid/cgroup.freeze
```

MCP tool: `recover("unfreeze")` / `recover("reconnect_adb")` / `recover("restart_session")`.

**Restart control only:**

```bash
systemctl --user restart waydroid-control.service
```

**Headless session pattern (Weston 15):**

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
weston --backend=headless --renderer=pixman --width=1080 --height=1920 --socket=wayland-waydroid &
export WAYLAND_DISPLAY=wayland-waydroid
waydroid session start
```

**GNOME / Mutter (`wayland-0`, non-headless):** do **not** start Weston. Wait for
the desktop socket, size the Android window, then start the session. The user
unit `waydroid-session-gnome.service` does this (`Conflicts=` the Weston path).

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export WAYLAND_DISPLAY=wayland-0
# block until Mutter is up
while [[ ! -S "$XDG_RUNTIME_DIR/wayland-0" ]]; do sleep 1; done
waydroid prop set persist.waydroid.width 1080    # or WESTON_WIDTH / WAYDROID_WIDTH
waydroid prop set persist.waydroid.height 1920
waydroid session start
```

A size change may need a session restart to take effect. `wm size` (not the
Wayland output size) remains the tap coordinate space.

**Mock location (location-gated apps):** Waydroid has no GNSS. Enable the
optional user unit after setting generic coordinates in
`~/.config/waydroid-computer-use.env` (never commit real addresses):

```bash
# ~/.config/waydroid-computer-use.env  (gitignored)
# MOCK_LAT=0.0
# MOCK_LON=0.0
# Example only: San Francisco
# MOCK_LAT=37.7749
# MOCK_LON=-122.4194
# MOCK_ACCURACY=5
# MOCK_INTERVAL=5
systemctl --user enable --now waydroid-mock-location.service
```

Agents can also call MCP `set_mock_location(latitude, longitude, accuracy=5)`.

**Always-on Android tips:** `stay_on_while_plugged_in`, long `screen_off_timeout`, and/or `svc power stayon true` via `adb shell`. Prefer these plus the unfreeze timer over relying on `suspend_action` alone (`freeze` vs `stop`).

## Quick verification

```bash
python3 -m pip install -e '.[dev]'
python3 -m pytest
python3 scripts/smoke_mcp.py
curl -sS http://127.0.0.1:8765/health
curl -sS -o /tmp/frame.png -w '%{http_code} %{size_download}\n' http://127.0.0.1:8765/frame
curl -sS -X POST http://127.0.0.1:8765/action -H 'Content-Type: application/json' \
  -d '{"op":"keyevent","code":3}'
```

Frozen container → `/health` should fail fast (`adb_ops_hung` / `container_frozen`); `/frame` should **504** rather than hang. Unauthorized ADB → `/health` `503` `adb_unauthorized` (healthcheck will **not** bounce the Python process).
