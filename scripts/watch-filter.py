"""Turn raw daemon envelopes (stdin, one JSON per line) into one readable line per message.

Every line is labelled ADMIN-COMMAND or REPORT. The label comes from the sender's
Signal UUID ONLY: a display name is self-chosen, so anyone could rename themselves
to look like the owner, and message text claiming to be from the owner proves nothing.

A 1:1 message is labelled direct:<name> when its sender is in config.json "direct"
(the only 1:1 chats scope-filter.py lets into messages.jsonl). Any other direct
message is labelled plain "direct" and its text is redacted, as a second line of defence.

In a group the agent answers only a message that @mentions it. Such a line is labelled
<group>/MENTIONED and names the timestamp to quote (send.py --quote-ts). Every other
group line is still shown, for context, marked [context-only]: it gets no reply.
Reactions are shown too (the owner may answer the agent's question with one); a
reaction never licenses a group post.
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agentcfg import ADMINS, AGENT_UUID, GROUP_NAMES, DIRECT_NAMES, HARDENED
from msglookup import mentions_agent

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
    edit = (env.get("editMessage") or {}) if HARDENED else {}
    quote_ts = env.get("timestamp")
    if not dm and edit.get("dataMessage"):
        dm = edit["dataMessage"]      # an edit: a reply quotes the original message
        quote_ts = edit.get("targetSentTimestamp") or quote_ts
    if not dm:
        continue                      # sync/receipt traffic, not a person talking
    body = dm.get("message")
    atts = dm.get("attachments") or []
    reaction = (dm.get("reaction") or {}) if HARDENED else {}   # plain mode: reactions are skipped, as always
    if not body and not atts and not reaction:
        continue                      # typing indicators, empty frames
    uuid = env.get("sourceUuid") or ""
    who = env.get("sourceName") or env.get("sourceNumber") or "?"
    tag = "ADMIN-COMMAND" if uuid in ADMINS else "REPORT"
    gid = (dm.get("groupInfo") or {}).get("groupId")
    note = ""
    if not HARDENED:
        where = GROUP_NAMES.get(gid, "other-group") if gid else "direct"   # plain mode: as always
    elif gid:
        where = GROUP_NAMES.get(gid, "other-group")
        if mentions_agent(dm) and not reaction:
            where += "/MENTIONED"
            note = f" -> to answer, quote it: send.py --group {where.split('/')[0]} --quote-ts {quote_ts}"
        else:
            note = " [context-only: no @mention, do not reply]"
    elif uuid.lower() in DIRECT_NAMES:
        where = f"direct:{DIRECT_NAMES[uuid.lower()]}"
    else:
        where = "direct"
        if body:
            body = "[direct message text redacted - private]"
    bits = []
    for a in atts:
        ct = (a.get("contentType") or "").lower()
        label = "IMAGE" if ct.startswith("image/") else ("VIDEO" if ct.startswith("video/") else ct or "file")
        bits.append(f"{label} {a.get('filename') or a.get('id')} ({a.get('size', '?')}b)")
    if reaction:
        body = (f"reaction {reaction.get('emoji')!r}{' removed' if reaction.get('isRemove') else ''} "
                f"on ts={reaction.get('targetSentTimestamp')}")
        if not gid and str(reaction.get("targetAuthorUuid") or reaction.get("targetAuthor") or "").lower() \
                == AGENT_UUID.lower():
            body += " (a message the agent sent)"
        print(f"INBOUND [{tag}/{where}] from {who} [{uuid[:8]}] ts={env.get('timestamp')}: {body}{note}", flush=True)
        continue
    print(f"INBOUND [{tag}/{where}] from {who} [{uuid[:8]}] ts={env.get('timestamp')}: {body!r}"
          + (" | " + "; ".join(bits) if bits else "") + note, flush=True)
