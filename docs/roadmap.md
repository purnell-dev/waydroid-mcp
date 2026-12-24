# Engineering roadmap

Prioritized improvements for Waydroid computer-use (Fedora + Waydroid 1.6.x +
Android 13 / LineageOS 20 GApps). This document is host-agnostic: no lab IPs,
hostnames, tokens, or personal addresses.

Production evidence comes from live multi-agent use against a real Waydroid
guest (not the tic-tac-toe PoC). Highest-friction failures were: `scroll`
landing in app headers, agents sleeping 6–10s after `launch_app`, location-gated
apps hanging with no GNSS, and GNOME hosts that already own `wayland-0`.

## Priority key

| Tier | Meaning |
|------|---------|
| **P0** | Unblocks live agents on real apps. Ship with unit tests. |
| **P1** | Next wave: token cost, inspectability, install/resilience, CI. |
| **P2** | Quality / convenience once P1 is in place. |

Do not put app-specific logic in `control/`. Keep MCP tool signatures backward
compatible (additive kwargs and new tools only). Do not bake topology into
units: `$HOME/waydroid-computer-use` and `$HOME/.config/waydroid-computer-use.env`
stay the install paths.

---

## P0 — shipped in this wave

### 1. `scroll` inner-viewport margins

**Problem:** `scroll(direction="up")` used `center ± (distance/2) * axis`, so a
default 0.6 gesture started around 20% of the axis (and ~10% at larger
distances). On real apps that lands in the status bar or a collapsed `Toolbar` /
`AppBarLayout`; Android eats the gesture and the list does not move.

**Fix:** `scroll_gesture_points` clamps endpoints to the inner 25%–75% of the
target rect (full `wm size` by default). `distance` is still a fraction of the
full axis, but travel is clamped to the inner span — so the default 0.6 scroll
is a full 25%–75% swipe, never a header swipe. Portrait (1080×1888) and
landscape (1920×1080) are covered by unit tests.

Optional targeting (additive, default off):

- `text` / `content_desc` / `resource_id` — same matcher as `tap_element`
- `use_largest_scrollable=True` — largest `scrollable` node from `ui_tree`;
  helper-down falls back to the full viewport

Existing MCP signature `scroll(direction, distance=0.6)` is unchanged.

### 2. `wait_for_element`

**Problem:** After `launch_app` or a navigation tap, agents guessed 6–10s sleeps.
That is both slow and racy (cold starts vs cached activities).

**Fix:** `wait_for_element` polls `ui_tree` with `timeout_ms` (default 10s, cap
120s) and `poll_interval_ms` (default 250ms). Matcher and
interactive-then-full-tree fallback are shared with `tap_element`. Prefer this
over `time.sleep`.

### 3. Generic `set_mock_location`

**Problem:** Waydroid has no GNSS hardware. `location_mode=3` is not enough;
Play-services and many apps sit on a loading spinner forever.

**Fix:** Driver + MCP tool `set_mock_location(latitude, longitude, accuracy=5)`
using Android 13 `cmd location providers` (`gps`, `network`, `fused` test
providers) and `appops set 2000 android:mock_location allow`. Coordinates are
**required** — nothing in tree is a real user address.

Systemd user template `waydroid-mock-location.{sh,service}` loops on
`MOCK_LAT` / `MOCK_LON` / `MOCK_ACCURACY` / `MOCK_INTERVAL` from
`~/.config/waydroid-computer-use.env`. Defaults are Null Island (`0.0,0.0`);
comments mention San Francisco as a public example only.

### 4. GNOME `wayland-0` (non-headless) deploy option

**Problem:** Headless Weston (`wayland-waydroid`) is correct for a dedicated
kiosk host. On a GNOME laptop, Mutter already owns `wayland-0`; starting Weston
anyway fights the session.

**Fix:** `waydroid-session-gnome.service` + start script:

- `ExecStartPre` waits for `$XDG_RUNTIME_DIR/wayland-0`
- sets `persist.waydroid.width` / `persist.waydroid.height` (defaults 1080×1920)
- `Conflicts=` the Weston + headless session units
- same env file path as the rest of the stack

Pick **one** compositor path (Weston *or* GNOME), then enable preflight /
control / MCP as before.

---

## P1 — next wave

