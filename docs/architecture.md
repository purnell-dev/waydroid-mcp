# Architecture

## Goal

Let an agent **see** and **act** on a Waydroid Android UI: screenshot → decide → tap/swipe/type, with a path to install Play Store apps for a real PoC.

## Environment assumption

**Waydroid on Fedora** only. Connectivity to that host is external configuration (SSH/VPN/tunnel/etc.), not part of the core design. See `.env.example`.

## Layers

1. **Operator / viewer** — human-facing stream of frames + optional manual override (`ui/`, default control port **8765**).
2. **Agent loop** — vision/policy → action schema → calls control HTTP.
3. **MCP server** — FastMCP tools over Streamable HTTP / stdio (`mcp_server/`), same driver as HTTP.
4. **Control plane** — `control/driver.py` primitives on the Waydroid host:
   - `screenshot` → PNG/JPEG bytes (`wm size` metadata)
   - `tap` / `long_press` / `swipe` / `drag` / `scroll` / `type_text` / `keyevent`
   - helper APK: `ui_tree`, `wait_for_element`, UTF-8 type, clipboard (`uiautomator` is not used)
   - `set_mock_location` (Android 13 test providers; Waydroid has no GNSS)
5. **Runtime** — Waydroid session on Fedora; ADB into the Android container; user systemd (headless Weston **or** GNOME `wayland-0`, preflight, freeze, optional mock location).

## Action schema

Canonical JSON Schema: [`control/schema.json`](../control/schema.json).

Example envelope:

```json
{"op":"screenshot"}
{"op":"tap","x":120,"y":480}
{"op":"swipe","x1":100,"y1":800,"x2":100,"y2":200,"duration_ms":300}
{"op":"type","text":"hello"}
{"op":"keyevent","code":3}
```

Higher-level skills can wrap these later; the control plane guarantees the primitives.

## Play Store

PoC needs GAPPS / Play Store on the Waydroid image. Unblock install path on Fedora+Waydroid; app install + match play is the integration test.
