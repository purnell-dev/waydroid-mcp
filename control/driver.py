"""Shared Waydroid/ADB driver used by the HTTP control API and MCP server.

Coordinates always come from `wm size` and actual PNG pixel dimensions — never
from the Weston compositor output size. `uiautomator dump` is intentionally
unused (broken on LineageOS 20 / SDK 33 GApps images).
"""

from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping
from urllib.request import Request

try:
    from PIL import Image as PILImage  # type: ignore

    _HAVE_PIL = True
except Exception:  # pragma: no cover - optional dep
    PILImage = None  # type: ignore
    _HAVE_PIL = False


class AdbState(str, Enum):
    DEVICE = "device"
    UNAUTHORIZED = "unauthorized"
    OFFLINE = "offline"
    NONE = "none"
    UNKNOWN = "unknown"
    ADB_NOT_FOUND = "adb_not_found"


class DriverError(Exception):
    """Base error for Waydroid driver operations."""

    def __init__(self, message: str, *, code: str = "driver_error") -> None:
        super().__init__(message)
        self.code = code


class AdbTimeout(DriverError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="adb_timeout")


class AdbUnauthorized(DriverError):
    def __init__(self, message: str = "ADB device is unauthorized") -> None:
        super().__init__(message, code="adb_unauthorized")


class AdbNotFound(DriverError):
    def __init__(self, message: str = "adb binary not found") -> None:
        super().__init__(message, code="adb_not_found")


class HelperUnavailable(DriverError):
    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message
            or (
                "Companion helper APK is not active. Install helper-apk "
                "(dev.purnell.waydroidhelper), grant ACCESS_RESTRICTED_SETTINGS, "
                "enable its AccessibilityService, then ensure `adb forward` to "
                "the helper's loopback HTTP port. uiautomator dump is not used "
                "(broken on this Android image)."
            ),
            code="helper_unavailable",
        )


Completed = subprocess.CompletedProcess[bytes]
Runner = Callable[..., Completed]

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
# mcp 2.3.0 Streamable HTTP SSE events are capped at 1_048_576 bytes.
# Base64 inflates ~4/3 plus JSON-RPC/SSE envelope, so keep encoded image
# bytes strictly under this raw ceiling for any MCP screenshot.
SCREENSHOT_SSE_EVENT_LIMIT = 1_048_576
SCREENSHOT_SSE_MAX_RAW_BYTES = 650_000
SCREENSHOT_MIN_ENCODE_WIDTH = 160
DEFAULT_JPEG_QUALITY = 80
DEFAULT_FREEZE_PATH = "/sys/fs/cgroup/lxc.payload.waydroid/cgroup.freeze"
HELPER_PACKAGE = "dev.purnell.waydroidhelper"
HELPER_SERVICE = "dev.purnell.waydroidhelper/.HelperService"
DEFAULT_HELPER_REMOTE_PORT = 8768
DEFAULT_HELPER_HOST_PORT = 18768
# Keep scroll endpoints inside the inner viewport so the gesture does not
# start in a collapsed app bar / status bar (production: ~10–20% of height).
DEFAULT_SCROLL_MARGIN = 0.25
DEFAULT_WAIT_TIMEOUT_MS = 10_000
DEFAULT_WAIT_POLL_MS = 250
MAX_WAIT_TIMEOUT_MS = 120_000
MIN_WAIT_POLL_MS = 50
SHELL_UID = 2000
MOCK_LOCATION_PROVIDERS = ("gps", "network", "fused")

# Friendly Android key names → keycodes. Numeric codes also accepted.
KEYCODES: dict[str, int] = {
    "UNKNOWN": 0,
    "SOFT_LEFT": 1,
    "SOFT_RIGHT": 2,
    "HOME": 3,
    "BACK": 4,
    "CALL": 5,
    "ENDCALL": 6,
    "DPAD_UP": 19,
    "UP": 19,
    "DPAD_DOWN": 20,
    "DOWN": 20,
    "DPAD_LEFT": 21,
    "LEFT": 21,
    "DPAD_RIGHT": 22,
    "RIGHT": 22,
    "DPAD_CENTER": 23,
    "CENTER": 23,
    "VOLUME_UP": 24,
    "VOLUME_DOWN": 25,
    "POWER": 26,
    "CAMERA": 27,
    "TAB": 61,
    "SPACE": 62,
    "ENTER": 66,
    "DEL": 67,
    "DELETE": 67,
    "MENU": 82,
    "NOTIFICATION": 83,
    "SEARCH": 84,
    "ESCAPE": 111,
    "ESC": 111,
    "FORWARD_DEL": 112,
    "MOVE_HOME": 122,
    "MOVE_END": 123,
    "INSERT": 124,
    "MEDIA_PLAY_PAUSE": 85,
    "MEDIA_STOP": 86,
    "MEDIA_NEXT": 87,
    "MEDIA_PREVIOUS": 88,
    "BRIGHTNESS_DOWN": 220,
    "BRIGHTNESS_UP": 221,
    "APP_SWITCH": 187,
    "RECENTS": 187,
    "WAKEUP": 224,
    "PAIRING": 225,
    "CUT": 277,
    "COPY": 278,
    "PASTE": 279,
}

_ADB_UNSAFE = re.compile(r"""[^A-Za-z0-9 .,!?\-_@#+=/:']""")
_SESSION_RE = re.compile(r"(?i)^Session:\s*(\S+)", re.M)
_CONTAINER_RE = re.compile(r"(?i)^Container:\s*(\S+)", re.M)
_IP_RE = re.compile(r"(?i)^IP address:\s*(\S+)", re.M)
_WM_OVERRIDE = re.compile(r"(?i)Override size:\s*(\d+)x(\d+)")
_WM_PHYSICAL = re.compile(r"(?i)Physical size:\s*(\d+)x(\d+)")
_WM_ANY = re.compile(r"(\d+)x(\d+)")
_DENSITY_OVERRIDE = re.compile(r"(?i)Override density:\s*(\d+)")
_DENSITY_PHYSICAL = re.compile(r"(?i)Physical density:\s*(\d+)")
_FOCUS_WIN = re.compile(
    r"mCurrentFocus=Window\{[^}\n]*\s([A-Za-z0-9._]+)/([A-Za-z0-9._$]+)"
)
_FOCUSED_APP = re.compile(
    r"mFocusedApp=.*\s([A-Za-z0-9._]+)/([A-Za-z0-9._$]+)"
)
_TOP_RESUMED = re.compile(
    r"topResumedActivity[=:].*\s([A-Za-z0-9._]+)/([A-Za-z0-9._$]+)"
)
_PKG_RE = re.compile(r"^package:(\S+)", re.M)


@dataclass
class Screenshot:
    data: bytes
    format: str
    mime: str
    width: int
    height: int
    wm_width: int
    wm_height: int
    density: int
    scale: float

    def metadata(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "mime": self.mime,
            "width": self.width,
            "height": self.height,
            "wm_width": self.wm_width,
            "wm_height": self.wm_height,
            "density": self.density,
            "scale": self.scale,
            "bytes": len(self.data),
        }


@dataclass
class Health:
    ok: bool
    adb: str
    serial: str | None = None
    reason: str | None = None
    error: str | None = None
    detail: str | None = None
    session: str | None = None
    container: str | None = None
    frozen: bool | None = None
    helper: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "adb": self.adb,
            "serial": self.serial,
            "runtime": "waydroid",
        }
        if self.reason:
            out["reason"] = self.reason
        if self.error:
            out["error"] = self.error
        if self.detail:
            out["detail"] = self.detail
        if self.session:
            out["session"] = self.session
        if self.container:
            out["container"] = self.container
        if self.frozen is not None:
            out["frozen"] = self.frozen
        if self.helper is not None:
            out["helper"] = self.helper
        return out


