from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlparse
from urllib.request import Request

import pytest

from control.driver import DriverConfig, WaydroidDriver


def make_noise_png(width: int = 800, height: int = 800) -> bytes:
    """High-entropy RGB PNG. zlib cannot shrink it; typically well over 1 MiB."""
    pytest.importorskip("PIL")
    import os
    from io import BytesIO

    from PIL import Image

    im = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def make_png(width: int = 8, height: int = 8, rgb: tuple[int, int, int] = (0, 128, 255)) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b""
    row = bytes(rgb) * width
    for _ in range(height):
        raw += b"\x00" + row
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


@dataclass
class FakeProc:
    stdout: bytes = b""
    stderr: bytes = b""
    returncode: int = 0


class FakeRunner:
    """Programmable subprocess runner for WaydroidDriver tests."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.inputs: list[bytes | None] = []
        self.devices_text = "List of devices attached\n192.0.2.10:5555\tdevice\n"
        self.get_state = "device\n"
        self.shell: dict[tuple[str, ...], FakeProc] = {}
        self.default_shell = FakeProc(b"")
        self.exec_out: dict[str, FakeProc] = {}
        self.forward = FakeProc(b"18768\n")
        self.connect = FakeProc(b"connected to 192.0.2.10:5555\n")
        self.disconnect = FakeProc(b"disconnected\n")
        self.install = FakeProc(b"Success\n")
        self.uninstall = FakeProc(b"Success\n")
        self.logcat = FakeProc(b"I/Test: hello\n")
        self.waydroid_status = (
            "Session:\tRUNNING\n"
            "Container:\tRUNNING\n"
            "IP address:\t192.0.2.10\n"
        )
        self.sudo: dict[str, FakeProc] = {}
        self.missing_adb = False

    def set_shell(self, *parts: str, stdout: str = "", stderr: str = "", returncode: int = 0) -> None:
        self.shell[parts] = FakeProc(stdout.encode(), stderr.encode(), returncode)

    def __call__(
        self,
        argv: list[str],
        *,
        timeout: float,
        input_bytes: bytes | None = None,
        check: bool = False,
        env: dict[str, str] | None = None,
    ) -> FakeProc:
        self.calls.append(list(argv))
        self.inputs.append(input_bytes)
        if self.missing_adb and argv and argv[0] == "adb":
            raise FileNotFoundError("adb")
        if argv[:1] == ["sudo"]:
            if "tee" in argv:
                return self.sudo.get("tee", FakeProc(b"0\n"))
            path = argv[-1]
            if "missing" in path or path in {"/nope"}:
                return FakeProc(b"", b"No such file", 1)
            return self.sudo.get(path, FakeProc(b"0\n"))
        if argv[:1] == ["waydroid"] or (len(argv) >= 3 and argv[:2] == ["bash", "-lc"]):
            if argv[:1] == ["waydroid"] and "session" in argv:
                return FakeProc(b"")
            return FakeProc(self.waydroid_status.encode())
        if argv[:1] != ["adb"]:
            return FakeProc(b"", b"unknown", 1)

        rest = argv[1:]
        if rest[:2] == ["-s", rest[1] if len(rest) > 1 else ""]:
            rest = rest[2:]
        if rest == ["devices"] or rest == ["devices", "-l"]:
            return FakeProc(self.devices_text.encode())
        if rest == ["get-state"]:
            return FakeProc(self.get_state.encode())
        if rest[:1] == ["connect"]:
            return self.connect
        if rest[:1] == ["disconnect"]:
            return self.disconnect
        if rest[:1] == ["forward"]:
            return self.forward
        if rest[:1] == ["install"]:
            return self.install
        if rest[:1] == ["uninstall"]:
            return self.uninstall
        if rest[:1] == ["logcat"]:
            return self.logcat
        if rest[:1] == ["exec-out"]:
            key = " ".join(rest[1:])
            return self.exec_out.get(key, self.exec_out.get("screencap -p", FakeProc(make_png())))
        if rest[:1] == ["shell"]:
            parts = tuple(rest[1:])
            if parts in self.shell:
                return self.shell[parts]
            # Prefix match for am start extras / resolve-activity
            for key, proc in self.shell.items():
                if parts[: len(key)] == key:
                    return proc
            if parts[:1] == ("echo",) and parts[1:] == ("ok",):
                return FakeProc(b"ok\n")
            return self.default_shell
        return FakeProc(b"", b"unhandled " + b" ".join(a.encode() for a in argv), 1)


class FakeHelperResponse:
    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._payload = payload
        self.status = status

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()


class FakeHelper:
    def __init__(self) -> None:
        self.clipboard = "clip"
        self.typed: list[dict[str, Any]] = []
        self.tree = {
            "ok": True,
            "nodes": [
                {
                    "index": 0,
                    "text": "Play Store",
                    "contentDesc": "Play Store",
                    "resourceId": "com.android.vending:id/icon",
                    "class": "android.widget.TextView",
                    "clickable": True,
                    "editable": False,
                    "scrollable": False,
                    "checked": False,
                    "bounds": {"left": 10, "top": 20, "right": 110, "bottom": 80},
                    "cx": 60,
                    "cy": 50,
                    "center": [60, 50],
                }
            ],
        }
        self.fail = False
        self.full_tree: dict[str, Any] | None = None
        self.ui_tree_queries: list[bool] = []
        self.tree_fn: Any = None

    def __call__(self, req: Request, timeout: float) -> FakeHelperResponse:
        if self.fail:
            raise ConnectionError("helper down")
        parsed = urlparse(req.full_url)
        path = parsed.path
        method = req.get_method()
        raw = req.data or b""
        body = json.loads(raw.decode() or "{}") if raw else {}
        if path == "/health" and method == "GET":
            return FakeHelperResponse({"ok": True, "service": "waydroid-helper"})
        if path == "/ui-tree" and method == "GET":
            qs = parse_qs(parsed.query)
            interactive = (qs.get("interactive_only") or ["true"])[0].lower() != "false"
            self.ui_tree_queries.append(interactive)
            if self.tree_fn is not None:
                payload = self.tree_fn(interactive)
            else:
                payload = self.tree if interactive else (self.full_tree or self.tree)
            return FakeHelperResponse(payload)
        if path == "/type" and method == "POST":
            self.typed.append(body)
            return FakeHelperResponse({"ok": True, "typed": body.get("text", "")})
        if path == "/clipboard" and method == "GET":
            return FakeHelperResponse({"ok": True, "text": self.clipboard})
        if path == "/clipboard" and method == "POST":
            self.clipboard = str(body.get("text", ""))
            return FakeHelperResponse({"ok": True})
        return FakeHelperResponse({"ok": False, "error": "not_found"}, status=404)


@pytest.fixture
def fake_runner() -> FakeRunner:
    runner = FakeRunner()
    runner.set_shell("wm", "size", stdout="Physical size: 1080x1888\n")
    runner.set_shell("wm", "density", stdout="Physical density: 180\n")
    runner.set_shell(
        "dumpsys",
        "window",
        stdout="mCurrentFocus=Window{abc u0 com.android.settings/com.android.settings.Settings}\n",
    )
    runner.set_shell(
        "dumpsys",
        "activity",
        "activities",
        stdout="topResumedActivity=ActivityRecord{xyz u0 com.android.settings/.Settings t1}\n",
    )
    runner.set_shell("echo", "ok", stdout="ok\n")
    runner.set_shell("input", "tap", "100", "200")
    runner.set_shell("pm", "list", "packages", "-3", stdout="package:com.android.vending\n")
    runner.set_shell("pm", "list", "packages", stdout="package:com.android.vending\npackage:android\n")
    runner.exec_out["screencap -p"] = FakeProc(make_png(1080, 1888))
    return runner


@pytest.fixture
def driver(fake_runner: FakeRunner) -> WaydroidDriver:
    cfg = DriverConfig(adb="adb", serial="192.0.2.10:5555", freeze_path="/tmp/missing-cgroup-freeze")
    helper = FakeHelper()
    drv = WaydroidDriver(cfg, runner=fake_runner, helper_opener=helper)
    drv._test_helper = helper  # type: ignore[attr-defined]
    drv._test_runner = fake_runner  # type: ignore[attr-defined]
    return drv
