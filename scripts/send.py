#!/usr/bin/env python3
"""Post into one of the configured groups, or a configured direct chat, through the
running daemon's JSON-RPC socket.

Goes through the daemon deliberately: a separate `signal-cli send` would be a
second process on the same account store, which risks corrupting it.

Usage:
  send.py "text" [--group NAME] --quote-ts <ts of the message that @mentioned the agent>
  send.py "text" [--group NAME] --owner-ts <ts of the owner's DM asking for this post>
  send.py "text" [--group NAME] --licence <ts>   # under the owner's standing licence (licence.py)
  send.py "text" [--group NAME] --working-days <ts>   # the owner's working-days licence (licence.py)
  send.py "text" --to NAME                 # a 1:1 chat named in config.json "direct"
  send.py "text" --quote-ts <timestamp> --quote-author <uuid> [--quote-message "original"]
  send.py "text" --mention <uuid> --mention-at <start> --mention-len <n>
  send.py "text" --attachment FILE [--attachment FILE2]

In a group the agent speaks only when spoken to: a group send must quote a message in
that group that @mentions the agent (--quote-ts), sent within mention_reply_hours, or
cite the owner's direct message asking for the post (--owner-ts), or fall under the
owner's standing group-posting licence (--licence <ts>: 7 days, at most 4 posts per
24 hours; each such post first DMs the owner a copy, and is not sent if the copy fails), or fall
under the working-days licence for the owner's own chats (--working-days <ts of his "working days
licence on" DM>: only the chats in config.json "working_days_licence", working days and hours by
the machine's clock, a daily cap counted from the sealed send ledger; off unless configured and
turned on, and ended by "stop" or task.py revoke-licence).
Nothing overrides this, not even --force. Direct sends (--to) need none of them.

A quote makes it a reply to that message. Take --quote-ts and --quote-author from the
envelope of the message you are answering (timestamp, sourceUuid), never from memory:
a wrong author shows the quoted words under someone else's name.

A mention renders as @Name. Put U+FFFC (printf '\\xef\\xbf\\xbc') in the text where the
name goes; --mention-at/--mention-len must point at it (usually 0 and 1).
"""
import argparse, json, os, socket, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import guard, licence as standing, msglookup
from agentcfg import GROUPS, DIRECT, SOCKET, HARDENED

p = argparse.ArgumentParser()
p.add_argument("message")
where = p.add_mutually_exclusive_group()
where.add_argument("--group", choices=sorted(GROUPS), default=sorted(GROUPS)[0])
where.add_argument("--to", choices=sorted(DIRECT), help="send 1:1 to this name from config.json \"direct\"")
p.add_argument("--quote-ts", type=int)
p.add_argument("--quote-author")
p.add_argument("--quote-message", default="")
p.add_argument("--owner-ts", type=int, help="group post the owner asked for: timestamp of their direct message")
p.add_argument("--licence", "--license", dest="licence", type=int,
               help="group post under the owner's standing licence: the ts of his \"group licence on\" DM, or of "
                    "your licence request DM he approved")
p.add_argument("--working-days", "--workdays", dest="workdays", type=int,
               help="group post under the owner's working-days licence: the ts of his \"working days licence "
                    "on\" DM (only his chats listed in config.json working_days_licence, working hours)")
p.add_argument("--mention")
p.add_argument("--mention-at", type=int, default=0)
p.add_argument("--mention-len", type=int, default=0)
p.add_argument("--mention-extra", action="append", default=[], help="additional mention as start:len:uuid (repeatable)")
p.add_argument("--attachment", action="append", default=[], help="file to attach (repeatable); read it before sending")
p.add_argument("--force", action="store_true", help="override soft guardrails (never pause, destination, empty or secret rules)")
p.add_argument("--reason", default="", help="why the override is justified; recorded in the audit log")
a = p.parse_args()
if not HARDENED and (a.to or a.owner_ts or a.licence or a.workdays):
    p.error("--to, --owner-ts, --licence and --working-days need the session hardening "
            "(config.json \"session_hardening\": true, or a worker level above off); the simple agent posts to its groups")
