#!/bin/bash
# Keeps signal-cli connected so messages arrive in real time instead of on a poll.
# Started by the service manager (launchd on macOS, systemd on Linux); never run it
# by hand while the service is running.
#
# IMPORTANT: while this runs it holds the account store. Never run a separate
# `signal-cli send/receive/listGroups` against the same account. Use the JSON-RPC
# socket (send.py, join-check.py) instead, or the store can be corrupted and the
# second process hangs.
set -uo pipefail
DIR="${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}"
cfg() { python3 -c "import json,sys;print(json.load(open('$DIR/config.json')).get(sys.argv[1]) or '')" "$1"; }

ACCOUNT=$(cfg account)
SIGNAL_CLI=$(cfg signal_cli)
[ -n "$SIGNAL_CLI" ] || SIGNAL_CLI=$(command -v signal-cli || true)
if [ -z "$ACCOUNT" ] || [ -z "$SIGNAL_CLI" ] || [ ! -x "$SIGNAL_CLI" ]; then
  echo "$(date -u +%FT%TZ) cannot start: account or signal-cli missing (check config.json)" >> "$DIR/daemon.log"
  exit 1
fi

# After a crash or power loss the socket file survives and blocks the bind
# ("Address already in use"), so the service respawns forever. Remove it only when no
# signal-cli for this account is running (a live daemon must keep its socket).
if [ -S "$DIR/socket" ] && ! pgrep -f "signal-cli -a ${ACCOUNT//+/\\+}" >/dev/null; then
  echo "$(date -u +%FT%TZ) removing stale socket" >> "$DIR/daemon.log"
  rm -f "$DIR/socket"
fi

# stdout (one JSON envelope per line) is the permanent inbound record: signal-cli keeps
# no history, so anything not written here is gone.
exec "$SIGNAL_CLI" -a "$ACCOUNT" -o json daemon \
  --socket "$DIR/socket" \
  --receive-mode=on-start \
  >> "$DIR/messages.jsonl" 2>> "$DIR/daemon.log"
