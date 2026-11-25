#!/usr/bin/env python3
"""Post into one of the configured groups through the running daemon's JSON-RPC socket.

Goes through the daemon deliberately: a separate `signal-cli send` would be a
second process on the same account store, which risks corrupting it.

Usage:
  send.py "text" [--group NAME]
  send.py "text" --quote-ts <timestamp> --quote-author <uuid> [--quote-message "original"]
  send.py "text" --mention <uuid> --mention-at <start> --mention-len <n>
  send.py "text" --attachment FILE [--attachment FILE2]

A quote makes it a reply to that message. Take --quote-ts and --quote-author from the
envelope of the message you are answering (timestamp, sourceUuid), never from memory:
a wrong author shows the quoted words under someone else's name.

A mention renders as @Name. Put U+FFFC (printf '\\xef\\xbf\\xbc') in the text where the
name goes; --mention-at/--mention-len must point at it (usually 0 and 1).
"""
import argparse, json, os, socket, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guard
from agentcfg import GROUPS, SOCKET

p = argparse.ArgumentParser()
p.add_argument("message")
p.add_argument("--group", choices=sorted(GROUPS), default=sorted(GROUPS)[0])
p.add_argument("--quote-ts", type=int)
p.add_argument("--quote-author")
p.add_argument("--quote-message", default="")
p.add_argument("--mention")
p.add_argument("--mention-at", type=int, default=0)
p.add_argument("--mention-len", type=int, default=0)
p.add_argument("--mention-extra", action="append", default=[], help="additional mention as start:len:uuid (repeatable)")
p.add_argument("--attachment", action="append", default=[], help="file to attach (repeatable); read it before sending")
p.add_argument("--force", action="store_true", help="override soft guardrails (never pause/destination)")
p.add_argument("--reason", default="", help="why the override is justified; recorded in the audit log")
a = p.parse_args()
GROUP = GROUPS[a.group]

ok, problems = guard.check(a.message, GROUP, force=a.force, reason=a.reason)
if not ok:
    print("BLOCKED, not sent:")
    for name, why in problems:
        print(f"  - {name}: {why}")
    sys.exit(2)

params = {"groupId": GROUP, "message": a.message}
if a.quote_ts:
    params["quoteTimestamp"] = a.quote_ts
    if a.quote_author:
        params["quoteAuthor"] = a.quote_author
    if a.quote_message:
        params["quoteMessage"] = a.quote_message
mentions = []
if a.mention:
    mentions.append(f"{a.mention_at}:{a.mention_len}:{a.mention}")
mentions += a.mention_extra
if mentions:
    params["mention"] = mentions
if a.attachment:
    params["attachments"] = a.attachment

req = {"jsonrpc": "2.0", "id": "send-1", "method": "send", "params": params}
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.connect(SOCKET)
s.sendall((json.dumps(req) + "\n").encode())
# The daemon multiplexes inbound messages onto this socket, so the reply to our
# request can arrive after unrelated lines. Keep reading until we see our own id.
buf = b""
s.settimeout(60)
try:
    while True:
        chunk = s.recv(65536)
        if not chunk:
            break
        buf += chunk
        *complete, buf = buf.split(b"\n")
        for raw in complete:
            raw = raw.strip()
            if not raw:
                continue
            try:
                r = json.loads(raw)
            except Exception:
                continue
            if r.get("id") != "send-1":
                continue
            s.close()
            if "error" in r:
                print("ERROR:", json.dumps(r["error"])[:400])
                sys.exit(1)
            print("sent, timestamp", r.get("result", {}).get("timestamp"))
            guard.audit("SENT", GROUP, a.message)
            sys.exit(0)
except socket.timeout:
    pass
s.close()
# Do NOT retry blindly on this: check whether the group received it first.
print("no response matched (message may or may not have been sent)")
sys.exit(1)
