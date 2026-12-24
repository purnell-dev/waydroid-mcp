# Control primitives

Reliable, scriptable actions against the Waydroid Android UI.

Shared driver: [`driver.py`](./driver.py) (ADB + optional helper APK). HTTP and MCP both call it.

MCP-only helpers on the same driver (not in the 5-op HTTP schema): `wait_for_element` (poll `ui_tree`), `set_mock_location` (Android 13 test providers), and `scroll` inner-viewport targeting. See [`docs/roadmap.md`](../docs/roadmap.md).

## HTTP API

```bash
export CONTROL_HOST=127.0.0.1
export CONTROL_PORT=8765
# optional: ADB_SERIAL=...
python3 control/http_server.py
```

| Method | Path | Notes |
|--------|------|--------|
| GET | `/health` | `{ok, adb, reason?}` — deep probe; `adb_unauthorized` / `container_frozen` |
| GET | `/frame` | `image/png` plus `X-Frame-Width/Height/Ts` from PNG / `wm size` |
| GET | `/actions` | `{actions:[{id,ts,op,...}], catalog}` — viewer action log |
| POST | `/action` | body = `schema.json`; 400 on invalid coords/text/ops |

Bind defaults to loopback. CORS default `*`; override with `CONTROL_CORS`.

Coordinates are **`wm size` / PNG pixels**, never Weston `--width/--height`.

## CLI

- `adb_primitives.sh` — thin wrappers; expects `adb` with a device online.

Canonical action JSON Schema: [`schema.json`](./schema.json).
