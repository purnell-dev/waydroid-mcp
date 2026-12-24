"""Public-safety and contract checks for systemd templates (no private data)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = ROOT / "deploy" / "systemd"


def test_mock_location_template_is_generic() -> None:
    script = (SYSTEMD / "waydroid-mock-location.sh").read_text(encoding="utf-8")
    unit = (SYSTEMD / "waydroid-mock-location.service").read_text(encoding="utf-8")
    assert "MOCK_LAT:-0.0" in script
    assert "MOCK_LON:-0.0" in script
    assert "MOCK_ACCURACY:-5" in script
    assert "MOCK_INTERVAL:-5" in script
    assert "cmd location providers" in script
    assert "appops set 2000 android:mock_location allow" in script
    assert "San Francisco" in script  # comment-only example
    assert "EnvironmentFile=-%h/.config/waydroid-computer-use.env" in unit
    assert "ExecStart=%h/bin/waydroid-mock-location.sh" in unit
    assert "MOCK_LAT=0.0" in unit
    rfc1918 = re.compile(
        r"\b(?:10\.\d+\.\d+\.\d+|192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[0-1])\.\d+\.\d+)\b"
    )
    for blob in (script, unit):
        assert rfc1918.search(blob) is None
        assert "home.arpa" not in blob


def test_gnome_session_waits_for_wayland0_and_sets_size() -> None:
    unit = (SYSTEMD / "waydroid-session-gnome.service").read_text(encoding="utf-8")
    script = (SYSTEMD / "waydroid-session-gnome-start.sh").read_text(encoding="utf-8")
    assert "WAYLAND_DISPLAY=wayland-0" in unit
    assert "ExecStartPre" in unit
    assert "${XDG_RUNTIME_DIR}/wayland-0" in unit
    assert "persist.waydroid.width" in unit
    assert "persist.waydroid.height" in unit
    assert "Conflicts=waydroid-weston.service waydroid-session.service" in unit
    assert "EnvironmentFile=-%h/.config/waydroid-computer-use.env" in unit
    assert "wayland-0" in script
    assert "persist.waydroid.width" in script
    assert "persist.waydroid.height" in script
    assert "$HOME/waydroid-computer-use" not in unit  # session binary is /usr/bin/waydroid


def test_existing_unit_paths_unchanged() -> None:
    control = (SYSTEMD / "waydroid-control-start.sh").read_text(encoding="utf-8")
    mcp = (SYSTEMD / "waydroid-mcp-start.sh").read_text(encoding="utf-8")
    weston = (SYSTEMD / "waydroid-weston.service").read_text(encoding="utf-8")
    session = (SYSTEMD / "waydroid-session.service").read_text(encoding="utf-8")
    assert "$HOME/waydroid-computer-use/control/http_server.py" in control
    assert 'WAYDROID_REPO:-$HOME/waydroid-computer-use' in mcp
    assert "EnvironmentFile=-%h/.config/waydroid-computer-use.env" in weston
    assert "WAYLAND_DISPLAY=wayland-waydroid" in weston
    assert "WAYLAND_DISPLAY=wayland-waydroid" in session
    assert "After=waydroid-weston.service" in session
