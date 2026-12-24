# Waydroid MCP server

Official Python [`mcp`](https://github.com/modelcontextprotocol/python-sdk) FastMCP server. Tools call [`control/driver.py`](../control/driver.py) directly (no HTTP hop).

## Transports

| Transport | Default | Auth |
|-----------|---------|------|
| Streamable HTTP | `127.0.0.1:8766` (`/mcp`) | **Required** `Authorization: Bearer <WAYDROID_MCP_TOKEN>` (fail closed) |
| stdio | `--transport stdio` | none (local process) |

Disable HTTP auth only for local experiments: `--no-auth` or `WAYDROID_MCP_AUTH_DISABLED=1`.

```bash
pip install -e '.[dev]'
export WAYDROID_MCP_TOKEN=...   # required for HTTP
python -m mcp_server --transport streamable-http --host 127.0.0.1 --port 8766
python -m mcp_server --transport stdio
```

## Tools

**Observe:** `health`, `device_state`, `screenshot(format="jpeg", max_width=720, quality=80)` (always kept under the 1 MiB Streamable HTTP SSE limit), `ui_tree(interactive_only=True)`, `wait_for_element(text|content_desc|resource_id, timeout_ms=10000, poll_interval_ms=250)`

**Act** (optional `settle_ms`, `return_screenshot`): `tap`, `long_press`, `tap_element`, `swipe`, `drag`, `scroll`, `type_text`, `keyevent`

`scroll` stays inside the inner 25%–75% of the target rect so it does not start in a status bar / app header. Optional `text` / `content_desc` / `resource_id` / `use_largest_scrollable` target a container from `ui_tree`. Default `scroll(direction, distance=0.6)` is unchanged.

Prefer `wait_for_element` over sleeping after `launch_app` or navigation (same matcher + full-tree fallback as `tap_element`; timeout capped at 120s).

**Lifecycle:** `list_apps`, `launch_app`, `force_stop`, `open_url`, `install_apk`, `uninstall_app`, `clipboard_get`, `clipboard_set`, `logcat`, `recover`, `set_mock_location(latitude, longitude, accuracy=5)`

`set_mock_location` uses Android 13 `cmd location` test providers (`gps`, `network`, `fused`) plus `appops set 2000 android:mock_location allow`. Pass coordinates explicitly; Waydroid has no GNSS.

`screenshot` returns MCP image content plus JSON metadata (`wm_width` / `wm_height` from `wm size`, never Weston output size). `ui_tree` / clipboard / Unicode typing / `wait_for_element` need the helper APK; `uiautomator` is not used.