@dataclass
class DriverConfig:
    adb: str = field(default_factory=lambda: os.environ.get("ADB", "adb"))
    serial: str = field(default_factory=lambda: os.environ.get("ADB_SERIAL", "").strip())
    timeout: float = field(default_factory=lambda: float(os.environ.get("ADB_TIMEOUT", "15")))
    health_timeout: float = field(
        default_factory=lambda: float(os.environ.get("ADB_HEALTH_TIMEOUT", "5"))
    )
    frame_timeout: float = field(
        default_factory=lambda: float(os.environ.get("ADB_FRAME_TIMEOUT", "20"))
    )
    freeze_path: str = field(
        default_factory=lambda: os.environ.get("WAYDROID_CGROUP_FREEZE", DEFAULT_FREEZE_PATH)
    )
    status_cmd: str = field(
        default_factory=lambda: os.environ.get("WAYDROID_STATUS_CMD", "waydroid status").strip()
    )
    helper_host: str = field(
        default_factory=lambda: os.environ.get("WAYDROID_HELPER_HOST", "127.0.0.1")
    )
    helper_host_port: int = field(
        default_factory=lambda: int(os.environ.get("WAYDROID_HELPER_HOST_PORT", str(DEFAULT_HELPER_HOST_PORT)))
    )
    helper_remote_port: int = field(
        default_factory=lambda: int(os.environ.get("WAYDROID_HELPER_PORT", str(DEFAULT_HELPER_REMOTE_PORT)))
    )
    helper_timeout: float = field(
        default_factory=lambda: float(os.environ.get("WAYDROID_HELPER_TIMEOUT", "5"))
    )


def default_runner(
    argv: list[str],
    *,
    timeout: float,
    input_bytes: bytes | None = None,
    check: bool = False,
    env: Mapping[str, str] | None = None,
) -> Completed:
    try:
        return subprocess.run(
            argv,
            input=input_bytes,
            capture_output=True,
            check=check,
            timeout=timeout,
            env=dict(os.environ, **env) if env else None,
        )
    except FileNotFoundError as e:
        raise AdbNotFound(f"command not found: {argv[0]}") from e
    except subprocess.TimeoutExpired as e:
        raise AdbTimeout(f"timeout after {timeout}s: {' '.join(argv)}") from e


def png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or not data.startswith(PNG_MAGIC):
        return None
    width, height = struct.unpack(">II", data[16:24])
    return int(width), int(height)


def _pil_resample() -> int:
    resampling = getattr(PILImage, "Resampling", None)
    if resampling is not None:
        return int(resampling.LANCZOS)
    return int(getattr(PILImage, "LANCZOS", 1))


def _pil_resize_width(im: Any, width: int) -> Any:
    if width <= 0 or im.width <= width:
        return im
    scale = width / float(im.width)
    new_h = max(1, int(round(im.height * scale)))
    return im.resize((int(width), new_h), _pil_resample())


def _encode_pil(im: Any, *, fmt: str, quality: int) -> bytes:
    from io import BytesIO

    buf = BytesIO()
    if fmt == "jpeg":
        if im.mode not in {"RGB", "L"}:
            im = im.convert("RGB")
        im.save(buf, format="JPEG", quality=max(1, min(95, int(quality))))
    else:
        im.save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_quality_ladder(start: int | None) -> list[int]:
    q0 = DEFAULT_JPEG_QUALITY if start is None else max(1, min(95, int(start)))
    out: list[int] = []
    for q in (q0, 80, 70, 60, 50, 40, 30, 20, 15, 10):
        q = max(1, min(95, int(q)))
        if q not in out:
            out.append(q)
    return out


def encode_screenshot(
    raw_png: bytes,
    *,
    format: str = "png",
    max_width: int | None = None,
    quality: int | None = None,
    max_bytes: int | None = None,
) -> tuple[bytes, str, str, int, int]:
    """Encode a screencap PNG, optionally fitting under ``max_bytes``.

    Returns ``(data, format, mime, width, height)``. When ``max_bytes`` is set
    and the encoded payload exceeds it, the image is re-encoded as JPEG and
    quality / width are stepped down until it fits. That keeps MCP Streamable
    HTTP SSE events under 1 MiB after base64 + JSON-RPC framing.
    """
    dims = png_dimensions(raw_png) or (0, 0)
    fmt = format.lower().strip()
    if fmt == "jpg":
        fmt = "jpeg"
    if fmt not in {"png", "jpeg"}:
        raise DriverError("format must be png or jpeg", code="invalid_format")
    if max_width is not None and max_width <= 0:
        max_width = None

    need_resize = max_width is not None and dims[0] > 0 and dims[0] > max_width
    need_jpeg = fmt == "jpeg"
    over_ceiling = max_bytes is not None and len(raw_png) > max_bytes

    if fmt == "png" and not need_resize and not over_ceiling:
        w, h = dims
        return raw_png, "png", "image/png", w, h

    if not _HAVE_PIL:
        w, h = dims
        if (need_jpeg or over_ceiling) and max_bytes is not None and len(raw_png) > max_bytes:
            raise DriverError(
                "screenshot exceeds size ceiling and Pillow is not installed",
                code="screenshot_too_large",
            )
        # Graceful fallback: keep PNG rather than failing the capture.
        return raw_png, "png", "image/png", w, h

    from io import BytesIO

    im = PILImage.open(BytesIO(raw_png))
    im.load()
    if im.mode not in {"RGB", "L"}:
        im = im.convert("RGB")
    if need_resize and max_width is not None:
        im = _pil_resize_width(im, max_width)

    out_fmt = "jpeg" if need_jpeg else "png"
    q = DEFAULT_JPEG_QUALITY if quality is None else max(1, min(95, int(quality)))
    data = _encode_pil(im, fmt=out_fmt, quality=q)
    if max_bytes is None or len(data) <= max_bytes:
        mime = "image/jpeg" if out_fmt == "jpeg" else "image/png"
        return data, out_fmt, mime, int(im.size[0]), int(im.size[1])

    last = data
    work = im
    width = im.width
    while width >= SCREENSHOT_MIN_ENCODE_WIDTH:
        work = im if im.width == width else _pil_resize_width(im, width)
        for step_q in _jpeg_quality_ladder(quality):
            last = _encode_pil(work, fmt="jpeg", quality=step_q)
            if len(last) <= max_bytes:
                return last, "jpeg", "image/jpeg", int(work.size[0]), int(work.size[1])
        next_w = max(SCREENSHOT_MIN_ENCODE_WIDTH, int(width * 0.8))
        if next_w >= width:
            break
        width = next_w

    w = min(SCREENSHOT_MIN_ENCODE_WIDTH, im.width)
    work = _pil_resize_width(im, w) if im.width > w else im
    last = _encode_pil(work, fmt="jpeg", quality=10)
    while max_bytes is not None and len(last) > max_bytes and w > 32:
        w = max(32, int(w * 0.7))
        work = _pil_resize_width(im, w)
        last = _encode_pil(work, fmt="jpeg", quality=10)
    return last, "jpeg", "image/jpeg", int(work.size[0]), int(work.size[1])


