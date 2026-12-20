#!/bin/sh
set -e

APP_ROOT="/usr/lib/lineboot"
export PYTHONPATH="${APP_ROOT}:${APP_ROOT}/vendor:${PYTHONPATH:-}"

if [ "${1:-}" = "--mock" ] || [ "${1:-}" = "--smoke-exit" ] || [ "$(id -u)" = "0" ]; then
    exec python3 -m lineboot "$@"
fi

if command -v pkexec >/dev/null 2>&1 && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    exec pkexec env DISPLAY="${DISPLAY:-}" XAUTHORITY="${XAUTHORITY:-}" WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-}" XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-}" "${APP_ROOT}/lineboot-exec.sh" "$@"
fi

if command -v sudo >/dev/null 2>&1; then
    exec sudo -E python3 -m lineboot "$@"
fi

exec python3 -m lineboot "$@"
