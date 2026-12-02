#!/bin/bash
# FIRST WATCH: the agent session runs this under Claude Code's Monitor tool (30-minute
# maximum, re-armed on every expiry). It prints one line per person-written message and
# then ingests it into the tracker, printing the new row's full text. Group lines that do
# not @mention the agent are shown as [context-only] and get no row (see watch-filter.py).
#
# Only the chats allowed in config.json reach messages.jsonl (see scope-filter.py), so a
# direct (1:1) message here is from someone in "direct" and is shown in full. Any other
# direct message (there should be none) still has its TEXT redacted: the session
# transcript is not the place for private messages.
cd "${SIGNAL_AGENT_HOME:-$HOME/.signal-agent}" || exit 1
tail -n 0 -F messages.jsonl 2>/dev/null | python3 -u -c "
import sys, json
sys.path.insert(0, '.')
from agentcfg import DIRECT_NAMES, HARDENED
for line in sys.stdin:
    try: o = json.loads(line)
    except Exception: continue
    env = o.get('envelope') or o.get('params', {}).get('envelope') or {}
    dm = env.get('dataMessage') or (HARDENED and (env.get('editMessage') or {}).get('dataMessage')) or {}
    if not (dm.get('message') or dm.get('attachments') or (HARDENED and dm.get('reaction'))): continue
    direct = not (dm.get('groupInfo') or {}).get('groupId')
    if direct and dm.get('message') and (env.get('sourceUuid') or '').lower() not in DIRECT_NAMES:
        dm['message'] = '[direct message text redacted - private]'
    print(json.dumps({'envelope': env}), flush=True)
" | python3 -u watch-filter.py | while IFS= read -r l; do
  echo "$l"
  python3 reports.py ingest 2>&1 | head -20 | sed -E 's/^(  IN-[0-9]+  \[direct\] [^:]*:).*/\1 [redacted]/'
done