def encode_adb_text(text: str) -> str:
    """Encode text for `adb shell input text` (ASCII-safe subset only)."""
    if _ADB_UNSAFE.search(text):
        raise DriverError(
            "text contains characters that `adb input text` will mangle; "
            "enable the helper APK for UTF-8 / symbols",
            code="unsafe_adb_text",
        )
    return text.replace(" ", "%s")


def resolve_key(key: str | int) -> str:
    """Return an `input keyevent` argument (numeric code or KEYCODE_*)."""
    if isinstance(key, int):
        if key < 0:
            raise DriverError("key code must be >= 0", code="invalid_key")
        return str(key)
    raw = str(key).strip()
    if not raw:
        raise DriverError("key must be a name or integer code", code="invalid_key")
    if raw.isdigit():
        return raw
    name = raw.upper()
    if name.startswith("KEYCODE_"):
        name = name[len("KEYCODE_") :]
    if name in KEYCODES:
        return str(KEYCODES[name])
    # Pass through KEYCODE_* for the device (e.g. KEYCODE_A).
    if raw.upper().startswith("KEYCODE_"):
        return raw.upper()
    return f"KEYCODE_{name}"


def map_screenshot_coords(
    x: int,
    y: int,
    *,
    image_width: int,
    image_height: int,
    wm_width: int,
    wm_height: int,
) -> tuple[int, int]:
    """Map pixels from an (optionally downscaled) screenshot onto `wm size`."""
    if image_width <= 0 or image_height <= 0:
        raise DriverError("screenshot dimensions must be > 0", code="invalid_size")
    sx = wm_width / image_width
    sy = wm_height / image_height
    return int(round(x * sx)), int(round(y * sy))


def parse_launcher_component(stdout: str) -> str | None:
    """Parse `cmd package resolve-activity --brief` for a launcher component.

    Returns the last non-empty line containing `/` (e.g. `com.android.settings/.Settings`).
    `/system/bin/monkey` is unused: it crashes with exit 251 on LineageOS 20 Waydroid images.
    """
    for raw in reversed(stdout.splitlines()):
        line = raw.strip()
        if line and "/" in line:
            return line
    return None


def flatten_ui_nodes(tree: Any) -> list[dict[str, Any]]:
    """Flatten a helper APK ui-tree JSON (root object or list) into nodes."""
    nodes: list[dict[str, Any]] = []

    def walk(item: Any) -> None:
        if isinstance(item, list):
            for child in item:
                walk(child)
            return
        if not isinstance(item, dict):
            return
        if "nodes" in item and isinstance(item["nodes"], list) and "class" not in item:
            for child in item["nodes"]:
                walk(child)
            return
        nodes.append(item)
        children = item.get("children")
        if isinstance(children, list):
            for child in children:
                walk(child)

    walk(tree)
    return nodes


