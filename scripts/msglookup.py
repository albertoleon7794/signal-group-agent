"""Find the inbound message a decision or a group post rests on, in messages.jsonl.

Shared by guard.py (the licence for a group post) and reports.py (the owner's
approve/decline). Every check reads the message from disk, so a session's word that
"they mentioned me" or "the owner said yes" is never enough on its own.

Each lookup raises Refused(reason) when the message does not qualify.
"""
import json, os, re, time

from agentcfg import AUDIT, MESSAGES, ADMINS, AGENT_UUID, MENTION_REPLY_HOURS
ADMINS_LC = {u.lower() for u in ADMINS}
AGENT_LC = AGENT_UUID.lower()

# The only reactions that count as an answer. Anything else is ambiguous.
APPROVE = {"\U0001F44D", "✅", "\U0001F44C"}     # thumbs up, check mark, OK hand
DECLINE = {"\U0001F44E", "❌"}                   # thumbs down, cross mark
_EMOJI_NOISE = re.compile("[️\U0001F3FB-\U0001F3FF]")   # variation selector, skin tones


class Refused(Exception):
    pass


def envelopes():
    if not os.path.exists(MESSAGES):
        return
    with open(MESSAGES, encoding="utf-8") as fh:
        for line in fh:
            try:
                o = json.loads(line)
                env = o.get("envelope") or (o.get("params") or {}).get("envelope")
            except Exception:
                continue
            if isinstance(env, dict):
                yield env


def parts(env):
    """(dataMessage, timestamps it answers to): the message itself, and an edit's new text."""
    dm = env.get("dataMessage")
    if isinstance(dm, dict) and dm:
        yield dm, {env.get("timestamp"), dm.get("timestamp")}
    em = env.get("editMessage") or {}
    edm = em.get("dataMessage")
    if isinstance(edm, dict) and edm:
        yield edm, {env.get("timestamp"), edm.get("timestamp"), em.get("targetSentTimestamp")}


def find(ts):
    return [(env, dm) for env in envelopes() for dm, tss in parts(env) if ts in tss]


def sender(env):
    return str(env.get("sourceUuid") or env.get("source") or "")


def group_id(dm):
    return (dm.get("groupInfo") or {}).get("groupId")


def mentions_agent(dm):
    return any(isinstance(m, dict) and str(m.get("uuid") or "").lower() == AGENT_LC
               for m in dm.get("mentions") or [])


def check_age(ts, what):
    now_ms = time.time() * 1000
    if ts > now_ms + 300_000:
        raise Refused(f"{what} {ts} is in the future")
    if now_ms - ts > MENTION_REPLY_HOURS * 3_600_000:
        raise Refused(f"{what} {ts} is older than mention_reply_hours ({MENTION_REPLY_HOURS:g}h)")


def mention(ts, gid):
    """The licence for a group reply: message `ts` in group `gid` @mentions the agent.
    Returns the mentioning sender's uuid."""
    seen = find(ts)
    if not seen:
        raise Refused(f"no message with timestamp {ts} in messages.jsonl")
    why = ""
    for env, dm in seen:
        if sender(env).lower() == AGENT_LC:
            why = f"message {ts} is the agent's own"
        elif group_id(dm) != gid:
            why = f"message {ts} was not sent in this group"
        elif not mentions_agent(dm):
            why = f"message {ts} does not @mention the agent (only a direct @mention licenses a group reply)"
        else:
            check_age(ts, "mention")
            return sender(env)
    raise Refused(why)


def owner_dm(ts):
    """The owner's message `ts` in their direct chat: (envelope, dataMessage, sender)."""
    seen = find(ts)
    if not seen:
        raise Refused(f"no message with timestamp {ts} in messages.jsonl")
    why = ""
    for env, dm in seen:
        src = sender(env)
        if src.lower() not in ADMINS_LC or src.lower() == AGENT_LC:
            why = f"message {ts} is not from an admin (only the owner can approve)"
        elif dm.get("groupInfo"):
            why = f"message {ts} was sent in a group; approval must come in the owner's direct chat"
        elif not (dm.get("message") or dm.get("reaction")):
            why = f"message {ts} has no text"
        else:
            return env, dm, src
    raise Refused(why)


def agent_sent_to(target_ts, recipient):
    """True if outbound.log records the agent's SENT message `target_ts` to `recipient`."""
    if not os.path.exists(AUDIT):
        return False
    with open(AUDIT, encoding="utf-8") as fh:
        for line in fh:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if (e.get("status") == "SENT" and e.get("ts") == target_ts
                    and str(e.get("recipient") or "").lower() == recipient.lower()):
                return True
    return False


def reaction_verdict(dm, src):
    """An owner's reaction in their direct chat -> ("approve"|"decline", target ts, emoji).
    It must react to a message the agent sent the owner, and be one of the fixed emoji."""
    r = dm.get("reaction") or {}
    emoji = str(r.get("emoji") or "")
    if r.get("isRemove"):
        raise Refused("the reaction was removed")
    target_author = str(r.get("targetAuthorUuid") or r.get("targetAuthor") or "").lower()
    target = r.get("targetSentTimestamp")
    if target_author != AGENT_LC:
        raise Refused("the reaction is not on a message the agent sent")
    if not agent_sent_to(target, src):
        raise Refused(f"the reaction targets {target}, which outbound.log does not show the agent sending to the owner")
    bare = _EMOJI_NOISE.sub("", emoji)
    if bare in APPROVE:
        return "approve", target, emoji
    if bare in DECLINE:
        return "decline", target, emoji
    raise Refused(f"ambiguous reaction {emoji!r}, ask in words")


def owner_request(ts):
    """The licence for a group post the owner asked for: a direct message from an admin
    within mention_reply_hours, in words or as an approving reaction to the agent's DM."""
    env, dm, src = owner_dm(ts)
    if not dm.get("message"):
        verdict, _, emoji = reaction_verdict(dm, src)
        if verdict != "approve":
            raise Refused(f"reaction {emoji} is a no, not a request to post")
    check_age(ts, "owner message")
    return src
