#!/usr/bin/env bash
# Start a Waydroid session against an existing GNOME/Mutter wayland-0 socket
# (non-headless). Does not launch Weston.
#
# persist.waydroid.width/height size the Android window. Defaults match the
# headless Weston template (1080x1920). Override via WAYDROID_WIDTH/HEIGHT
# (or WESTON_WIDTH/HEIGHT) in $HOME/.config/waydroid-computer-use.env.
set -euo pipefail

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
SOCKET="${XDG_RUNTIME_DIR}/${WAYLAND_DISPLAY}"
TIMEOUT="${WAYLAND_SOCKET_TIMEOUT:-60}"
WIDTH="${WAYDROID_WIDTH:-${WESTON_WIDTH:-1080}}"
HEIGHT="${WAYDROID_HEIGHT:-${WESTON_HEIGHT:-1920}}"

n=0
while [[ ! -S "$SOCKET" ]]; do
  n=$((n + 1))
  if (( n > TIMEOUT )); then
    echo "wayland socket not ready: $SOCKET (waited ${TIMEOUT}s)" >&2
    exit 1
  fi
  sleep 1
done

# Best-effort; the system waydroid-container.service must already be up.
waydroid prop set persist.waydroid.width "$WIDTH" || true
waydroid prop set persist.waydroid.height "$HEIGHT" || true

exec /usr/bin/waydroid session start