def match_ui_nodes(
    nodes: list[dict[str, Any]],
    *,
    text: str | None = None,
    content_desc: str | None = None,
    resource_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return nodes whose text / content-desc / resource-id contain the given substrings."""
    matches: list[dict[str, Any]] = []
    for node in nodes:
        if text is not None and text not in str(node.get("text") or ""):
            continue
        if content_desc is not None and content_desc not in str(
            node.get("contentDesc") or node.get("content_desc") or ""
        ):
            continue
        if resource_id is not None and resource_id not in str(
            node.get("resourceId") or node.get("resource_id") or ""
        ):
            continue
        matches.append(node)
    return matches


def node_bounds(node: dict[str, Any]) -> tuple[int, int, int, int] | None:
    """Return ``(left, top, right, bottom)`` from a helper-APK UI node, if present."""
    bounds = node.get("bounds")
    if isinstance(bounds, dict):
        l, t, r, b = bounds.get("left"), bounds.get("top"), bounds.get("right"), bounds.get("bottom")
        if all(isinstance(v, (int, float)) for v in (l, t, r, b)):
            return int(l), int(t), int(r), int(b)
    if isinstance(bounds, (list, tuple)) and len(bounds) >= 4:
        return int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])
    return None


def node_area(bounds: tuple[int, int, int, int]) -> int:
    left, top, right, bottom = bounds
    return max(0, right - left) * max(0, bottom - top)


def largest_scrollable_node(nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the largest ``scrollable`` node that has bounds."""
    best: dict[str, Any] | None = None
    best_area = 0
    for node in nodes:
        if not node.get("scrollable"):
            continue
        bounds = node_bounds(node)
        if bounds is None:
            continue
        area = node_area(bounds)
        if area > best_area:
            best = node
            best_area = area
    return best


def scroll_gesture_points(
    direction: str,
    *,
    left: int,
    top: int,
    right: int,
    bottom: int,
    distance: float = 0.6,
    margin: float = DEFAULT_SCROLL_MARGIN,
) -> tuple[int, int, int, int]:
    """Return ``(x1, y1, x2, y2)`` for a scroll swipe inside a safe inner rect.

    Endpoints stay within ``[margin, 1-margin]`` of the target rectangle so the
    gesture does not start in a status bar or collapsed app header. ``distance``
    is a fraction of the full axis length, clamped to the inner span (so the
    default 0.6 scroll is a full 25%–75% swipe, never a 10%–90% swipe).
    """
    d = direction.lower().strip()
    if d not in {"up", "down", "left", "right"}:
        raise DriverError("direction must be up, down, left, or right", code="invalid_direction")
    dist = max(0.05, min(0.95, float(distance)))
    m = max(0.0, min(0.45, float(margin)))
    width = max(1, int(right) - int(left))
    height = max(1, int(bottom) - int(top))

    inner_left = int(left) + int(round(width * m))
    inner_right = int(right) - int(round(width * m))
    inner_top = int(top) + int(round(height * m))
    inner_bottom = int(bottom) - int(round(height * m))
    if inner_right <= inner_left:
        inner_left, inner_right = int(left), int(right)
        if inner_right <= inner_left:
            inner_right = inner_left + 1
    if inner_bottom <= inner_top:
        inner_top, inner_bottom = int(top), int(bottom)
        if inner_bottom <= inner_top:
            inner_bottom = inner_top + 1

    cx = (inner_left + inner_right) // 2
    cy = (inner_top + inner_bottom) // 2

    if d in {"up", "down"}:
        inner_span = inner_bottom - inner_top
        travel = min(int(round(dist * height)), inner_span)
        travel = max(1, travel)
        extra = max(0, inner_span - travel)
        offset = extra // 2
        if d == "up":
            y1 = inner_top + offset
            y2 = y1 + travel
        else:
            y1 = inner_bottom - offset
            y2 = y1 - travel
        return cx, y1, cx, y2

    inner_span = inner_right - inner_left
    travel = min(int(round(dist * width)), inner_span)
    travel = max(1, travel)
    extra = max(0, inner_span - travel)
    offset = extra // 2
    if d == "left":
        x1 = inner_left + offset
        x2 = x1 + travel
    else:
        x1 = inner_right - offset
        x2 = x1 - travel
    return x1, cy, x2, cy


class WaydroidDriver:
    """ADB + Waydroid control primitives."""

    def __init__(
        self,
        config: DriverConfig | None = None,
        *,
        runner: Runner | None = None,
        helper_opener: Callable[[Request, float], Any] | None = None,
    ) -> None:
        self.config = config or DriverConfig()
        self._run = runner or default_runner
        self._helper_opener = helper_opener
        self._last_screenshot: Screenshot | None = None

    # ------------------------------------------------------------------ ADB
    def adb_cmd(self, *args: str) -> list[str]:
        cmd = [self.config.adb]
        serial = self.config.serial
        if serial:
            cmd.extend(["-s", serial])
        cmd.extend(args)
        return cmd

    def run_adb(
        self,
        *args: str,
        timeout: float | None = None,
        check: bool = False,
        input_bytes: bytes | None = None,
    ) -> Completed:
        to = self.config.timeout if timeout is None else timeout
        try:
            return self._run(
                self.adb_cmd(*args),
                timeout=to,
                input_bytes=input_bytes,
                check=check,
            )
        except AdbNotFound:
            raise
        except FileNotFoundError as e:
            raise AdbNotFound(str(e)) from e

    def _decode(self, data: bytes | None) -> str:
        return (data or b"").decode("utf-8", errors="replace")

    # ---------------------------------------------------------- discovery
    def waydroid_status_text(self, timeout: float = 3.0) -> str:
        cmd = self.config.status_cmd
        if not cmd:
            return ""
        try:
            # Prefer argv when it is a simple binary name.
            argv = cmd if isinstance(cmd, list) else ["bash", "-lc", cmd]
            p = self._run(argv, timeout=timeout, check=False)
        except (AdbTimeout, AdbNotFound, FileNotFoundError, OSError):
            return ""
        return self._decode(p.stdout)

    def waydroid_hints(self) -> dict[str, str]:
        text = self.waydroid_status_text()
        out: dict[str, str] = {}
        for key, pat in (("session", _SESSION_RE), ("container", _CONTAINER_RE)):
            m = pat.search(text)
            if m:
                out[key] = m.group(1)
        return out

    def guest_ip(self) -> str | None:
        text = self.waydroid_status_text()
        m = _IP_RE.search(text)
        if not m:
            return None
        ip = m.group(1).strip()
        if not ip or ip.upper() == "UNKNOWN":
            return None
        return ip

    @property
    def serial(self) -> str | None:
        """Configured `ADB_SERIAL`, or the first `device`-state serial from `adb devices`."""
        configured = (self.config.serial or "").strip()
        if configured:
            return configured
        return self._serial_from_adb_devices()

    def parse_adb_devices(self, text: str) -> list[tuple[str, str]]:
        rows: list[tuple[str, str]] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.lower().startswith("list of devices"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                rows.append((parts[0], parts[1]))
        return rows

    def _serial_from_adb_devices(self) -> str | None:
        try:
            devices = self._run(
                [self.config.adb, "devices"],
                timeout=self.config.health_timeout,
                check=False,
            )
        except (AdbNotFound, FileNotFoundError, AdbTimeout):
            return None
        rows = self.parse_adb_devices(self._decode(devices.stdout) + self._decode(devices.stderr))
        for sid, state in rows:
            if self._map_state(state) is AdbState.DEVICE:
                return sid
        return None

    def adb_state(self) -> AdbState:
        try:
            devices = self._run([self.config.adb, "devices"], timeout=self.config.health_timeout, check=False)
        except (AdbNotFound, FileNotFoundError):
            return AdbState.ADB_NOT_FOUND
        except AdbTimeout:
            return AdbState.UNKNOWN

        rows = self.parse_adb_devices(self._decode(devices.stdout) + self._decode(devices.stderr))
        serial = self.config.serial
        if serial:
            for sid, state in rows:
                if sid == serial:
                    return self._map_state(state)
            # Serial not listed; fall through to get-state.
        else:
            states = [self._map_state(s) for _, s in rows]
            if AdbState.DEVICE in states:
                return AdbState.DEVICE
            if AdbState.UNAUTHORIZED in states:
                return AdbState.UNAUTHORIZED
            if AdbState.OFFLINE in states:
                return AdbState.OFFLINE
            if not rows:
                return AdbState.NONE

        try:
            p = self.run_adb("get-state", timeout=self.config.health_timeout, check=False)
        except AdbNotFound:
            return AdbState.ADB_NOT_FOUND
        except AdbTimeout:
            return AdbState.UNKNOWN
        token = (self._decode(p.stdout) or self._decode(p.stderr)).strip().split()
        raw = token[0] if token else ""
        return self._map_state(raw) if raw else AdbState.NONE

    @staticmethod
    def _map_state(raw: str) -> AdbState:
        v = raw.strip().lower()
        if v == "device":
            return AdbState.DEVICE
        if v == "unauthorized":
            return AdbState.UNAUTHORIZED
        if v in {"offline", "connecting"}:
            return AdbState.OFFLINE
        if v in {"", "unknown", "not found"}:
            return AdbState.UNKNOWN
        return AdbState.UNKNOWN

    def require_device(self) -> None:
        state = self.adb_state()
        if state is AdbState.ADB_NOT_FOUND:
            raise AdbNotFound()
        if state is AdbState.UNAUTHORIZED:
            raise AdbUnauthorized(
                "ADB reports unauthorized. Place the host ~/.android/adbkey.pub "
                "into the guest /data/misc/adb/adb_keys (0640 root:shell) and reconnect."
            )
        if state is not AdbState.DEVICE:
            raise DriverError(f"adb not ready: {state.value}", code=f"adb_{state.value}")

    # ---------------------------------------------------------- freeze
    def freeze_value(self) -> str | None:
        path = self.config.freeze_path
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            pass
        try:
            p = self._run(
                ["sudo", "-n", "cat", path],
                timeout=self.config.health_timeout,
                check=False,
            )
        except (AdbTimeout, AdbNotFound, OSError):
            return None
        if p.returncode != 0:
            return None
        return self._decode(p.stdout).strip()

    def is_frozen(self) -> bool | None:
        value = self.freeze_value()
        if value is None:
            hints = self.waydroid_hints()
            container = hints.get("container", "")
            if container.upper() == "FROZEN":
                return True
            if container:
                return False
            return None
        return value == "1"

    def unfreeze(self) -> dict[str, Any]:
        path = self.config.freeze_path
        try:
            p = self._run(
                ["sudo", "-n", "tee", path],
                timeout=self.config.health_timeout,
                check=False,
                input_bytes=b"0\n",
            )
        except (AdbTimeout, AdbNotFound, OSError) as e:
            return {"ok": False, "action": "unfreeze", "error": str(e), "path": path}
        ok = p.returncode == 0
        return {
            "ok": ok,
            "action": "unfreeze",
            "path": path,
            "detail": self._decode(p.stderr)[:300] if not ok else None,
        }

    # ---------------------------------------------------------- display
    def wm_size(self) -> tuple[int, int]:
        p = self.run_adb("shell", "wm", "size", timeout=self.config.health_timeout, check=False)
        text = self._decode(p.stdout) + self._decode(p.stderr)
        override = _WM_OVERRIDE.search(text)
        physical = _WM_PHYSICAL.search(text)
        if override:
            w, h = int(override.group(1)), int(override.group(2))
            if w > 0 and h > 0:
                return w, h
        if physical:
            return int(physical.group(1)), int(physical.group(2))
        any_m = _WM_ANY.search(text)
        if any_m:
            return int(any_m.group(1)), int(any_m.group(2))
        raise DriverError(f"could not parse wm size: {text[:200]}", code="wm_size")

    def wm_density(self) -> int:
        p = self.run_adb("shell", "wm", "density", timeout=self.config.health_timeout, check=False)
        text = self._decode(p.stdout) + self._decode(p.stderr)
        override = _DENSITY_OVERRIDE.search(text)
        if override:
            return int(override.group(1))
        physical = _DENSITY_PHYSICAL.search(text)
        if physical:
            return int(physical.group(1))
        m = re.search(r"(\d+)", text)
        if m:
            return int(m.group(1))
        raise DriverError(f"could not parse wm density: {text[:200]}", code="wm_density")

    def foreground(self) -> dict[str, str | None]:
        pkg: str | None = None
        act: str | None = None
        try:
            win = self.run_adb(
                "shell", "dumpsys", "window", timeout=self.config.health_timeout, check=False
            )
            wtext = self._decode(win.stdout)
            m = _FOCUS_WIN.search(wtext) or _FOCUSED_APP.search(wtext)
            if m:
                pkg, act = m.group(1), m.group(2)
        except (AdbTimeout, DriverError):
            wtext = ""
        if not pkg:
            try:
                actp = self.run_adb(
                    "shell",
                    "dumpsys",
                    "activity",
                    "activities",
                    timeout=self.config.health_timeout,
                    check=False,
                )
                atext = self._decode(actp.stdout)
                m = _TOP_RESUMED.search(atext)
                if m:
                    pkg, act = m.group(1), m.group(2)
            except (AdbTimeout, DriverError):
                pass
        return {"package": pkg, "activity": act}

    # ---------------------------------------------------------- health
    def health(self, *, probe_helper: bool = False) -> Health:
        hints = self.waydroid_hints()
        frozen = self.is_frozen()
        try:
            state = self.adb_state()
        except AdbNotFound:
            return Health(ok=False, adb=AdbState.ADB_NOT_FOUND.value, error="adb_not_found")

        serial = self.serial
        base_kw: dict[str, Any] = {
            "adb": state.value,
            "serial": serial,
            "session": hints.get("session"),
            "container": hints.get("container"),
            "frozen": frozen,
        }

        if state is AdbState.ADB_NOT_FOUND:
            return Health(ok=False, error="adb_not_found", reason="adb_not_found", **base_kw)
        if state is AdbState.UNAUTHORIZED:
            return Health(
                ok=False,
                error="adb_unauthorized",
                reason="adb_unauthorized",
                **base_kw,
            )
        if state is not AdbState.DEVICE:
            return Health(
                ok=False,
                error=f"adb_{state.value}",
                reason=f"adb_{state.value}",
                **base_kw,
            )

        if frozen is True or (hints.get("container") or "").upper() == "FROZEN":
            base_kw["frozen"] = True
            return Health(
                ok=False,
                error="container_frozen",
                reason="container_frozen",
                **base_kw,
            )

        try:
            probe = self.run_adb(
                "shell", "echo", "ok", timeout=self.config.health_timeout, check=False
            )
        except AdbTimeout:
            reason = "container_frozen" if frozen else "adb_ops_hung"
            return Health(ok=False, error=reason, reason=reason, **base_kw)
        except AdbNotFound:
            return Health(ok=False, adb=AdbState.ADB_NOT_FOUND.value, error="adb_not_found")

        out = self._decode(probe.stdout).strip()
        if probe.returncode != 0 or out != "ok":
            detail = self._decode(probe.stderr)[:200] or out
            return Health(
                ok=False,
                error="adb_probe_failed",
                reason="adb_probe_failed",
                detail=detail,
                **base_kw,
            )

        helper: dict[str, Any] | None = None
        if probe_helper:
            helper = self.helper_health()
        return Health(ok=True, helper=helper, **base_kw)

    def device_state(self) -> dict[str, Any]:
        health = self.health(probe_helper=True)
        state: dict[str, Any] = health.as_dict()
        if health.ok:
            try:
                w, h = self.wm_size()
                state["wm_size"] = {"width": w, "height": h}
            except DriverError as e:
                state["wm_size_error"] = str(e)
            try:
                state["wm_density"] = self.wm_density()
            except DriverError as e:
                state["wm_density_error"] = str(e)
            state["foreground"] = self.foreground()
        return state

    # ---------------------------------------------------------- screenshot
    def raw_screencap(self) -> bytes:
        self.require_device()
        p = self.run_adb(
            "exec-out", "screencap", "-p", timeout=self.config.frame_timeout, check=False
        )
        data = p.stdout or b""
        if p.returncode != 0 or not data.startswith(PNG_MAGIC):
            err = self._decode(p.stderr)[:500]
            raise DriverError(err or "screencap_failed", code="screencap_failed")
        return data

    def screenshot(
        self,
        format: str = "png",
        max_width: int | None = None,
        quality: int | None = None,
        max_bytes: int | None = None,
    ) -> Screenshot:
        fmt = format.lower().strip()
        if fmt not in {"png", "jpeg", "jpg"}:
            raise DriverError("format must be png or jpeg", code="invalid_format")
        if fmt == "jpg":
            fmt = "jpeg"

        raw = self.raw_screencap()
        dims = png_dimensions(raw) or (0, 0)
        try:
            wm_w, wm_h = self.wm_size()
        except DriverError:
            wm_w, wm_h = dims
        try:
            density = self.wm_density()
        except DriverError:
            density = 0

        data, out_fmt, mime, img_w, img_h = encode_screenshot(
            raw,
            format=fmt,
            max_width=max_width,
            quality=quality,
            max_bytes=max_bytes,
        )

        shot = Screenshot(
            data=data,
            format=out_fmt,
            mime=mime,
            width=img_w,
            height=img_h,
            wm_width=wm_w,
            wm_height=wm_h,
            density=density,
            scale=round((img_w / wm_w) if wm_w else 1.0, 6),
        )
        self._last_screenshot = shot
        return shot

    def scale_tap(self, x: int, y: int) -> tuple[int, int]:
        """Scale screenshot-space coords using the last screenshot, else as-is."""
        shot = self._last_screenshot
        if shot is None or shot.width <= 0 or shot.height <= 0:
            return x, y
        if shot.width == shot.wm_width and shot.height == shot.wm_height:
            return x, y
        return map_screenshot_coords(
            x,
            y,
            image_width=shot.width,
            image_height=shot.height,
            wm_width=shot.wm_width,
            wm_height=shot.wm_height,
        )

    # ---------------------------------------------------------- input
    def tap(self, x: int, y: int) -> dict[str, Any]:
        self.require_device()
        xi, yi = int(x), int(y)
        p = self.run_adb("shell", "input", "tap", str(xi), str(yi), check=False)
        if p.returncode != 0:
            raise DriverError(self._decode(p.stderr)[:300] or "tap failed", code="tap_failed")
        return {"ok": True, "op": "tap", "x": xi, "y": yi}

    def long_press(self, x: int, y: int, duration_ms: int = 600) -> dict[str, Any]:
        """Long-press via zero-length swipe (input supports swipe duration)."""
        self.require_device()
        dur = max(1, int(duration_ms))
        xi, yi = int(x), int(y)
        p = self.run_adb(
            "shell",
            "input",
            "swipe",
            str(xi),
            str(yi),
            str(xi),
            str(yi),
            str(dur),
            check=False,
        )
        if p.returncode != 0:
            raise DriverError(self._decode(p.stderr)[:300] or "long_press failed", code="long_press_failed")
        return {"ok": True, "op": "long_press", "x": xi, "y": yi, "duration_ms": dur}

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
    ) -> dict[str, Any]:
        self.require_device()
        dur = max(0, int(duration_ms))
        args = ["shell", "input", "swipe", str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2))]
        if dur:
            args.append(str(dur))
        p = self.run_adb(*args, check=False)
        if p.returncode != 0:
            raise DriverError(self._decode(p.stderr)[:300] or "swipe failed", code="swipe_failed")
        return {
            "ok": True,
            "op": "swipe",
            "x1": int(x1),
            "y1": int(y1),
            "x2": int(x2),
            "y2": int(y2),
            "duration_ms": dur,
        }

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 400,
    ) -> dict[str, Any]:
        self.require_device()
        dur = max(0, int(duration_ms))
        p = self.run_adb(
            "shell",
            "input",
            "draganddrop",
            str(int(x1)),
            str(int(y1)),
            str(int(x2)),
            str(int(y2)),
            str(dur),
            check=False,
        )
        if p.returncode != 0:
            # Fallback to swipe if draganddrop is missing on a given image.
            return self.swipe(x1, y1, x2, y2, duration_ms=dur)
        return {
            "ok": True,
            "op": "drag",
            "x1": int(x1),
            "y1": int(y1),
            "x2": int(x2),
            "y2": int(y2),
            "duration_ms": dur,
        }

    def scroll(
        self,
        direction: str,
        distance: float = 0.6,
        duration_ms: int = 400,
        *,
        margin: float = DEFAULT_SCROLL_MARGIN,
        text: str | None = None,
        content_desc: str | None = None,
        resource_id: str | None = None,
        use_largest_scrollable: bool = False,
    ) -> dict[str, Any]:
        """Scroll inside a safe inner viewport. `down` reveals content below (swipe up).

        Default endpoints stay in the inner 25%–75% of the target rect so the
        gesture does not start in a status bar or collapsed app header. Optional
        ``text`` / ``content_desc`` / ``resource_id`` target a specific container
        from ``ui_tree`` (same matcher as ``tap_element``). ``use_largest_scrollable``
        picks the largest scrollable node when no matcher is given; helper
        failures fall back to the full ``wm size`` viewport.
        """
        self.require_device()
        d = direction.lower().strip()
        if d not in {"up", "down", "left", "right"}:
            raise DriverError("direction must be up, down, left, or right", code="invalid_direction")
        dist = max(0.05, min(0.95, float(distance)))
        w, h = self.wm_size()
        left, top, right, bottom = 0, 0, w, h
        target = "viewport"
        matched: dict[str, Any] | None = None

        if any([text, content_desc, resource_id]):
            matches = self.find_ui_element_matches(
                text=text, content_desc=content_desc, resource_id=resource_id
            )
            if not matches:
                raise DriverError("no matching UI element", code="element_not_found")
            node = matches[0]
            bounds = node_bounds(node)
            if bounds is None:
                raise DriverError("UI node has no center/bounds", code="element_bounds")
            left, top, right, bottom = bounds
            target = "element"
            matched = {
                "text": node.get("text"),
                "contentDesc": node.get("contentDesc") or node.get("content_desc"),
                "resourceId": node.get("resourceId") or node.get("resource_id"),
                "scrollable": bool(node.get("scrollable")),
                "bounds": {"left": left, "top": top, "right": right, "bottom": bottom},
            }
        elif use_largest_scrollable:
            try:
                tree = self.ui_tree(interactive_only=False)
                node = largest_scrollable_node(flatten_ui_nodes(tree))
            except HelperUnavailable:
                node = None
            if node is not None:
                bounds = node_bounds(node)
                if bounds is not None:
                    left, top, right, bottom = bounds
                    target = "largest_scrollable"
                    matched = {
                        "text": node.get("text"),
                        "contentDesc": node.get("contentDesc") or node.get("content_desc"),
                        "resourceId": node.get("resourceId") or node.get("resource_id"),
                        "scrollable": True,
                        "bounds": {"left": left, "top": top, "right": right, "bottom": bottom},
                    }

        x1, y1, x2, y2 = scroll_gesture_points(
            d,
            left=left,
            top=top,
            right=right,
            bottom=bottom,
            distance=dist,
            margin=margin,
        )
        result = self.swipe(x1, y1, x2, y2, duration_ms=duration_ms)
        result["op"] = "scroll"
        result["direction"] = d
        result["distance"] = dist
        result["margin"] = float(margin)
        result["target"] = target
        if matched is not None:
            result["matched"] = matched
        return result

    def type_text(
        self,
        text: str,
        *,
        clear: bool = False,
        submit: bool = False,
        prefer_helper: bool = True,
    ) -> dict[str, Any]:
        self.require_device()
        if not text and not clear:
            raise DriverError("text must be a non-empty string", code="invalid_value")
        used_helper = False
        if prefer_helper:
            h = self.helper_health()
            if h.get("ok"):
                body = self.helper_request(
                    "POST",
                    "/type",
                    {"text": text, "clear": clear, "submit": submit},
                )
                used_helper = True
                return {
                    "ok": True,
                    "op": "type",
                    "via": "helper",
                    "clear": clear,
                    "submit": submit,
                    "helper": body,
                }
        encoded = encode_adb_text(text)
        if clear:
            # KEYCODE_MOVE_END then many DEL — best-effort without helper.
            self.keyevent("MOVE_END")
            for _ in range(64):
                self.keyevent("DEL")
        p = self.run_adb("shell", "input", "text", encoded, check=False)
        if p.returncode != 0:
            raise DriverError(self._decode(p.stderr)[:300] or "type failed", code="type_failed")
        if submit:
            self.keyevent("ENTER")
        return {
            "ok": True,
            "op": "type",
            "via": "adb" if not used_helper else "helper",
            "clear": clear,
            "submit": submit,
        }

    def keyevent(
        self,
        key: str | int,
        *,
        longpress: bool = False,
        doubletap: bool = False,
    ) -> dict[str, Any]:
        self.require_device()
        code = resolve_key(key)
        args = ["shell", "input", "keyevent"]
        if longpress:
            args.append("--longpress")
        if doubletap:
            args.append("--doubletap")
        args.append(code)
        p = self.run_adb(*args, check=False)
        if p.returncode != 0:
            raise DriverError(self._decode(p.stderr)[:300] or "keyevent failed", code="keyevent_failed")
        return {
            "ok": True,
            "op": "keyevent",
            "key": code,
            "longpress": longpress,
            "doubletap": doubletap,
        }

    # ---------------------------------------------------------- apps
    def list_apps(self, user_only: bool = True) -> dict[str, Any]:
        self.require_device()
        args = ["shell", "pm", "list", "packages"]
        if user_only:
            args.append("-3")
        p = self.run_adb(*args, check=False)
        pkgs = sorted(_PKG_RE.findall(self._decode(p.stdout)))
        return {"ok": True, "user_only": user_only, "packages": pkgs}

    def launch_app(self, package: str, activity: str | None = None) -> dict[str, Any]:
        self.require_device()
        if activity:
            comp = activity if "/" in activity else f"{package}/{activity}"
            p = self.run_adb("shell", "am", "start", "-n", comp, check=False)
        else:
            resolved = self.run_adb(
                "shell",
                "cmd",
                "package",
                "resolve-activity",
                "--brief",
                "-c",
                "android.intent.category.LAUNCHER",
                package,
                check=False,
            )
            component = None
            if resolved.returncode == 0:
                component = parse_launcher_component(self._decode(resolved.stdout))
            if component:
                p = self.run_adb("shell", "am", "start", "-n", component, check=False)
            else:
                p = self.run_adb(
                    "shell",
                    "am",
                    "start",
                    "-a",
                    "android.intent.action.MAIN",
                    "-c",
                    "android.intent.category.LAUNCHER",
                    "-p",
                    package,
                    check=False,
                )
        if p.returncode != 0:
            raise DriverError(self._decode(p.stderr)[:300] or "launch failed", code="launch_failed")
        return {"ok": True, "op": "launch_app", "package": package, "activity": activity}

    def force_stop(self, package: str) -> dict[str, Any]:
        self.require_device()
        p = self.run_adb("shell", "am", "force-stop", package, check=False)
        if p.returncode != 0:
            raise DriverError(self._decode(p.stderr)[:300] or "force-stop failed", code="force_stop_failed")
        return {"ok": True, "op": "force_stop", "package": package}

    def open_url(self, url: str) -> dict[str, Any]:
        self.require_device()
        p = self.run_adb(
            "shell",
            "am",
            "start",
            "-a",
            "android.intent.action.VIEW",
            "-d",
            url,
            check=False,
        )
        if p.returncode != 0:
            raise DriverError(self._decode(p.stderr)[:300] or "open_url failed", code="open_url_failed")
        return {"ok": True, "op": "open_url", "url": url}

    def install_apk(self, path: str) -> dict[str, Any]:
        self.require_device()
        p = self.run_adb("install", "-r", "-g", path, timeout=max(self.config.timeout, 60), check=False)
        text = self._decode(p.stdout) + self._decode(p.stderr)
        ok = p.returncode == 0 and "Success" in text
        if not ok:
            raise DriverError(text[:400] or "install failed", code="install_failed")
        return {"ok": True, "op": "install_apk", "path": path}

    def uninstall_app(self, package: str) -> dict[str, Any]:
        self.require_device()
        p = self.run_adb("uninstall", package, check=False)
        text = self._decode(p.stdout) + self._decode(p.stderr)
        if p.returncode != 0:
            raise DriverError(text[:400] or "uninstall failed", code="uninstall_failed")
        return {"ok": True, "op": "uninstall_app", "package": package}

    def logcat(self, lines: int = 100, tag: str | None = None, level: str | None = None) -> dict[str, Any]:
        self.require_device()
        n = max(1, min(int(lines), 5000))
        args = ["logcat", "-d", "-t", str(n)]
        if tag and level:
            args.extend(["-s", f"{tag}:{level.upper()}"])
        elif tag:
            args.extend(["-s", tag])
        elif level:
            args.extend(["-s", f"*:{level.upper()}"])
        p = self.run_adb(*args, timeout=max(self.config.timeout, 20), check=False)
        text = self._decode(p.stdout)
        return {"ok": True, "lines": text.splitlines()[-n:], "raw_bytes": len(p.stdout or b"")}

    # ---------------------------------------------------------- recover
    def connect_adb(self, serial: str | None = None) -> dict[str, Any]:
        target = serial or self.config.serial
        if not target:
            ip = self.guest_ip()
            if not ip:
                raise DriverError("no ADB serial or Waydroid guest IP", code="no_serial")
            target = f"{ip}:5555"
        p = self._run(
            [self.config.adb, "connect", target],
            timeout=self.config.timeout,
            check=False,
        )
        self.config.serial = target
        return {
            "ok": p.returncode == 0,
            "serial": target,
            "detail": (self._decode(p.stdout) + self._decode(p.stderr)).strip()[:300],
        }

    def recover(self, action: str) -> dict[str, Any]:
        act = action.strip().lower()
        if act == "unfreeze":
            return self.unfreeze()
        if act == "reconnect_adb":
            serial = self.config.serial
            if serial:
                try:
                    self._run(
                        [self.config.adb, "disconnect", serial],
                        timeout=self.config.health_timeout,
                        check=False,
                    )
                except (AdbTimeout, AdbNotFound):
                    pass
            result = self.connect_adb()
            result["action"] = "reconnect_adb"
            result["adb"] = self.adb_state().value
            return result
        if act == "restart_session":
            stop = self._run(
                ["waydroid", "session", "stop"],
                timeout=max(self.config.timeout, 30),
                check=False,
            )
            start = self._run(
                ["waydroid", "session", "start"],
                timeout=max(self.config.timeout, 60),
                check=False,
            )
            return {
                "ok": start.returncode == 0,
                "action": "restart_session",
                "stop_code": stop.returncode,
                "start_code": start.returncode,
                "detail": (self._decode(start.stderr) + self._decode(start.stdout))[:400],
            }
        raise DriverError(
            "recover action must be unfreeze, reconnect_adb, or restart_session",
            code="invalid_recover",
        )

    # ---------------------------------------------------------- helper APK
    def ensure_helper_forward(self) -> dict[str, Any]:
        local = self.config.helper_host_port
        remote = self.config.helper_remote_port
        p = self.run_adb(
            "forward",
            f"tcp:{local}",
            f"tcp:{remote}",
            timeout=self.config.health_timeout,
            check=False,
        )
        return {
            "ok": p.returncode == 0,
            "local": f"tcp:{local}",
            "remote": f"tcp:{remote}",
            "detail": self._decode(p.stderr)[:200],
        }

    def helper_url(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"http://{self.config.helper_host}:{self.config.helper_host_port}{path}"

    def helper_request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        url = self.helper_url(path)
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, method=method.upper(), headers=headers)
        timeout = self.config.helper_timeout
        try:
            if self._helper_opener is not None:
                resp = self._helper_opener(req, timeout)
                raw = resp.read() if hasattr(resp, "read") else resp
                status = getattr(resp, "status", 200)
            else:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read()
                    status = getattr(resp, "status", 200)
        except urllib.error.HTTPError as e:
            payload = e.read() if hasattr(e, "read") else b""
            raise HelperUnavailable(f"helper HTTP {e.code}: {payload[:200]!r}") from e
        except (urllib.error.URLError, TimeoutError, OSError, ConnectionError) as e:
            raise HelperUnavailable(f"helper not reachable: {e}") from e
        if isinstance(raw, dict):
            return raw
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
        try:
            parsed: Any = json.loads(text) if text else {}
        except json.JSONDecodeError as e:
            raise HelperUnavailable(f"helper returned non-JSON (status {status})") from e
        if not isinstance(parsed, dict):
            return {"ok": status < 400, "data": parsed}
        parsed.setdefault("ok", status < 400)
        return parsed

    def helper_health(self) -> dict[str, Any]:
        try:
            self.ensure_helper_forward()
            body = self.helper_request("GET", "/health")
            body.setdefault("ok", True)
            return body
        except HelperUnavailable as e:
            return {"ok": False, "error": e.code, "message": str(e)}
        except DriverError as e:
            return {"ok": False, "error": e.code, "message": str(e)}

    def ui_tree(self, interactive_only: bool = True) -> dict[str, Any]:
        h = self.helper_health()
        if not h.get("ok"):
            raise HelperUnavailable(h.get("message"))
        return self.helper_request(
            "GET",
            "/ui-tree",
            query={"interactive_only": "true" if interactive_only else "false"},
        )

    def find_ui_element_matches(
        self,
        text: str | None = None,
        content_desc: str | None = None,
        resource_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Match helper-APK nodes: interactive tree first, then full-tree fallback.

        Same matcher as ``tap_element``. Empty list means not found; helper
        failures raise ``HelperUnavailable``.
        """
        if not any([text, content_desc, resource_id]):
            raise DriverError(
                "requires text, content_desc, or resource_id",
                code="missing_field",
            )
        # Prefer clickable/interactive nodes (fast). Labels like Settings'
        # text="Search" often live on a non-clickable TextView inside a
        # clickable parent — fall back to the full tree so tapping the
        # matched node's center still hits the enclosing container.
        tree = self.ui_tree(interactive_only=True)
        matches = match_ui_nodes(
            flatten_ui_nodes(tree),
            text=text,
            content_desc=content_desc,
            resource_id=resource_id,
        )
        if not matches:
            tree = self.ui_tree(interactive_only=False)
            matches = match_ui_nodes(
                flatten_ui_nodes(tree),
                text=text,
                content_desc=content_desc,
                resource_id=resource_id,
            )
        return matches

    def tap_element(
        self,
        text: str | None = None,
        content_desc: str | None = None,
        resource_id: str | None = None,
        index: int = 0,
    ) -> dict[str, Any]:
        matches = self.find_ui_element_matches(
            text=text, content_desc=content_desc, resource_id=resource_id
        )
        if not matches:
            raise DriverError("no matching UI element", code="element_not_found")
        if index < 0 or index >= len(matches):
            raise DriverError(
                f"element index {index} out of range (n={len(matches)})",
                code="element_index",
            )
        node = matches[index]
        cx, cy = _node_center(node)
        result = self.tap(cx, cy)
        result["op"] = "tap_element"
        result["matched"] = {
            "text": node.get("text"),
            "contentDesc": node.get("contentDesc") or node.get("content_desc"),
            "resourceId": node.get("resourceId") or node.get("resource_id"),
            "index": index,
            "cx": cx,
            "cy": cy,
        }
        result["match_count"] = len(matches)
        return result

    def wait_for_element(
        self,
        text: str | None = None,
        content_desc: str | None = None,
        resource_id: str | None = None,
        index: int = 0,
        timeout_ms: int = DEFAULT_WAIT_TIMEOUT_MS,
        poll_interval_ms: int = DEFAULT_WAIT_POLL_MS,
        *,
        sleeper: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> dict[str, Any]:
        """Poll ``ui_tree`` until a matching node appears, or raise ``wait_timeout``.

        Reuses the same matcher + interactive-then-full-tree fallback as
        ``tap_element``. Timeout is capped at ``MAX_WAIT_TIMEOUT_MS``.
        """
        timeout = max(1, min(int(timeout_ms), MAX_WAIT_TIMEOUT_MS))
        interval = max(MIN_WAIT_POLL_MS, min(int(poll_interval_ms), timeout))
        sleep_fn = sleeper or time.sleep
        now_fn = clock or time.monotonic
        deadline = now_fn() + timeout / 1000.0
        started = now_fn()
        polls = 0
        matches: list[dict[str, Any]] = []
        while True:
            polls += 1
            matches = self.find_ui_element_matches(
                text=text, content_desc=content_desc, resource_id=resource_id
            )
            if matches:
                break
            remaining = deadline - now_fn()
            if remaining <= 0:
                raise DriverError(
                    f"timed out after {timeout}ms waiting for UI element "
                    f"(text={text!r}, content_desc={content_desc!r}, "
                    f"resource_id={resource_id!r})",
                    code="wait_timeout",
                )
            sleep_fn(min(interval / 1000.0, remaining))

        if index < 0 or index >= len(matches):
            raise DriverError(
                f"element index {index} out of range (n={len(matches)})",
                code="element_index",
            )
        node = matches[index]
        cx, cy = _node_center(node)
        waited_ms = max(0, int(round((now_fn() - started) * 1000)))
        return {
            "ok": True,
            "op": "wait_for_element",
            "matched": {
                "text": node.get("text"),
                "contentDesc": node.get("contentDesc") or node.get("content_desc"),
                "resourceId": node.get("resourceId") or node.get("resource_id"),
                "index": index,
                "cx": cx,
                "cy": cy,
            },
            "match_count": len(matches),
            "polls": polls,
            "waited_ms": waited_ms,
            "timeout_ms": timeout,
            "poll_interval_ms": interval,
        }

    def set_mock_location(
        self,
        latitude: float,
        longitude: float,
        accuracy: float = 5.0,
    ) -> dict[str, Any]:
        """Inject a test location via Android 13 ``cmd location providers``.

        Waydroid has no GNSS hardware; ``location_mode=3`` alone is not enough.
        Enables shell mock-location (UID 2000), turns location on, and sets
        ``gps`` / ``network`` / ``fused`` test providers. Coordinates must be
        supplied by the caller — this method never hardcodes an address.
        """
        self.require_device()
        try:
            lat = float(latitude)
            lon = float(longitude)
            acc = float(accuracy)
        except (TypeError, ValueError) as e:
            raise DriverError("latitude, longitude, and accuracy must be numbers", code="invalid_location") from e
        if not -90.0 <= lat <= 90.0:
            raise DriverError("latitude must be between -90 and 90", code="invalid_location")
        if not -180.0 <= lon <= 180.0:
            raise DriverError("longitude must be between -180 and 180", code="invalid_location")
        if acc <= 0:
            raise DriverError("accuracy must be > 0 meters", code="invalid_location")

        loc = f"{lat},{lon}"
        acc_s = str(acc)
        steps: list[dict[str, Any]] = []

        def step(*args: str) -> bool:
            p = self.run_adb("shell", *args, check=False)
            detail = (self._decode(p.stdout) + self._decode(p.stderr)).strip()[:200]
            ok = p.returncode == 0
            steps.append({"argv": list(args), "ok": ok, "detail": detail or None})
            return ok

        step("appops", "set", str(SHELL_UID), "android:mock_location", "allow")
        step("settings", "put", "secure", "location_mode", "3")
        step("cmd", "location", "set-location-enabled", "true")

        providers_ok: list[str] = []
        for provider in MOCK_LOCATION_PROVIDERS:
            step("cmd", "location", "providers", "add-test-provider", provider)
            step("cmd", "location", "providers", "set-test-provider-enabled", provider, "true")
            if step(
                "cmd",
                "location",
                "providers",
                "set-test-provider-location",
                provider,
                "--location",
                loc,
                "--accuracy",
                acc_s,
            ):
                providers_ok.append(provider)

        if not providers_ok:
            raise DriverError(
                "failed to set gps/network/fused test provider location",
                code="mock_location_failed",
            )
        return {
            "ok": True,
            "op": "set_mock_location",
            "latitude": lat,
            "longitude": lon,
            "accuracy": acc,
            "providers": providers_ok,
            "steps": steps,
        }

    def clipboard_get(self) -> dict[str, Any]:
        h = self.helper_health()
        if not h.get("ok"):
            raise HelperUnavailable(h.get("message"))
        body = self.helper_request("GET", "/clipboard")
        return {"ok": True, "text": body.get("text", "")}

    def clipboard_set(self, text: str) -> dict[str, Any]:
        h = self.helper_health()
        if not h.get("ok"):
            raise HelperUnavailable(h.get("message"))
        self.helper_request("POST", "/clipboard", {"text": text})
        return {"ok": True, "op": "clipboard_set"}


def _node_center(node: dict[str, Any]) -> tuple[int, int]:
    if isinstance(node.get("cx"), int) and isinstance(node.get("cy"), int):
        return int(node["cx"]), int(node["cy"])
    center = node.get("center")
    if isinstance(center, (list, tuple)) and len(center) >= 2:
        return int(center[0]), int(center[1])
    bounds = node_bounds(node)
    if bounds is not None:
        l, t, r, b = bounds
        return (l + r) // 2, (t + b) // 2
    raise DriverError("UI node has no center/bounds", code="element_bounds")


def settle(settle_ms: int) -> None:
    if settle_ms and settle_ms > 0:
        time.sleep(settle_ms / 1000.0)