if a.to and (a.licence or a.workdays):
    p.error("--licence and --working-days are for group posts; a direct message needs no licence")
DEST = DIRECT[a.to] if a.to else GROUPS[a.group]


def blocked(problems):
    print("BLOCKED, not sent:")
    for name, why in problems:
        print(f"  - {name}: {why}" + (" (cannot be forced)" if HARDENED and name in guard.HARD else ""))
    sys.exit(2)


def rpc(params, rid):
    """One JSON-RPC send through the socket: ("ok", timestamp), ("error", text) or ("unknown", None)."""
    req = {"jsonrpc": "2.0", "id": rid, "method": "send", "params": params}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(SOCKET)
        s.sendall((json.dumps(req) + "\n").encode())
        # The daemon multiplexes inbound messages onto this socket, so the reply to our
        # request can arrive after unrelated lines. Keep reading until we see our own id.
        buf = b""
        s.settimeout(60)
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return "unknown", None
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
                if r.get("id") != rid:
                    continue
                if "error" in r:
                    return "error", json.dumps(r["error"])[:400]
                return "ok", (r.get("result") or {}).get("timestamp")
    except (OSError, socket.timeout):
        return "unknown", None
    finally:
        s.close()


ok, problems = guard.check(a.message, DEST, force=a.force, reason=a.reason, quote_ts=a.quote_ts,
                           quote_author=a.quote_author, owner_ts=a.owner_ts, licence_ts=a.licence,
                           workdays_ts=a.workdays)
if not ok:
    blocked(problems)

if a.licence and not a.to:
    # A licensed post first goes to the owner as a DM copy; the post is refused if that fails.
    owner = standing.owner_uuid()
    copy = standing.COPY_PREFIX + a.message + (f" (with {len(a.attachment)} attachment(s))" if a.attachment else "")
    ok, problems = guard.check(copy, owner)
    if not ok:
        guard.audit("REFUSED", DEST, a.message, "licence copy to the owner blocked: "
                    + "; ".join(f"{n}: {w}" for n, w in problems))
        blocked([("licence copy", "the DM copy to the owner was blocked: "
                  + "; ".join(f"{n}: {w}" for n, w in problems))])
    status, got = rpc({"recipient": [owner], "message": copy}, "send-copy")
    if status != "ok" or not isinstance(got, int):
        guard.audit("REFUSED", DEST, a.message, f"licence copy to the owner failed: {status} {got or ''}".strip())
        blocked([("licence copy", f"the DM copy to the owner did not go through ({status}"
                  + (f": {got}" if got else "") + "); the group post needs it first. If it said unknown, check "
                  "whether the owner got it before trying again")])
    guard.audit("SENT", owner, copy, f"licence copy for a group post under standing:{a.licence}", ts=got)

params = {"recipient": [DEST]} if a.to else {"groupId": DEST}
params["message"] = a.message
if HARDENED and a.quote_ts and not a.quote_author:
    # Fill the author from the quoted message on disk rather than leave it unset.
    found = msglookup.find(a.quote_ts)
    a.quote_author = msglookup.sender(found[0][0]) if found else None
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

status, got = rpc(params, "send-1")
if status == "error":
    print("ERROR:", got)
    sys.exit(1)
if status == "ok":
    print("sent, timestamp", got)
    licence = "" if a.to or not HARDENED else "licence=" + guard.licence_name(a.quote_ts, a.owner_ts, a.licence, a.workdays)
    guard.audit("SENT", DEST, a.message, licence, ts=got)
    sys.exit(0)
# Do NOT retry blindly on this: check whether the chat received it first.
print("no response matched (message may or may not have been sent)")
sys.exit(1)
