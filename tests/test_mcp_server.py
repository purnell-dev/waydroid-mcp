from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import pytest

from control.driver import (
    DriverConfig,
    SCREENSHOT_SSE_EVENT_LIMIT,
    SCREENSHOT_SSE_MAX_RAW_BYTES,
    WaydroidDriver,
)
from mcp_server.auth import (
    AuthConfigError,
    BearerAuthMiddleware,
    bearer_ok,
    resolve_http_token,
)
from mcp_server.server import create_mcp, wrap_http_app
from tests.conftest import FakeHelper, FakeProc, FakeRunner, make_noise_png


EXPECTED_TOOLS = {
    "health",
    "device_state",
    "screenshot",
    "ui_tree",
    "tap",
    "long_press",
    "tap_element",
    "swipe",
    "drag",
    "scroll",
    "type_text",
    "keyevent",
    "list_apps",
    "launch_app",
    "force_stop",
    "open_url",
    "install_apk",
    "uninstall_app",
    "clipboard_get",
    "clipboard_set",
    "logcat",
    "recover",
    "wait_for_element",
    "set_mock_location",
}


def test_fail_closed_without_token() -> None:
    with pytest.raises(AuthConfigError):
        resolve_http_token(token="", disabled=False)
    with pytest.raises(AuthConfigError):
        resolve_http_token(token=None, disabled=False)
    assert resolve_http_token(token="secret", disabled=False) == "secret"
    assert resolve_http_token(token="", disabled=True) is None


def test_bearer_ok() -> None:
    assert bearer_ok("Bearer secret", "secret")
    assert not bearer_ok("Bearer no", "secret")
    assert not bearer_ok("secret", "secret")
    assert not bearer_ok("Bearer secretx", "secret")


