#!/bin/bash
# Normalize CRLF from Windows bind-mount, then run start.sh.
set -e

if [ ! -f /start.sh ]; then
  echo "[ibkr-trading-bot] missing /start.sh — use docker compose and mount docker/start.sh"
  exit 1
fi

_runtime=/tmp/start-runtime.sh
tr -d '\r' < /start.sh > "${_runtime}"
chmod +x "${_runtime}"
exec bash "${_runtime}" "$@"