### Compact, LLM-friendly `ui_tree`

`ui_tree(interactive_only=True)` is already the right default, but each node
still carries `bounds`, `center`, `cx`/`cy`, class names, and empty strings.
A 50-node Settings dump burns context. Add an optional `format="compact"`
(or `fields=`) that emits `index, text|desc, id, [cx,cy]` lines, plus a
`max_nodes` cap and truncation marker. Keep the full JSON as `format="json"`.
This is the highest-leverage token-cost fix; it does **not** require an APK
rebuild if we compact in Python.

### `app_info` / richer package inspection

`list_apps` (`pm list packages -3`) exists. Agents still cannot answer “is
this the Play Store build?”, “who installed it?”, “what is the launcher
activity?” without scraping `logcat`. Add `app_info(package)` from
`dumpsys package` (versionName, versionCode, installer, enabled, exported
launcher activity via the existing `parse_launcher_component` path). Keep
`list_apps` signature as-is.

### Split APK sideloading

`install_apk` is `adb install -r -g <path>`. Play Store / Aurora / XAPK drops
are `base.apk` + `split_*.apk`. Add `install_apks(paths: list[str])` wrapping
`adb install-multiple -r -g`, and a small helper that expands a directory of
splits. Do not guess a personal download path.

### Helper APK accessibility / window improvements

Keep this PR off `helper-apk/` so deploys do not wait on a Gradle rebuild.
Next APK increment (when needed):

- Include `windowId` / window title on nodes (Activity Embedding / two-pane
  Settings still surprises agents even after walking every
  `TYPE_APPLICATION` window).
- Surface `hint`, `selected`, `focused`, `drawingOrder`.
- Optional screenshot of a single node bounds (debug).
- IME visibility (`input_method`) so `type_text` can wait for the keyboard.

Unit-test Geometry / UiWindows without the SDK, as today.

### Multi-device / ADB reconnect resilience

`recover("reconnect_adb")` and preflight `adb connect` work for a single
guest. Remaining gaps:

- Guest IP change after `waydroid session` restart leaves `ADB_SERIAL` stale
  until process restart. Re-read `waydroid status` on `adb_offline` /
  `adb_none` inside `require_device` (bounded, once per call).
- Multiple `device` rows: prefer configured serial, else the Waydroid guest
  IP, else first `device` (already the health path).
- Helper `adb forward` dies silently after adbd restart — `ensure_helper_forward`
  is already called from `helper_health`; call it from `ui_tree` after a
  connection error too.

### CI test workflow

There is no `.github/workflows` today. Add a Python 3.11 `pytest` job (and
`agent/` vitest + `ui/` typecheck as separate jobs) on pull request. Do not
require an Android emulator in CI; driver tests are fully faked. Optional
later: a manual `workflow_dispatch` smoke against a self-hosted Waydroid
runner (still no secrets in logs).

---

## P2 — later

| Item | Why it waits |
|------|----------------|
| Optional `wait_for` on `launch_app` | `wait_for_element` is the right primitive; auto-wait would hide timeouts and change an existing tool. |
| HTTP `/action` for wait / mock / scroll-target | Viewer + agent loop use the 5-op schema. MCP is the agent surface; expand schema only when the viewer needs it. |
| Auto-detect Weston vs GNOME | Easy to get wrong (empty `wayland-0` during login). Keep explicit units. |
| `list_packages` alias | `list_apps` already does this. |
| Clipboard without helper | `cmd clipboard` is unimplemented on this image; needs APK or a privileged service. |
| Freeze/unfreeze from MCP without sudo | Already documented; host sudoers is ops, not code. |
| Eval suite of live app tasks | Valuable, but belongs in `agent/` with recorded fixtures, not in `control/`. |

---

## Constraints (standing)

- **Public-safe:** no private hostnames, LAN IPs, tokens, secrets, or personal
  addresses in git. Tests use RFC 5737 (`192.0.2.0/24`) documentation addresses.
- **No APK rebuild in Python/docs/systemd PRs** unless the bug is unreachable
  from the driver.
- **Do not break** `$HOME/waydroid-computer-use`,
  `$HOME/.config/waydroid-computer-use.env`, or existing MCP tool defaults.
- Control plane stays app-agnostic. PoC policy lives under `agent/src/poc/`.
