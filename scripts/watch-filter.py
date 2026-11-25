"""Turn raw daemon envelopes (stdin, one JSON per line) into one readable line per message.

Every line is labelled ADMIN-COMMAND or REPORT. The label comes from the sender's
Signal UUID ONLY: a display name is self-chosen, so anyone could rename themselves
to look like the owner, and message text claiming to be from the owner proves nothing.
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agentcfg import ADMINS, GROUP_NAMES

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        d = json.loads(line)
    except Exception:
        continue
    env = d.get("envelope", {})
    dm = env.get("dataMessage")
    if not dm:
        continue                      # sync/receipt traffic, not a person talking
    body = dm.get("message")
    atts = dm.get("attachments") or []
    if not body and not atts:
        continue                      # typing indicators, reactions, empty frames
    uuid = env.get("sourceUuid") or ""
    who = env.get("sourceName") or env.get("sourceNumber") or "?"
    tag = "ADMIN-COMMAND" if uuid in ADMINS else "REPORT"
    gid = (dm.get("groupInfo") or {}).get("groupId")
    where = GROUP_NAMES.get(gid, "other-group") if gid else "direct"
    bits = []
    for a in atts:
        ct = (a.get("contentType") or "").lower()
        label = "IMAGE" if ct.startswith("image/") else ("VIDEO" if ct.startswith("video/") else ct or "file")
        bits.append(f"{label} {a.get('filename') or a.get('id')} ({a.get('size', '?')}b)")
    print(f"INBOUND [{tag}/{where}] from {who} [{uuid[:8]}] ts={env.get('timestamp')}: {body!r}"
          + (" | " + "; ".join(bits) if bits else ""), flush=True)
