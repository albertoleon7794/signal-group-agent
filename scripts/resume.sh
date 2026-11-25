#!/bin/bash
# The one command a session runs on waking, on every heartbeat, and after any restart.
# Recovery should never depend on remembering a prose instruction; this is one screen
# with nothing to forget. Works on macOS (launchd) and Linux (systemd --user).
DIR="${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}"
cd "$DIR" || exit 1
SERVICE=$(python3 -c "import json;print(json.load(open('config.json')).get('service_name') or 'signal-agent')")
echo "=========== SIGNAL AGENT: RESUME CHECK  $(date -u +%Y-%m-%dT%H:%M:%SZ) ==========="

[ -e PAUSED ] && echo "!! AGENT MUTED: $DIR/PAUSED exists; it will not send" || echo "agent: not muted"

echo; echo "--- daemon ---"
PID=$(pgrep -f "signal-cli -a .* daemon" | head -1)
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
python3 - <<'PY' 2>/dev/null || echo "!! socket did not answer: daemon may be wedged"
import json, socket, os
s=socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(8)
s.connect(os.path.join(os.environ.get('SIGNAL_AGENT_HOME', os.path.expanduser('~/.signal-agent')), 'socket'))
s.sendall((json.dumps({"jsonrpc":"2.0","id":"p","method":"version"})+"\n").encode())
print("socket:", json.loads(s.recv(8192).decode())['result']['version'], "- serving")
PY
# A daemon that keeps dying is invisible without this: the service manager silently respawns it.
R=$(grep -c "Starting daemon\|InitialisationException\|Exception in thread" daemon.log 2>/dev/null || echo 0)
echo "daemon.log incident lines: $R  (a rising count means it is restarting)"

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

echo; echo "--- new messages since anyone last looked ---"
python3 reports.py ingest
echo; echo "--- untriaged (nobody has read these) ---"
python3 reports.py pending
echo; echo "--- overdue promises ---"
python3 reports.py stale
echo; echo "=========== read the above before sending anything ==========="
