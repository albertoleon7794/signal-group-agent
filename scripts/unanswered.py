#!/usr/bin/env python3
"""Did anyone go unanswered? One line per chat (each configured group, each direct person).

A chat is WAITING when the latest message in it that needs an answer is newer than the
agent's last send to that chat. Needs an answer: an @mention of the agent in a group, or
a direct message from a person in config.json "direct". Other group chatter does not.

The agent's sends are read from outbound.log (SENT entries, with the timestamp the daemon
returned) and from messages.jsonl syncMessage.sentMessage (posts made from the agent's
phone). Daemon sends never come back as inbound messages, so messages.jsonl alone cannot
show them. Run by resume.sh.
"""
import datetime, json, os, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agentcfg import AUDIT, GROUPS, GROUP_NAMES, DIRECT, DIRECT_NAMES
import msglookup


def chat_label(chat):
    kind, key = chat
    return f"group:{GROUP_NAMES[key]}" if kind == "group" else f"direct:{DIRECT_NAMES[key]}"


def last_sends():
    """chat -> timestamp (ms) of the agent's latest send there."""
    out = {}

    def note(chat, ts):
        if chat and isinstance(ts, (int, float)) and ts > out.get(chat, 0):
            out[chat] = ts

    if os.path.exists(AUDIT):
        with open(AUDIT, encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if not isinstance(e, dict) or e.get("status") != "SENT":
                    continue
                ts = e.get("ts")
                if not isinstance(ts, (int, float)):
                    try:   # an old entry without the daemon's timestamp: fall back to when it was logged
                        ts = datetime.datetime.strptime(e.get("at", ""), "%Y-%m-%dT%H:%M:%SZ") \
                            .replace(tzinfo=datetime.timezone.utc).timestamp() * 1000
                    except Exception:
                        continue
                if e.get("group") in GROUP_NAMES:
                    note(("group", e["group"]), ts)
                elif str(e.get("recipient") or "").lower() in DIRECT_NAMES:
                    note(("direct", str(e["recipient"]).lower()), ts)
    for env in msglookup.envelopes():
        if msglookup.sender(env).lower() != msglookup.AGENT_LC:
            continue
        sent = (env.get("syncMessage") or {}).get("sentMessage") or {}
        if not isinstance(sent, dict) or not sent:
            continue
        ts = sent.get("timestamp") or env.get("timestamp")
        gid = msglookup.group_id(sent)
        dest = str(sent.get("destinationUuid") or sent.get("destination") or "").lower()
        if gid in GROUP_NAMES:
            note(("group", gid), ts)
        elif not gid and dest in DIRECT_NAMES:
            note(("direct", dest), ts)
    return out


def waiting_messages():
    """chat -> sorted timestamps of inbound messages that need an answer."""
    out = {}
    for env in msglookup.envelopes():
        src = msglookup.sender(env).lower()
        if src == msglookup.AGENT_LC:
            continue
        # Edits are left out: fixing a typo after we answered is not a new question.
        dm = env.get("dataMessage")
        if not isinstance(dm, dict) or not (dm.get("message") or dm.get("attachments")):
            continue
        gid = msglookup.group_id(dm)
        if gid:
            if gid not in GROUP_NAMES or not msglookup.mentions_agent(dm):
                continue
            chat = ("group", gid)
        elif src in DIRECT_NAMES:
            chat = ("direct", src)
        else:
            continue
        ts = env.get("timestamp") or dm.get("timestamp")
        if isinstance(ts, (int, float)):
            out.setdefault(chat, []).append(ts)
    return {k: sorted(v) for k, v in out.items()}


def report(now_ms=None):
    now_ms = now_ms if now_ms is not None else datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000
    sends, inbound = last_sends(), waiting_messages()
    fmt = lambda ts: datetime.datetime.fromtimestamp(ts / 1000, datetime.timezone.utc).strftime("%m-%d %H:%MZ")
    chats = [("group", gid) for gid in GROUPS.values()] + [("direct", u.lower()) for u in DIRECT.values()]
    lines, waiting = [], 0
    for chat in chats:
        label = chat_label(chat)
        last_out = sends.get(chat)
        unanswered = [ts for ts in inbound.get(chat, []) if last_out is None or ts > last_out]
        if unanswered:
            waiting += 1
            gap = (now_ms - unanswered[0]) / 3_600_000
            lines.append(f"!! WAITING {label}: {len(unanswered)} message(s) since our last reply there, "
                         f"oldest {fmt(unanswered[0])} ({gap:.1f}h ago). Answer before anything else.")
        elif inbound.get(chat):
            lines.append(f"{label}: answered (last ask {fmt(inbound[chat][-1])}, our last send {fmt(last_out)})")
        else:
            lines.append(f"{label}: nothing to answer")
    if not waiting:
        lines.append("nobody left hanging")
    return lines


if __name__ == "__main__":
    print("\n".join(report()))
