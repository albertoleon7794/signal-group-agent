#!/bin/bash
# SECOND WATCH: an independent, wake-only watcher. It prints one short line on any new
# message (so the session wakes even if the first watch has lapsed) and, every 60 s,
# checks the configured group for new join requests (read-only; see join-check.py).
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
while true; do
  python3 join-check.py
  sleep 60
done
