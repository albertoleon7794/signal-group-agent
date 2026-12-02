#!/bin/bash
# The one command a session runs on waking, on every heartbeat, and after any restart.
# Recovery should never depend on remembering a prose instruction; this is one screen
# with nothing to forget. Works on macOS (launchd) and Linux (systemd --user).
usage() {
  cat <<'USAGE'
usage: bash resume.sh [--peek]

Health and catch-up check: mute state, daemon, unanswered chats, new messages,
untriaged rows and overdue promises. A normal run INGESTS new messages: it files
tracker rows and re-renders the tracker page in the data dir.

  --peek   read-only: show the same information but write nothing (no tracker
           rows, no re-render, nothing in the data dir). New messages are listed
           as "would ingest". To check on a live agent from outside, use --peek.
  -h, --help   this text
USAGE
}
PEEK=0
for arg in "$@"; do
  case "$arg" in
    --peek) PEEK=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "resume.sh: unknown argument: $arg" >&2; usage >&2; exit 2 ;;
  esac
done
if [ "$PEEK" = 1 ]; then
  # agentcfg.py and reports.py honour this: no data dir created, no row filed, no render.
  export SIGNAL_AGENT_READONLY=1 PYTHONDONTWRITEBYTECODE=1
fi
DIR="${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}"
cd "$DIR" || exit 1
SERVICE=$(python3 -c "import json;print(json.load(open('config.json')).get('service_name') or 'signal-agent')")
echo "=========== SIGNAL AGENT: RESUME CHECK  $(date -u +%Y-%m-%dT%H:%M:%SZ) ==========="
[ "$PEEK" = 1 ] && echo "PEEK (read-only): nothing will be ingested or written; the live agent still owns ingest"

[ -e PAUSED ] && echo "!! AGENT MUTED: $DIR/PAUSED exists; it will not send" || echo "agent: not muted"

echo; echo "--- daemon ---"
PID=$(pgrep -u "$(id -u)" -f "signal-cli -a .* daemon" | head -1)
UPTIME=$(ps -o etime= -p "${PID:-0}" 2>/dev/null | tr -d ' ')
case "$(uname -s)" in
  Darwin)
    if launchctl list | grep -q "local.$SERVICE"; then
      echo "launchd job local.$SERVICE: loaded   pid: ${PID:-none}   uptime: ${UPTIME:-?}"
    else
      echo "!! launchd job local.$SERVICE NOT loaded"
    fi ;;
  Linux)
    STATE=$(systemctl --user is-active "$SERVICE.service" 2>/dev/null)
    if [ "$STATE" = "active" ]; then
      echo "systemd unit $SERVICE.service: active   pid: ${PID:-none}   uptime: ${UPTIME:-?}"
    else
      echo "!! systemd unit $SERVICE.service is ${STATE:-unknown}"
    fi ;;
esac
# A live process is not the same as a serving one. `version` is a safe probe;
# do NOT use listDevices here (it can make the daemon time out).
# Read until the response to our request: an inbound notification can arrive first.
V=$(python3 daemonrpc.py version 2>/dev/null | python3 -c "import json,sys;print(json.load(sys.stdin)['version'])" 2>/dev/null)
[ -n "$V" ] && echo "socket: $V - serving" || echo "!! socket did not answer: daemon may be wedged"
# A daemon that keeps dying is invisible without this: the service manager silently respawns it.
R=$(grep -c "Starting daemon\|InitialisationException\|Exception in thread" daemon.log 2>/dev/null); R=${R:-0}
echo "daemon.log incident lines: $R  (a rising count means it is restarting)"

hardened_on() {  # true with config.json session_hardening, or a worker level above off (README: Guardrail levels)
  python3 -I -B -c '
import json, os, sys
sys.path.insert(0, ".")
import workercfg
sys.exit(0 if workercfg.hardened(json.load(open("config.json"))) else 1)' 2>/dev/null
}
if hardened_on; then
  echo; echo "--- did anyone go unanswered while we were away? (@mentions and direct messages, per chat) ---"
  python3 unanswered.py
else
  echo; echo "--- did anyone go unanswered while we were away? ---"
python3 - <<'PY'
import json, io, datetime, sys, os
sys.path.insert(0, '.')
from agentcfg import AGENT_UUID as AGENT
last_in = last_out = None
if os.path.exists('messages.jsonl'):
    for line in io.open('messages.jsonl', encoding='utf-8'):
        line = line.strip()
        if not line: continue
        try: o = json.loads(line)
        except Exception: continue
        env = o.get('envelope') or o.get('params', {}).get('envelope') or {}
        dm = env.get('dataMessage') or {}
        if not (dm.get('message') or dm.get('attachments')): continue
        ts = env.get('timestamp')
        if (env.get('sourceUuid') or env.get('source')) == AGENT: last_out = ts
        else: last_in = ts
now = datetime.datetime.now(datetime.UTC).timestamp() * 1000
def fmt(ts): return datetime.datetime.fromtimestamp(ts / 1000, datetime.UTC).strftime('%m-%d %H:%MZ')
if last_in:
    gap = (now - last_in) / 3_600_000
    print(f"last inbound : {fmt(last_in)}  ({gap:.1f}h ago)")
    if last_out and last_out < last_in:
        print(f"!! LAST WORD WAS THEIRS: someone has been waiting {gap:.1f}h. Say so before anything else.")
    else:
        print("last word was ours: nobody left hanging")
else:
    print("no inbound messages yet")
PY
fi

if [ "$PEEK" = 1 ]; then
  echo; echo "--- new messages since anyone last looked (PEEK: listed only, NOT ingested) ---"
  python3 reports.py ingest --dry-run
else
  echo; echo "--- new messages since anyone last looked ---"
  python3 reports.py ingest
fi
echo; echo "--- untriaged (nobody has read these) ---"
python3 reports.py pending
echo; echo "--- overdue promises ---"
python3 reports.py stale
worker_on() {  # true when config.json worker.level is not off (README: Guardrail levels)
  python3 -I -c '
import json, os, sys
try:
    w = json.load(open(os.path.join(os.environ.get("SIGNAL_AGENT_HOME", os.path.expanduser("~/.signal-agent")), "config.json"))).get("worker")
except (OSError, ValueError, AttributeError):
    w = None
sys.exit(0 if isinstance(w, dict) and w.get("level", "off") not in ("off", None) and w.get("level") in ("local", "pr", "upkeep", "merge", "merge-auto") else 1)' 2>/dev/null
}
if worker_on; then
  echo; echo "--- development tasks finished by the worker, not yet relayed to the owner ---"
  python3 task.py relay
fi
if [ "$PEEK" = 1 ]; then
  echo; echo "=========== PEEK done: nothing was ingested, no rows filed, no files written ==========="
else
  echo; echo "=========== read the above before sending anything ==========="
fi