async def _invoke_asgi(app: Any, *, authorization: str | None) -> tuple[int, bytes]:
    status_box: dict[str, int] = {}
    body = bytearray()
    headers = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode("latin1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 8766),
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            status_box["status"] = int(message["status"])
        elif message["type"] == "http.response.body":
            body.extend(message.get("body") or b"")

    await app(scope, receive, send)
    return status_box["status"], bytes(body)


def test_bearer_middleware_rejects_and_allows() -> None:
    async def dummy(scope: dict[str, Any], receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    app = BearerAuthMiddleware(dummy, "s3cret")
    st, body = asyncio.run(_invoke_asgi(app, authorization=None))
    assert st == 401
    assert b"unauthorized" in body
    st, body = asyncio.run(_invoke_asgi(app, authorization="Bearer wrong"))
    assert st == 401
    st, body = asyncio.run(_invoke_asgi(app, authorization="Bearer s3cret"))
    assert st == 200
    assert body == b"ok"


def test_wrap_http_app_passthrough_without_token() -> None:
    sentinel = object()
    assert wrap_http_app(sentinel, None) is sentinel
    wrapped = wrap_http_app(sentinel, "tok")
    assert isinstance(wrapped, BearerAuthMiddleware)


def test_tool_surface(driver: WaydroidDriver) -> None:
    mcp = create_mcp(driver)
    names = {t.name for t in mcp._tool_manager.list_tools()}
    assert EXPECTED_TOOLS <= names


def _call(mcp: Any, name: str, arguments: dict[str, Any] | None = None) -> Any:
    async def _run() -> Any:
        fn = getattr(mcp, "call_tool", None)
        if fn is None:
            return await mcp._tool_manager.call_tool(name, arguments or {})
        try:
            return await fn(name, arguments or {})
        except TypeError:
            return await mcp._tool_manager.call_tool(name, arguments or {})

    return asyncio.run(_run())


def _as_dict(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        if "result" in result and isinstance(result["result"], dict) and "ok" in result["result"]:
            return result["result"]
        return result
    if isinstance(result, list):
        for item in result:
            text = getattr(item, "text", None)
            if isinstance(text, str):
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    return parsed
            if isinstance(item, str):
                try:
                    parsed = json.loads(item)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    return parsed
        return {"_raw": repr(result)}
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        inner = structured.get("result")
        if isinstance(inner, dict):
            return inner
        return structured
    content = getattr(result, "content", None)
    if content:
        return _as_dict(list(content))
    return {"_raw": repr(result)}


def test_health_and_unauthorized_via_mcp(driver: WaydroidDriver, fake_runner: FakeRunner) -> None:
    mcp = create_mcp(driver)
    body = _as_dict(_call(mcp, "health"))
    assert body.get("ok") is True
    assert body.get("adb") == "device"
    assert body.get("serial") == "192.0.2.10:5555"


def test_health_autodetects_serial_via_mcp(fake_runner: FakeRunner) -> None:
    drv = WaydroidDriver(DriverConfig(serial="", freeze_path="/nope"), runner=fake_runner)
    mcp = create_mcp(drv)
    body = _as_dict(_call(mcp, "health"))
    assert body.get("serial") == "192.0.2.10:5555"
    state = _as_dict(_call(mcp, "device_state"))
    assert state.get("serial") == "192.0.2.10:5555"

    fake_runner.devices_text = "List of devices attached\n192.0.2.10:5555\tunauthorized\n"
    fake_runner.get_state = "unauthorized\n"
    bad = WaydroidDriver(DriverConfig(serial="192.0.2.10:5555", freeze_path="/nope"), runner=fake_runner)
    mcp_bad = create_mcp(bad)
    body = _as_dict(_call(mcp_bad, "health"))
    assert body.get("ok") is False
    assert body.get("reason") == "adb_unauthorized" or body.get("error") == "adb_unauthorized"


def _screenshot_parts(result: Any) -> tuple[bytes, str, dict[str, Any]]:
    blob = list(result.content) if hasattr(result, "content") else result
    seq = blob if isinstance(blob, list) else [blob]
    image_bytes = b""
    mime = ""
    meta: dict[str, Any] = {}
    images = 0
    for item in seq:
        name = item.__class__.__name__
        itype = getattr(item, "type", None)
        if itype == "image" or name in {"Image", "ImageContent"}:
            images += 1
            mime = (
                getattr(item, "mimeType", None)
                or getattr(item, "mime_type", None)
                or mime
            )
            data = getattr(item, "data", None)
            if isinstance(data, bytes) and data:
                image_bytes = data
            elif isinstance(data, str) and data:
                pad = "=" * ((4 - len(data) % 4) % 4)
                image_bytes = base64.b64decode(data + pad)
            fmt = getattr(item, "format", None)
            if fmt and not mime:
                mime = f"image/{fmt}"
        text = item if isinstance(item, str) else getattr(item, "text", None)
        if isinstance(text, str):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and (
                "mime" in parsed or "format" in parsed or "width" in parsed
            ):
                meta = parsed
    if not mime and meta:
        mime = str(meta.get("mime") or "")
        if not mime and meta.get("format"):
            mime = f"image/{meta['format']}"
    if images == 0 and not image_bytes and not meta:
        raise AssertionError(f"screenshot tool returned no image/metadata: {result!r}")
    return image_bytes, mime, meta


def _estimate_sse_event_bytes(image_bytes: bytes, mime: str, meta: dict[str, Any]) -> int:
    """Conservative JSON-RPC Streamable HTTP SSE event size for an MCP image result."""
    b64 = base64.standard_b64encode(image_bytes).decode("ascii")
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "content": [
                {"type": "image", "data": b64, "mimeType": mime or "image/jpeg"},
                {"type": "text", "text": json.dumps(meta, separators=(",", ":"))},
            ]
        },
    }
    data = json.dumps(payload, separators=(",", ":"))
    event = f"event: message\ndata: {data}\n\n"
    return len(event.encode("utf-8"))


def test_screenshot_returns_image_and_metadata(driver: WaydroidDriver) -> None:
    mcp = create_mcp(driver)
    result = _call(mcp, "screenshot", {"format": "png"})
    raw, mime, meta = _screenshot_parts(result)
    assert raw or meta.get("format") == "png" or mime.startswith("image/")
    assert meta["wm_width"] == 1080
    assert meta["wm_height"] == 1888
    # MCP default max_width=720 still applies when only format is overridden.
    assert meta["width"] == 720
    assert meta["height"] == 1259
    full = _screenshot_parts(_call(mcp, "screenshot", {"format": "png", "max_width": None}))
    assert full[2]["width"] == 1080
    assert full[2]["format"] == "png"


def test_mcp_screenshot_default_stays_under_sse_limit(
    driver: WaydroidDriver, fake_runner: FakeRunner
) -> None:
    noise = make_noise_png(800, 800)
    assert len(noise) > 1_000_000
    fake_runner.exec_out["screencap -p"] = FakeProc(noise)
    mcp = create_mcp(driver)
    raw, mime, meta = _screenshot_parts(_call(mcp, "screenshot"))
    assert len(raw) <= SCREENSHOT_SSE_MAX_RAW_BYTES
    assert (mime or meta.get("mime")) == "image/jpeg"
    assert meta.get("format") == "jpeg"
    assert meta.get("width", 0) > 0
    assert meta.get("height", 0) > 0
    assert meta["bytes"] == len(raw)
    sse = _estimate_sse_event_bytes(raw, mime or meta.get("mime", ""), meta)
    assert sse < SCREENSHOT_SSE_EVENT_LIMIT


def test_mcp_screenshot_png_request_stays_under_sse_limit(
    driver: WaydroidDriver, fake_runner: FakeRunner
) -> None:
    noise = make_noise_png(800, 800)
    assert len(noise) > 1_000_000
    fake_runner.exec_out["screencap -p"] = FakeProc(noise)
    mcp = create_mcp(driver)
    raw, mime, meta = _screenshot_parts(
        _call(mcp, "screenshot", {"format": "png", "max_width": None})
    )
    assert len(raw) <= SCREENSHOT_SSE_MAX_RAW_BYTES
    assert (mime or meta.get("mime")) == "image/jpeg"
    assert meta.get("format") == "jpeg"
    assert meta.get("width", 0) > 0
    assert meta.get("height", 0) > 0
    assert meta["bytes"] == len(raw)
    sse = _estimate_sse_event_bytes(raw, mime or meta.get("mime", ""), meta)
    assert sse < SCREENSHOT_SSE_EVENT_LIMIT


def test_mutating_tools_and_helper(driver: WaydroidDriver, fake_runner: FakeRunner) -> None:
    fake_runner.set_shell("input", "tap", "10", "20")
    fake_runner.set_shell("input", "tap", "60", "50")
    fake_runner.set_shell("input", "swipe", "1", "2", "3", "4", "300")
    mcp = create_mcp(driver)
    tap = _as_dict(_call(mcp, "tap", {"x": 10, "y": 20}))
    assert tap.get("ok") is True
    el = _as_dict(_call(mcp, "tap_element", {"text": "Play Store"}))
    assert el.get("ok") is True
    tree = _as_dict(_call(mcp, "ui_tree", {"interactive_only": True}))
    assert tree.get("ok") is True
    typed = _as_dict(_call(mcp, "type_text", {"text": "hello"}))
    assert typed.get("ok") is True
    clip = _as_dict(_call(mcp, "clipboard_get"))
    assert clip.get("text") == "clip"
    assert _as_dict(_call(mcp, "clipboard_set", {"text": "from-mcp"}))["ok"] is True
    assert _as_dict(_call(mcp, "clipboard_get")).get("text") == "from-mcp"
    rec = _as_dict(_call(mcp, "recover", {"action": "unfreeze"}))
    assert rec.get("action") == "unfreeze"


def test_launch_app_package_only_via_mcp(driver: WaydroidDriver, fake_runner: FakeRunner) -> None:
    fake_runner.set_shell(
        "cmd",
        "package",
        "resolve-activity",
        "--brief",
        "-c",
        "android.intent.category.LAUNCHER",
        "com.android.settings",
        stdout=(
            "priority=0 preferredOrder=0 userId=0 match=0x108000\n"
            "com.android.settings/.Settings\n"
        ),
    )
    fake_runner.set_shell("am", "start", "-n", "com.android.settings/.Settings")
    mcp = create_mcp(driver)
    body = _as_dict(_call(mcp, "launch_app", {"package": "com.android.settings"}))
    assert body.get("ok") is True
    joined = [" ".join(c) for c in fake_runner.calls]
    assert any("cmd package resolve-activity" in j for j in joined)
    assert any("am start -n com.android.settings/.Settings" in j for j in joined)
    assert not any("monkey" in j for j in joined)


def test_wait_for_element_and_mock_location_via_mcp(
    driver: WaydroidDriver, fake_runner: FakeRunner
) -> None:
    mcp = create_mcp(driver)
    waited = _as_dict(_call(mcp, "wait_for_element", {"text": "Play Store", "timeout_ms": 1000}))
    assert waited.get("ok") is True
    assert waited.get("op") == "wait_for_element"
    assert waited.get("matched", {}).get("text") == "Play Store"

    loc = _as_dict(
        _call(mcp, "set_mock_location", {"latitude": 0.0, "longitude": 0.0, "accuracy": 5.0})
    )
    assert loc.get("ok") is True
    assert loc.get("providers") == ["gps", "network", "fused"]
    shells = [" ".join(c) for c in fake_runner.calls]
    assert any("appops set 2000 android:mock_location allow" in s for s in shells)

    missing = _as_dict(_call(mcp, "wait_for_element", {"timeout_ms": 50}))
    assert missing.get("ok") is False
    assert missing.get("error") == "missing_field"


def test_scroll_via_mcp_stays_in_inner_viewport(
    driver: WaydroidDriver, fake_runner: FakeRunner
) -> None:
    mcp = create_mcp(driver)
    body = _as_dict(_call(mcp, "scroll", {"direction": "up"}))
    assert body.get("ok") is True
    assert body.get("op") == "scroll"
    assert body.get("y1") >= int(1888 * 0.24)
    assert body.get("y2") <= int(1888 * 0.76)
    assert body.get("target") == "viewport"


def test_ui_tree_helper_missing_message(fake_runner: FakeRunner) -> None:
    helper = FakeHelper()
    helper.fail = True
    drv = WaydroidDriver(
        DriverConfig(serial="192.0.2.10:5555", freeze_path="/nope"),
        runner=fake_runner,
        helper_opener=helper,
    )
    mcp = create_mcp(drv)
    body = _as_dict(_call(mcp, "ui_tree"))
    assert body.get("ok") is False
    assert body.get("error") == "helper_unavailable"
    msg = (body.get("message") or body.get("detail") or "").lower()
    assert "helper" in msg
