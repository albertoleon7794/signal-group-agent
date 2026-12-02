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

# Plain mode (the default, exactly as before the session hardening existed): signal-cli listens on
# <home>/socket itself and stdout is appended to messages.jsonl. No scope filter, no proxy, no send ledger.
# The hardened mode below needs config.json "session_hardening": true or a worker level above off.
HARDENED=$(python3 -I -c "
import json, sys
sys.path.insert(0, sys.argv[1])
import workercfg
print(1 if workercfg.hardened(json.load(open(sys.argv[1] + '/config.json'))) else 0)" "$DIR" 2>/dev/null || echo 0)
if [ "$HARDENED" != 1 ]; then
  if [ -S "$DIR/socket" ] && ! pgrep -u "$(id -u)" -f "signal-cli -a ${ACCOUNT//+/\\+}" >/dev/null; then
    echo "$(date -u +%FT%TZ) removing stale socket" >> "$DIR/daemon.log"
    rm -f "$DIR/socket"
  fi
  exec "$SIGNAL_CLI" -a "$ACCOUNT" -o json daemon \
    --socket "$DIR/socket" \
    --receive-mode=on-start \
    >> "$DIR/messages.jsonl" 2>> "$DIR/daemon.log"
fi

# signal-cli listens on a PRIVATE socket, <home>/rpc/socket: the agent's sandbox hides <home>/rpc
# (a directory, so it stays hidden when the socket inside is recreated). rpc-proxy.py listens on
# <home>/socket, the path the agent's scripts use, forwards JSON-RPC unchanged, and records every
# successful `send` in <home>/sent.jsonl (the sealed send ledger: the home is read-only to the
# agent). The worker's dispatcher trusts that ledger, never the agent's own audit log, for
# "the owner approved this message of the agent's" (task.py submit --approved-msg).
RPC_DIR="$DIR/rpc"
UPSTREAM="$RPC_DIR/socket"
if ! mkdir -p -m 700 "$RPC_DIR" || ! chmod 700 "$RPC_DIR"; then
  echo "$(date -u +%FT%TZ) cannot start: cannot create $RPC_DIR" >> "$DIR/daemon.log"
  exit 1
fi

# After a crash or power loss the socket file survives and blocks the bind
# ("Address already in use"), so the service respawns forever. Remove it only when no
# signal-cli for this account is running (a live daemon must keep its socket). The proxy
# clears a stale <home>/socket itself.
if [ -S "$UPSTREAM" ] && ! pgrep -u "$(id -u)" -f "signal-cli -a ${ACCOUNT//+/\\+}" >/dev/null; then
  echo "$(date -u +%FT%TZ) removing stale socket" >> "$DIR/daemon.log"
  rm -f "$UPSTREAM"
fi

# stdout (one JSON envelope per line) is the permanent inbound record: signal-cli keeps
# no history, so anything not written here is gone. scope-filter.py splits it: the chats
# allowed in config.json go to messages.jsonl (all the agent reads), everything else to
# out-of-scope.jsonl.
#
# The two run side by side through a FIFO, with the proxy next to them, and this script watches
# all three. If ANY exits, it stops the others and exits non-zero so the service manager restarts
# them together (no lockout: a dead proxy never leaves the agent cut off for longer than a restart,
# nor signal-cli reachable unrecorded). A plain pipe would leave signal-cli running into a dead
# pipe while nothing gets recorded.
FIFO="$DIR/capture.fifo"
rm -f "$FIFO"
if ! mkfifo -m 600 "$FIFO"; then
  echo "$(date -u +%FT%TZ) cannot start: mkfifo $FIFO failed" >> "$DIR/daemon.log"
  exit 1
fi
python3 -u "$DIR/scope-filter.py" < "$FIFO" 2>> "$DIR/daemon.log" &
FILTER=$!
"$SIGNAL_CLI" -a "$ACCOUNT" -o json daemon \
  --socket "$UPSTREAM" \
  --receive-mode=on-start \
  > "$FIFO" 2>> "$DIR/daemon.log" &
CLI=$!
python3 -u "$DIR/rpc-proxy.py" --listen "$DIR/socket" --upstream "$UPSTREAM" \
  --ledger "$DIR/sent.jsonl" 2>> "$DIR/daemon.log" &
PROXY=$!

# signal-cli can hang on SIGTERM; don't wait for it forever (that would leave the service
# "active" with nothing recording). Escalate to SIGKILL after 15 s.
#
# Stop signal-cli first and let the filter drain: once signal-cli exits, the FIFO hits EOF
# and the filter writes its last lines and exits by itself. Killing both at once could
# drop lines signal-cli wrote while shutting down. Total stays under TimeoutStopSec=20.
stop() {
  kill "$PROXY" 2>/dev/null                    # no new requests while signal-cli shuts down
  kill "$CLI" 2>/dev/null
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14; do
    kill -0 "$CLI" 2>/dev/null || break
    sleep 1
  done
  kill -9 "$CLI" 2>/dev/null
  for _ in 1 2 3; do
    kill -0 "$FILTER" 2>/dev/null || break
    sleep 1
  done
  kill -9 "$FILTER" 2>/dev/null
  kill -9 "$PROXY" 2>/dev/null
  wait
  rm -f "$FIFO"
}
trap 'stop; exit 0' TERM INT HUP

while kill -0 "$CLI" 2>/dev/null && kill -0 "$FILTER" 2>/dev/null && kill -0 "$PROXY" 2>/dev/null; do
  sleep 2
done
echo "$(date -u +%FT%TZ) capture stopped (signal-cli, scope-filter or rpc-proxy exited); restarting all three" >> "$DIR/daemon.log"
stop
exit 1
