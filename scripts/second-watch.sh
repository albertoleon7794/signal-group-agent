#!/bin/bash
# SECOND WATCH: an independent, wake-only watcher. It prints one short line on any new
# message (so the session wakes even if the first watch has lapsed) and, every 60 s,
# checks the configured group for new join requests (read-only; see join-check.py). It also
# prints (only with the worker on) a TASK FINISHED line for each worker task that finishes or is rejected, within a
# minute or so (task.py notify: read-only, each task once per watch), so the outcome is
# relayed without waiting for the 20-minute heartbeat. The same task.py notify raises DISPATCHER DOWN
# when the dispatcher's heartbeat (<data>/status.json) is over 2 minutes old (again every 30 minutes
# while it stays down), and passes on DISPATCHER STARTED / STOPPED (with the stop reason) and the
# supervisor's answers to task.py dispatcher start|restart.
worker_on() {  # true when config.json worker.level is not off (README: Guardrail levels)
  python3 -I -c '
import json, os, sys
try:
    w = json.load(open(os.path.join(os.environ.get("SIGNAL_AGENT_HOME", os.path.expanduser("~/.signal-agent")), "config.json"))).get("worker")
except (OSError, ValueError, AttributeError):
    w = None
sys.exit(0 if isinstance(w, dict) and w.get("level", "off") not in ("off", None) and w.get("level") in ("local", "pr", "upkeep", "merge", "merge-auto") else 1)' 2>/dev/null
}
cd "${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}" || exit 1
tail -n 0 -F messages.jsonl 2>/dev/null | python3 -u -c "
import sys, json
for line in sys.stdin:
    try: o = json.loads(line)
    except Exception: continue
    env = o.get('envelope') or o.get('params', {}).get('envelope') or {}
    dm = env.get('dataMessage') or {}
    if not (dm.get('message') or dm.get('attachments')): continue
    print('SECOND WATCH: new message from', env.get('sourceName'), '- see the first watch / run reports.py pending', flush=True)
" &
if worker_on; then python3 -u task.py notify 2>/dev/null & fi   # only with the worker on
while true; do
  python3 join-check.py
  sleep 60
done
