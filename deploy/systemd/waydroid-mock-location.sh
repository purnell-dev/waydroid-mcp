#!/usr/bin/env bash
# Periodically inject a generic test location into the Waydroid guest.
# Waydroid has no GNSS hardware; location_mode=3 is not enough on Android 13.
#
# Coordinates come from the environment only. Defaults are Null Island (0,0).
# Override in $HOME/.config/waydroid-computer-use.env, for example:
#   MOCK_LAT=37.7749
#   MOCK_LON=-122.4194   # San Francisco — example only, not a user address
#   MOCK_ACCURACY=5
#   MOCK_INTERVAL=5
set -euo pipefail

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

LAT="${MOCK_LAT:-0.0}"
LON="${MOCK_LON:-0.0}"
ACC="${MOCK_ACCURACY:-5}"
INTERVAL="${MOCK_INTERVAL:-5}"
ADB_CONNECT_TIMEOUT="${ADB_CONNECT_TIMEOUT:-15}"
WAYDROID_IP_TIMEOUT="${WAYDROID_IP_TIMEOUT:-90}"
SERIAL="${ADB_SERIAL:-}"

if [[ -z "$SERIAL" ]]; then
  deadline=$((SECONDS + WAYDROID_IP_TIMEOUT))
  while (( SECONDS < deadline )); do
    guest_ip=$(waydroid status 2>/dev/null | sed -n 's/^IP address:[[:space:]]*//p' | tr -d '[:space:]')
    if [[ -n "$guest_ip" && "$guest_ip" != "UNKNOWN" ]]; then
      SERIAL="$guest_ip:5555"
      break
    fi
    sleep 2
  done
fi

if [[ -z "$SERIAL" ]]; then
  echo "Waydroid guest serial unavailable after ${WAYDROID_IP_TIMEOUT}s" >&2
  exit 1
fi

timeout "$ADB_CONNECT_TIMEOUT" adb connect "$SERIAL" >/dev/null || true
timeout "$ADB_CONNECT_TIMEOUT" adb -s "$SERIAL" wait-for-device || true

inject() {
  adb -s "$SERIAL" shell appops set 2000 android:mock_location allow >/dev/null || true
  adb -s "$SERIAL" shell settings put secure location_mode 3 >/dev/null || true
  adb -s "$SERIAL" shell cmd location set-location-enabled true >/dev/null || true
  for provider in gps network fused; do
    adb -s "$SERIAL" shell cmd location providers add-test-provider "$provider" >/dev/null || true
    adb -s "$SERIAL" shell cmd location providers set-test-provider-enabled "$provider" true >/dev/null || true
    adb -s "$SERIAL" shell cmd location providers set-test-provider-location \
      "$provider" --location "${LAT},${LON}" --accuracy "$ACC" >/dev/null || true
  done
}

while true; do
  inject
  sleep "$INTERVAL"
done
