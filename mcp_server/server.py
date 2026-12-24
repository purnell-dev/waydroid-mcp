"""FastMCP server exposing Waydroid computer-use tools."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from pathlib import Path
from typing import Any, Literal

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from control.driver import (  # noqa: E402
    AdbNotFound,
    DriverError,
    HelperUnavailable,
    SCREENSHOT_SSE_MAX_RAW_BYTES,
    Screenshot,
    WaydroidDriver,
    settle,
)
from mcp_server.auth import (  # noqa: E402
    AuthConfigError,
    BearerAuthMiddleware,
    auth_disabled_from_env,
    resolve_http_token,
)

try:
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.utilities.types import Image
except ModuleNotFoundError:  # mcp 2.x renamed FastMCP → MCPServer
    try:
        from mcp.server.mcpserver import MCPServer as FastMCP
        from mcp.server.mcpserver.utilities.types import Image
    except ImportError as e:  # pragma: no cover
        raise SystemExit(
            "The official `mcp` package is required. Install with: pip install 'mcp>=1.8'"
        ) from e

RecoverAction = Literal["unfreeze", "reconnect_adb", "restart_session"]
ImageFormat = Literal["png", "jpeg"]
ScrollDirection = Literal["up", "down", "left", "right"]

MCP_SCREENSHOT_DEFAULT_FORMAT: ImageFormat = "jpeg"
MCP_SCREENSHOT_DEFAULT_QUALITY = 80
MCP_SCREENSHOT_DEFAULT_MAX_WIDTH = 720

DEFAULT_HOST = os.environ.get("WAYDROID_MCP_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("WAYDROID_MCP_PORT", "8766"))

try:
    from mcp.types import TextContent
except ImportError:  # pragma: no cover
    TextContent = None  # type: ignore[misc, assignment]


def _image_and_json(data: bytes, fmt: str, meta: dict[str, Any]) -> list[Any]:
    """Return MCP image + JSON text without hitting pydantic Image serialization."""
    image = Image(data=data, format=fmt).to_image_content()
    payload = json.dumps(meta)
    if TextContent is not None:
        return [image, TextContent(type="text", text=payload)]
    return [image, payload]


def _err(exc: BaseException) -> dict[str, Any]:
    code = getattr(exc, "code", "error")
    return {"ok": False, "error": code, "detail": str(exc)}


def _mcp_screenshot(
    driver: WaydroidDriver,
    *,
    format: str = MCP_SCREENSHOT_DEFAULT_FORMAT,
    max_width: int | None = MCP_SCREENSHOT_DEFAULT_MAX_WIDTH,
    quality: int | None = MCP_SCREENSHOT_DEFAULT_QUALITY,
) -> Screenshot:
    """Capture a screenshot that always fits under the Streamable HTTP SSE limit."""
    return driver.screenshot(
        format=format,
        max_width=max_width,
        quality=quality,
        max_bytes=SCREENSHOT_SSE_MAX_RAW_BYTES,
    )


def _with_shot(
    driver: WaydroidDriver,
    result: dict[str, Any],
    *,
    settle_ms: int,
    return_screenshot: bool,
) -> Any:
    settle(settle_ms)
    if not return_screenshot:
        return result
    try:
        shot = _mcp_screenshot(driver)
    except DriverError as e:
        result["screenshot_error"] = _err(e)
        return result
    meta = {**result, "screenshot": shot.metadata()}
    return _image_and_json(shot.data, shot.format, meta)


def create_mcp(driver: WaydroidDriver | None = None, **fastmcp_kwargs: Any) -> FastMCP:
    """Build a FastMCP instance whose tools call ``control.driver``."""
    drv = driver or WaydroidDriver()
    host = fastmcp_kwargs.pop("host", DEFAULT_HOST)
    port = int(fastmcp_kwargs.pop("port", DEFAULT_PORT))
    stateless = fastmcp_kwargs.pop("stateless_http", True)
    ctor = inspect.signature(FastMCP.__init__)
    kwargs: dict[str, Any] = {
        "name": "waydroid-computer-use",
        "instructions": (
            "Computer-use tools for a Waydroid Android guest. Coordinates are "
            "absolute pixels in `wm size` / screenshot PNG space (not Weston "
            "output size). UI trees and Unicode typing require the helper APK; "
            "uiautomator is not used. After launch_app or navigation, call "
            "wait_for_element instead of sleeping. scroll stays inside the "
            "inner 25%–75% viewport so it does not start in app headers. "
            "Location-gated apps need set_mock_location (Waydroid has no GNSS)."
        ),
        **fastmcp_kwargs,
    }
    if "host" in ctor.parameters:
        kwargs["host"] = host
    if "port" in ctor.parameters:
        kwargs["port"] = port
    if "stateless_http" in ctor.parameters:
        kwargs["stateless_http"] = stateless
    mcp = FastMCP(**kwargs)
    mcp._waydroid_http = {"host": host, "port": port, "stateless_http": stateless}  # type: ignore[attr-defined]

    # ---- Observe ----------------------------------------------------------
    @mcp.tool()
    def health() -> dict[str, Any]:
        """Deep health: ADB state, freeze, optional helper APK."""
        try:
            return drv.health(probe_helper=True).as_dict()
        except (DriverError, AdbNotFound) as e:
            return _err(e)

    @mcp.tool()
    def device_state() -> dict[str, Any]:
        """ADB state, wm size/density, foreground package/activity, freeze, helper."""
        try:
            return drv.device_state()
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def screenshot(
        format: ImageFormat = MCP_SCREENSHOT_DEFAULT_FORMAT,
        max_width: int | None = MCP_SCREENSHOT_DEFAULT_MAX_WIDTH,
        quality: int | None = MCP_SCREENSHOT_DEFAULT_QUALITY,
    ) -> list:
        """Capture the Android display. Returns an image plus JSON metadata.

        Defaults to JPEG (quality=80, max_width=720, aspect ratio preserved)
        so Streamable HTTP SSE events stay under 1 MiB. Any call — including
        `format="png"` or `max_width=None` on a photographic screen — is
        re-encoded (JPEG, then lower quality / width) until raw bytes are
        under 650 KiB. Metadata reports the actual `mime` / dimensions.
        `wm_width`/`wm_height` come from `wm size` (never Weston); use those
        plus `scale` to map taps from the returned image onto device pixels.
        """
        shot = _mcp_screenshot(
            drv, format=format, max_width=max_width, quality=quality
        )
        return _image_and_json(shot.data, shot.format, shot.metadata())

    @mcp.tool()
    def ui_tree(interactive_only: bool = True) -> dict[str, Any]:
        """Compact UI tree from the helper APK AccessibilityService.

        Not uiautomator (broken on this LineageOS 20 image). Returns an
        actionable error if the helper is not installed, enabled, or forwarded.
        """
        try:
            return drv.ui_tree(interactive_only=interactive_only)
        except HelperUnavailable as e:
            return {"ok": False, "error": e.code, "message": str(e)}
        except DriverError as e:
            return _err(e)

    # ---- Act --------------------------------------------------------------
    @mcp.tool()
    def tap(
        x: int,
        y: int,
        settle_ms: int = 0,
        return_screenshot: bool = False,
    ) -> Any:
        """Tap at device-pixel coordinates (from `wm size` / screenshot PNG)."""
        try:
            result = drv.tap(int(x), int(y))
        except DriverError as e:
            return _err(e)
        return _with_shot(drv, result, settle_ms=settle_ms, return_screenshot=return_screenshot)

    @mcp.tool()
    def long_press(
        x: int,
        y: int,
        duration_ms: int = 600,
        settle_ms: int = 0,
        return_screenshot: bool = False,
    ) -> Any:
        """Long-press at device-pixel coordinates."""
        try:
            result = drv.long_press(int(x), int(y), duration_ms=int(duration_ms))
        except DriverError as e:
            return _err(e)
        return _with_shot(drv, result, settle_ms=settle_ms, return_screenshot=return_screenshot)

    @mcp.tool()
    def tap_element(
        text: str | None = None,
        content_desc: str | None = None,
        resource_id: str | None = None,
        index: int = 0,
        settle_ms: int = 0,
        return_screenshot: bool = False,
    ) -> Any:
        """Tap a UI node from the helper APK tree (text / content-desc / resource-id)."""
        try:
            result = drv.tap_element(
                text=text,
                content_desc=content_desc,
                resource_id=resource_id,
                index=int(index),
            )
        except DriverError as e:
            return _err(e)
        return _with_shot(drv, result, settle_ms=settle_ms, return_screenshot=return_screenshot)

    @mcp.tool()
    def swipe(
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
        settle_ms: int = 0,
        return_screenshot: bool = False,
    ) -> Any:
        """Swipe between two device-pixel points."""
        try:
            result = drv.swipe(int(x1), int(y1), int(x2), int(y2), duration_ms=int(duration_ms))
        except DriverError as e:
            return _err(e)
        return _with_shot(drv, result, settle_ms=settle_ms, return_screenshot=return_screenshot)

    @mcp.tool()
    def drag(
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 400,
        settle_ms: int = 0,
        return_screenshot: bool = False,
    ) -> Any:
        """Drag-and-drop between two device-pixel points."""
        try:
            result = drv.drag(int(x1), int(y1), int(x2), int(y2), duration_ms=int(duration_ms))
        except DriverError as e:
            return _err(e)
        return _with_shot(drv, result, settle_ms=settle_ms, return_screenshot=return_screenshot)

    @mcp.tool()
    def scroll(
        direction: ScrollDirection,
        distance: float = 0.6,
        settle_ms: int = 0,
        return_screenshot: bool = False,
        duration_ms: int = 400,
        text: str | None = None,
        content_desc: str | None = None,
        resource_id: str | None = None,
        use_largest_scrollable: bool = False,
    ) -> Any:
        """Scroll inside a safe inner viewport (25%–75% of the target rect).

        `down` reveals content below (finger swipe up). Optional text /
        content_desc / resource_id target a specific container from ui_tree.
        use_largest_scrollable picks the largest scrollable node when set.
        Default signature (direction + distance) is unchanged.
        """
        try:
            result = drv.scroll(
                direction,
                distance=float(distance),
                duration_ms=int(duration_ms),
                text=text,
                content_desc=content_desc,
                resource_id=resource_id,
                use_largest_scrollable=bool(use_largest_scrollable),
            )
        except DriverError as e:
            return _err(e)
        return _with_shot(drv, result, settle_ms=settle_ms, return_screenshot=return_screenshot)

    @mcp.tool()
    def wait_for_element(
        text: str | None = None,
        content_desc: str | None = None,
        resource_id: str | None = None,
        index: int = 0,
        timeout_ms: int = 10_000,
        poll_interval_ms: int = 250,
    ) -> dict[str, Any]:
        """Poll ui_tree until a matching node appears (or timeout).

        Reuses tap_element's matcher and interactive-then-full-tree fallback.
        Prefer this over sleeping 6–10s after launch_app or navigation.
        timeout_ms is capped at 120s. Requires text, content_desc, or resource_id.
        """
        try:
            return drv.wait_for_element(
                text=text,
                content_desc=content_desc,
                resource_id=resource_id,
                index=int(index),
                timeout_ms=int(timeout_ms),
                poll_interval_ms=int(poll_interval_ms),
            )
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def set_mock_location(
        latitude: float,
        longitude: float,
        accuracy: float = 5.0,
    ) -> dict[str, Any]:
        """Inject a test GNSS/network/fused location (Android 13 cmd location).

        Waydroid has no GNSS hardware; location_mode=3 is not enough for
        location-gated apps. Allows mock location for shell UID 2000 and
        sets gps, network, and fused test providers. Pass coordinates
        explicitly — there is no baked-in address.
        """
        try:
            return drv.set_mock_location(
                latitude=float(latitude),
                longitude=float(longitude),
                accuracy=float(accuracy),
            )
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def type_text(
        text: str,
        clear: bool = False,
        submit: bool = False,
        settle_ms: int = 0,
        return_screenshot: bool = False,
    ) -> Any:
        """Type into the focused field.

        Uses the helper APK UTF-8 path when active. Otherwise falls back to
        safe ASCII `adb input text` (symbols/Unicode are mangled by LatinIME
        on this image; `cmd clipboard` is unimplemented).
        """
        try:
            result = drv.type_text(text, clear=clear, submit=submit)
        except DriverError as e:
            return _err(e)
        return _with_shot(drv, result, settle_ms=settle_ms, return_screenshot=return_screenshot)

    @mcp.tool()
    def keyevent(
        key: str,
        longpress: bool = False,
        doubletap: bool = False,
        settle_ms: int = 0,
        return_screenshot: bool = False,
    ) -> Any:
        """Send a keyevent. `key` is a friendly name (HOME, BACK, ENTER) or numeric code."""
        try:
            result = drv.keyevent(key, longpress=longpress, doubletap=doubletap)
        except DriverError as e:
            return _err(e)
        return _with_shot(drv, result, settle_ms=settle_ms, return_screenshot=return_screenshot)

    # ---- Lifecycle & dev --------------------------------------------------
    @mcp.tool()
    def list_apps(user_only: bool = True) -> dict[str, Any]:
        """List installed packages (`pm list packages`, `-3` when user_only)."""
        try:
            return drv.list_apps(user_only=user_only)
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def launch_app(package: str, activity: str | None = None) -> dict[str, Any]:
        """Launch an app by package, optionally an explicit activity."""
        try:
            return drv.launch_app(package, activity=activity)
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def force_stop(package: str) -> dict[str, Any]:
        """Force-stop a package (`am force-stop`)."""
        try:
            return drv.force_stop(package)
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def open_url(url: str) -> dict[str, Any]:
        """Open a URL with ACTION_VIEW."""
        try:
            return drv.open_url(url)
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def install_apk(path: str) -> dict[str, Any]:
        """Install an APK from a host path (`adb install -r -g`)."""
        try:
            return drv.install_apk(path)
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def uninstall_app(package: str) -> dict[str, Any]:
        """Uninstall a package."""
        try:
            return drv.uninstall_app(package)
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def clipboard_get() -> dict[str, Any]:
        """Read the Android clipboard via the helper APK (cmd clipboard is unimplemented)."""
        try:
            return drv.clipboard_get()
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def clipboard_set(text: str) -> dict[str, Any]:
        """Write the Android clipboard via the helper APK."""
        try:
            return drv.clipboard_set(text)
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def logcat(lines: int = 100, tag: str | None = None, level: str | None = None) -> dict[str, Any]:
        """Dump recent logcat lines, optionally filtered by tag/level."""
        try:
            return drv.logcat(lines=lines, tag=tag, level=level)
        except DriverError as e:
            return _err(e)

    @mcp.tool()
    def recover(action: RecoverAction) -> dict[str, Any]:
        """Recover a wedged guest: `unfreeze`, `reconnect_adb`, or `restart_session`."""
        try:
            return drv.recover(action)
        except DriverError as e:
            return _err(e)

    mcp._waydroid_driver = drv  # type: ignore[attr-defined]
    return mcp


def wrap_http_app(app: Any, token: str | None) -> Any:
    if not token:
        return app
    return BearerAuthMiddleware(app, token)


def _streamable_app(mcp: FastMCP, *, host: str, stateless_http: bool = True) -> Any:
    fn = mcp.streamable_http_app
    params = inspect.signature(fn).parameters
    kwargs: dict[str, Any] = {}
    if "host" in params:
        kwargs["host"] = host
    if "stateless_http" in params:
        kwargs["stateless_http"] = stateless_http
    return fn(**kwargs) if kwargs else fn()


def run_http(mcp: FastMCP, *, host: str, port: int, token: str | None) -> None:
    import uvicorn

    app = wrap_http_app(_streamable_app(mcp, host=host), token)
    config = uvicorn.Config(app, host=host, port=port, log_level="info")
    server = uvicorn.Server(config)
    server.run()


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Waydroid computer-use MCP server")
    p.add_argument(
        "--transport",
        choices=("streamable-http", "stdio"),
        default=os.environ.get("WAYDROID_MCP_TRANSPORT", "streamable-http"),
        help="MCP transport (default: streamable-http)",
    )
    p.add_argument("--host", default=DEFAULT_HOST, help="Bind host for Streamable HTTP")
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="Bind port for Streamable HTTP")
    p.add_argument(
        "--no-auth",
        action="store_true",
        help="Disable Bearer auth (local dev only). Prefer stdio instead.",
    )
    p.add_argument(
        "--token",
        default=os.environ.get("WAYDROID_MCP_TOKEN", ""),
        help="Bearer token (default: WAYDROID_MCP_TOKEN)",
    )
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)
    mcp = create_mcp(host=args.host, port=args.port)
    if args.transport == "stdio":
        mcp.run(transport="stdio")
        return
    disabled = args.no_auth or auth_disabled_from_env()
    try:
        token = resolve_http_token(token=args.token, disabled=disabled)
    except AuthConfigError as e:
        print(str(e), file=sys.stderr)
        raise SystemExit(2) from e
    run_http(mcp, host=args.host, port=args.port, token=token)


if __name__ == "__main__":
    main()
