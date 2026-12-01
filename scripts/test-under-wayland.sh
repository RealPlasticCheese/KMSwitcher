#!/bin/sh
# Run an installer smoke test against a disposable, hardware-free Wayland session.
set -eu
runtime=$(mktemp -d)
export XDG_RUNTIME_DIR="$runtime"
export WAYLAND_DISPLAY=kms-test
export XDG_SESSION_TYPE=wayland
export QT_QPA_PLATFORM=wayland
weston --backend=headless --socket="$WAYLAND_DISPLAY" --idle-time=0 --no-config --log="$runtime/weston.log" &
compositor=$!
trap 'kill "$compositor" 2>/dev/null || true; wait "$compositor" 2>/dev/null || true' EXIT
for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if [ -S "$runtime/$WAYLAND_DISPLAY" ]; then
        "$@"
        exit
    fi
    sleep 0.5
done
cat "$runtime/weston.log" >&2
exit 1
