#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LOG_DIR="$PROJECT_DIR/logs"
PID_FILE="$LOG_DIR/collector.pid"
COLLECTOR_LOG="$LOG_DIR/collector.log"
UV_BIN="${UV_BIN:-$HOME/.local/bin/uv}"

mkdir -p "$LOG_DIR"

if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE")
    if kill -0 "$PID" 2>/dev/null; then
        exit 0
    fi
fi

EXISTING_PID=$(pgrep -f "[p]ython -m collector worker" | head -n 1 || true)
if [ -n "$EXISTING_PID" ]; then
    echo "$EXISTING_PID" > "$PID_FILE"
    exit 0
fi

cd "$PROJECT_DIR"
nohup setsid "$UV_BIN" run python -m collector worker >> "$COLLECTOR_LOG" 2>&1 < /dev/null &
NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"
echo "[$(date -u '+%Y-%m-%d %H:%M:%S UTC')] Started AuctionRadar collector worker (PID=$NEW_PID)" >> "$COLLECTOR_LOG"
