#!/bin/bash
# FIRST WATCH: the agent session runs this under Claude Code's Monitor tool (30-minute
# maximum, re-armed on every expiry). It prints one line per person-written message and
# then ingests it into the tracker, printing the new row's full text.
#
# Direct (1:1) messages to the agent number have their TEXT redacted here: the session
# transcript is not the place for private messages. Read them on purpose, not by accident.
cd "${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}" || exit 1
tail -n 0 -F messages.jsonl 2>/dev/null | python3 -u -c "
import sys, json
for line in sys.stdin:
    try: o = json.loads(line)
    except Exception: continue
    env = o.get('envelope') or o.get('params', {}).get('envelope') or {}
    dm = env.get('dataMessage') or {}
    if not (dm.get('message') or dm.get('attachments')): continue
    if not (dm.get('groupInfo') or {}).get('groupId') and dm.get('message'):
        dm['message'] = '[direct message text redacted - private]'
    print(json.dumps({'envelope': env}), flush=True)
" | python3 -u watch-filter.py | while IFS= read -r l; do
  echo "$l"
  python3 reports.py ingest 2>&1 | head -20 | sed -E 's/^(  IN-[0-9]+  \[direct\] [^:]*:).*/\1 [redacted]/'
done
