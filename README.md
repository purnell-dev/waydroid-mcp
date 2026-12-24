# waydroid-mcp

**Computer-use for [Waydroid](https://waydro.id/) on Fedora**: see the Android screen, tap/swipe/type, and drive apps from an agent, MCP client, or a human operator UI.

This repo is a **general** control stack (shared Python driver → HTTP API + FastMCP + viewer). It is **not** a tic-tac-toe product — a Play Store → tic-tac-toe → win path exists only as a **PoC done flag**.

## Assumptions

- **Waydroid on Fedora** is the only environment assumption.
- How you reach that host (SSH, VPN, LAN, reverse tunnel, …) is **your** deployment concern. Configure it; do not bake lab topology into this repo.

Verified against Fedora + Waydroid 1.6.x + Android 13 / SDK 33 LineageOS 20 GApps:

- `uiautomator dump` is **broken** on this image — UI trees come from the helper APK, not uiautomator.
- `cmd clipboard` is unimplemented; Unicode/`adb input text` is mangled by LatinIME — use the helper APK for UTF-8 typing and clipboard.
- `ro.adb.secure=1`: after session start, `adb connect` stays `unauthorized` until the host `~/.android/adbkey.pub` is in guest `/data/misc/adb/adb_keys` (`0640 root:shell`). Preflight does this idempotently.
- `wm size` (e.g. 1080×1888) and PNG dimensions are the coordinate space, **not** Weston `--width/--height`.
- Live freeze path: `/sys/fs/cgroup/lxc.payload.waydroid/cgroup.freeze`.

## Architecture

```mermaid
flowchart LR
  UI[Operator / viewer UI] --> API[Control HTTP API]
  Loop[Agent loop] --> API
  MCP[MCP clients] --> FastMCP
  FastMCP --> Driver
  API --> Driver
  Driver -->|ADB + helper APK| WD[Waydroid Android]
```

| Layer | Path | Role |
|-------|------|------|
| **Driver** | `control/driver.py` | ADB, freeze, `wm size`, input, apps, helper loopback |
| **Control HTTP** | `control/http_server.py` | `/health`, `/frame`, `/actions`, `/action` (schema-validated) |
| **MCP** | `mcp_server/` | FastMCP Streamable HTTP (`127.0.0.1:8766`) + stdio |
| **Helper APK** | `helper-apk/` | AccessibilityService + loopback HTTP (`127.0.0.1:8768`) |
| **Agent** | `agent/` | TypeScript loop + `HttpControlBackend` |
| **Viewer** | `ui/` | Vite/React operator UI (default API `http://localhost:8765`) |
| **Deploy** | `deploy/systemd/` | Headless Weston **or** GNOME `wayland-0`, session, preflight, control, MCP, optional mock location |

Canonical HTTP action shapes: [`control/schema.json`](./control/schema.json)  
(`screenshot` / `tap` / `swipe` / `type` / `keyevent`)

## Quickstart

### 1. Configure

```bash
cp .env.example .env
# Set WAYDROID_SSH_* if you use scripts/ssh-waydroid.sh
# Set CONTROL_* / WAYDROID_MCP_TOKEN / ADB* as needed
```

Optional SSH helper (no hardcoded hosts):

```bash
./scripts/ssh-waydroid.sh
```

### 2. On the Fedora host: ADB + Waydroid

Install `android-tools`, start headless Weston + a Waydroid session (or enable the user systemd units below). Guest IP typically appears ~40s after `waydroid session start`. Authorize ADB (preflight) then `adb devices` should show `device`.

### 3. Python package (driver + MCP)

```bash
python3 -m pip install -e '.[dev]'
python3 -m pytest
```

### 4. Control HTTP API

```bash
export CONTROL_HOST=127.0.0.1
export CONTROL_PORT=8765
python3 control/http_server.py
```

| Method | Path | Notes |
|--------|------|--------|
| `GET` | `/health` | `{ ok, adb, reason? }` |
| `GET` | `/frame` | PNG screenshot (`X-Frame-Width/Height` from PNG / `wm size`) |
| `GET` | `/actions` | `{ actions: [{id, ts, op, ...}] }` |
| `POST` | `/action` | Body matching `control/schema.json`; 400 on invalid input |

CLI wrappers: [`control/adb_primitives.sh`](./control/adb_primitives.sh)

### 5. MCP server

```bash
export WAYDROID_MCP_TOKEN=  # required for HTTP (fail closed)
python3 -m mcp_server --transport streamable-http --host 127.0.0.1 --port 8766
python3 -m mcp_server --transport stdio
```

See [`mcp_server/README.md`](./mcp_server/README.md). Live smoke: `python3 scripts/smoke_mcp.py`.

### 6. Viewer UI

```bash
cd ui
cp .env.example .env   # VITE_API_BASE=http://localhost:8765
npm install
npm run dev
```

Contract: [`ui/docs/http-contract.md`](./ui/docs/http-contract.md)

### 7. Agent loop

```bash
cd agent
npm install
npm test && npm run build
```

Point `HttpControlBackend` at your control base URL (`CONTROL_BASE_URL`). See [`docs/agent-loop.md`](./docs/agent-loop.md).

### 8. Helper APK (UI tree / UTF-8 / clipboard)

```bash
cd helper-apk
./gradlew :app:assembleDebug :app:testDebugUnitTest
# APK: app/build/outputs/apk/debug/app-debug.apk
```

Needs Android SDK 33. Documented in [`helper-apk/README.md`](./helper-apk/README.md). Preflight installs and enables the AccessibilityService when that APK path exists.

### 9. Unattended (user systemd)

See [`docs/ops-runbook.md`](./docs/ops-runbook.md). Units: **headless Weston** (`wayland-waydroid`) **or** **GNOME `wayland-0`** → session → preflight (ADB keys + helper) → control HTTP + MCP, plus keep-unfrozen + healthcheck. Optional `waydroid-mock-location` for location-gated apps (generic `MOCK_LAT`/`MOCK_LON` only).

## PoC (flag only)

**Done flag:** install a tic-tac-toe game from the Play Store and win a match via the stack.

Implementation lives under **`agent/src/poc/`** (`TicTacToePocPolicy`) and [`docs/poc-tic-tac-toe.md`](./docs/poc-tic-tac-toe.md).  
**Do not** put game- or app-specific logic in `control/` — the control plane stays app-agnostic.

## Generalize constraint

- No lab IPs, hostnames, key paths, or agent names in product code/docs.
- Config via `.env` / environment variables only.
- Secrets never committed (see `.gitignore`).

## Deeper docs

| Doc | Contents |
|-----|----------|
| [`docs/architecture.md`](./docs/architecture.md) | Layers + action schema |
| [`docs/ops-runbook.md`](./docs/ops-runbook.md) | Headless Weston **or** GNOME `wayland-0`, freeze, ADB unauthorized, mock location, units |
| [`docs/roadmap.md`](./docs/roadmap.md) | Prioritized engineering plan (P0 shipped / P1 next / P2 later) |
| [`mcp_server/README.md`](./mcp_server/README.md) | FastMCP tools + auth |
| [`helper-apk/README.md`](./helper-apk/README.md) | Companion AccessibilityService |
| [`docs/community-survey.md`](./docs/community-survey.md) | Mobile GUI agents, scrcpy, GAPPS paths |
| [`docs/agent-loop.md`](./docs/agent-loop.md) | Agent loop design |
| [`docs/poc-tic-tac-toe.md`](./docs/poc-tic-tac-toe.md) | PoC policy notes |
| [`control/README.md`](./control/README.md) | Primitives + HTTP |
| [`ui/README.md`](./ui/README.md) | Viewer |

## License

MIT — see [`LICENSE`](./LICENSE).
