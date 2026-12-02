#!/usr/bin/env bash
# Link signal-cli as a secondary device of the agent's dedicated number, show the
# QR code to scan, sync once, and print the number and UUID for config.json.
#
#   ./link-device.sh ["device name"]
#
# Run this BEFORE starting the service: while the daemon runs it owns the account,
# and a second signal-cli process would fight it.
set -euo pipefail
NAME="${1:-signal-group-agent}"
CLI="$(command -v signal-cli || true)"
[ -n "$CLI" ] || { echo "error: signal-cli not found; install it first (README)" >&2; exit 1; }
if pgrep -u "$(id -u)" -f "signal-cli .*daemon" >/dev/null; then
  echo "error: a signal-cli daemon of yours is running; stop the service first (./install.sh --uninstall-service)" >&2
  exit 1
fi

OUT="$(mktemp)"
trap 'rm -f "$OUT"' EXIT
"$CLI" link -n "$NAME" >"$OUT" 2>&1 &
PID=$!
URI=""
for _ in $(seq 1 60); do
  URI="$(grep -m1 -o 'sgnl://[^[:space:]]*' "$OUT" || true)"
  [ -n "$URI" ] && break
  kill -0 "$PID" 2>/dev/null || break
  sleep 1
done
if [ -z "$URI" ]; then
  cat "$OUT" >&2
  kill "$PID" 2>/dev/null || true
  echo "error: signal-cli did not print a link URI" >&2
  exit 1
fi

if command -v qrencode >/dev/null; then
  qrencode -t ansiutf8 "$URI"
else
  echo "(install qrencode to see a QR code here; or paste this into any QR generator you trust)"
  echo "$URI"
fi
echo
echo "On the agent's phone: Signal > Settings > Linked devices > Link new device, and scan."
echo "Waiting for the phone..."
wait "$PID" || { cat "$OUT" >&2; echo "error: linking failed" >&2; exit 1; }

NUMBER="$(grep -m1 -oE '\+[0-9]{7,15}' "$OUT" || true)"
if [ -n "$NUMBER" ]; then
  echo "Linked to $NUMBER. Syncing once (this can take a minute)..."
  "$CLI" -a "$NUMBER" receive -t 20 >/dev/null 2>&1 || true
fi
python3 - <<'PY'
import json, os
p = os.path.expanduser("~/.local/share/signal-cli/data/accounts.json")
for a in json.load(open(p)).get("accounts", []):
    print(f"account: {a.get('number')}   agent_uuid: {a.get('uuid')}")
PY
echo "Put these two values in ~/.signal-agent/config.json."
