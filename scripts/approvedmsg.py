"""An approved work order: the agent's direct message to the owner, approved with a 👍.

The agent often DMs the owner a recommendation ending in a concrete work order. A 👍, ✅ or 👌
reaction on that exact message (or a swipe-reply to it saying 👍, yes, go, ok ...) authorises
it, and the worker then takes the agent's message text as its specification:

  task.py submit --approved-msg <ts of the agent's DM> --repo <name>

The text must be exactly what the owner saw, from records the agent cannot alter:

  - the message: <home>/sent.jsonl, the sealed send ledger rpc-proxy.py writes for every
    successful `send` (the home is read-only to the agent; its own outbound.log, in the
    writable data dir, is never consulted). It must be a send to one owner's direct chat, and
    the final version if it was edited;
  - the approval: <home>/messages.jsonl (written only by scope-filter.py), from that owner,
    in the direct chat (no group): either (a) a reaction 👍/✅/👌 on that timestamp whose target
    author is the agent, and still the owner's latest reaction to it (not removed or replaced),
    or (b) a text reply quoting that timestamp (quote.id) and the agent (quote author) whose body
    is a short affirmative (👍 ✅ 👌 yes y go ok approved);
  - when the ledger has no entry (the proxy was down): only (b), with the quoted text Signal
    carries in the owner's reply (from the owner's own device) as the specification. A bare
    reaction is never enough without a ledger entry;
  - the approval is newer than the message, not in the future, within max_age_hours, and not
    used before (the caller's `used` check: the dispatcher's ledger).

Pure functions over the two files, shared by task.py (a pre-check in the agent's sandbox) and
worker/dispatch.py (the check that counts, on the host). No imports from the agent home.
"""
import json, re

APPROVE_EMOJI = {"\U0001F44D", "✅", "\U0001F44C"}      # thumbs up, check mark, OK hand
APPROVE_WORDS = {"yes", "y", "go", "ok", "approved"}
_EMOJI_NOISE = re.compile("[️\U0001F3FB-\U0001F3FF]")   # variation selector, skin tones
FUTURE_SLACK_MS = 300_000
QUOTE_TEXT_MAX = 64_000


class Refused(Exception):
    pass


def bare(s):
    return _EMOJI_NOISE.sub("", s or "").strip()


def affirmative(text):
    """A short affirmative reply body: one approving emoji or word, case-insensitive, trimmed
    (a trailing '.' or '!' is allowed)."""
    if not isinstance(text, str) or len(text) > 40:
        return False
    t = bare(text).lower().rstrip(".!").strip()
    return t in APPROVE_EMOJI or t in APPROVE_WORDS


def _jsonl(path):
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict):
                yield o


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def sent_entries(path):
    """Every well-formed entry in the send ledger."""
    return [e for e in _jsonl(path) if _int(e.get("ts"))]


def _envelopes(path):
    for o in _jsonl(path):
        p = o.get("params")
        env = o.get("envelope") or (p.get("envelope") if isinstance(p, dict) else None)
        if isinstance(env, dict):
            yield env


def _ids(*vals):
    return {str(v).lower() for v in vals if isinstance(v, str) and v}


def sealed_message(ts, entries, owners):
    """(text, owner uuid) of the agent's direct message `ts` from the ledger, or None when the
    ledger has no entry for it. Raises Refused when there is one but it does not qualify."""
    mine = [e for e in entries if e["ts"] == ts]
    if not mine:
        return None
    texts = {e.get("message") for e in mine if isinstance(e.get("message"), str)}
    rcpts = {tuple(sorted(_ids(*(e.get("recipients") or [])))) for e in mine}
    if len(texts) != 1 or len(rcpts) != 1 or any(not isinstance(e.get("message"), str) for e in mine):
        raise Refused(f"the send ledger has conflicting entries for {ts}")
    e = mine[0]
    rcpt = list(rcpts.pop())
    if e.get("group") or e.get("note_to_self") or len(rcpt) != 1 or rcpt[0] not in owners:
        raise Refused(f"message {ts} was not sent to the owner's direct chat")
    text = texts.pop()
    if not text.strip():
        raise Refused(f"message {ts} has no text")
    root = _int(e.get("edit_of")) or ts
    versions = [x["ts"] for x in entries if x["ts"] == root or _int(x.get("edit_of")) == root]
    final = max(versions + [ts])
    if final != ts:
        raise Refused(f"message {ts} was edited afterwards (final version {final}); the approval must be on "
                      "the final version")
    return text, rcpt[0]


def verify(ts, messages, sent, owners, agent_ids, max_age_hours, now_ms, used=lambda _ts: False):
    """Check that the owner approved the agent's direct message `ts`. Returns a dict:
    text (the specification), approval_ts, kind ("reaction" | "reply"), how (the emoji or word),
    owner (uuid), source ("ledger" | "quote"). Raises Refused with the reason otherwise.

    messages, sent: paths of messages.jsonl and the sealed sent.jsonl (both in the agent home).
    owners: lowercase uuids of the owner (admins that are also a "direct" chat).
    agent_ids: the agent's uuid and number."""
    if not _int(ts) or ts <= 0:
        raise Refused("the message timestamp is not a positive integer")
    owners = {o.lower() for o in owners}
    agent = {a.lower() for a in agent_ids if a}
    sealed = sealed_message(ts, sent_entries(sent), owners)
    spec, owner = sealed if sealed else (None, None)

    reactions, replies = [], []
    for env in _envelopes(messages):
        src = str(env.get("sourceUuid") or "").lower()
        if src not in owners or (owner and src != owner):
            continue
        dm = env.get("dataMessage")
        if not isinstance(dm, dict) or dm.get("groupInfo") or dm.get("groupV2") or dm.get("groupId"):
            continue
        at = _int(env.get("timestamp"))
        if not at:
            continue
        r = dm.get("reaction")
        q = dm.get("quote")
        if isinstance(r, dict) and r.get("targetSentTimestamp") == ts:
            reactions.append((at, src, r))
        elif isinstance(q, dict) and q.get("id") == ts and isinstance(dm.get("message"), str):
            replies.append((at, src, dm["message"], q))

    reasons, cands = [], []
    if reactions:
        if spec is None:
            reasons.append(f"a reaction alone is not enough: the send ledger has no entry for {ts} "
                           "(reply to the message with 👍 instead: the quote carries its text)")
        else:
            on_agent = [x for x in reactions
                        if _ids(x[2].get("targetAuthorUuid"), x[2].get("targetAuthor"),
                                x[2].get("targetAuthorNumber")) & agent]
            if not on_agent:
                reasons.append(f"the reactions on {ts} are not on a message the agent sent")
            else:
                at, src, r = max(on_agent, key=lambda x: x[0])     # the owner's reaction now
                emoji = str(r.get("emoji") or "")
                if r.get("isRemove"):
                    reasons.append("the approving reaction was removed")
                elif bare(emoji) not in APPROVE_EMOJI:
                    reasons.append(f"the reaction {emoji!r} is not an approval (👍 ✅ 👌)")
                else:
                    cands.append({"approval_ts": at, "kind": "reaction", "how": emoji, "owner": src,
                                  "text": spec, "source": "ledger"})
    for at, src, body, q in replies:
        if not (_ids(q.get("authorUuid"), q.get("author"), q.get("authorNumber")) & agent):
            reasons.append(f"reply {at} quotes a message that is not the agent's")
            continue
        if not affirmative(body):
            reasons.append(f"reply {at} is not a plain approval (👍 ✅ 👌 yes go ok approved)")
            continue
        qt = q.get("text")
        if spec is not None:
            if isinstance(qt, str) and qt.strip() and qt.strip() != spec.strip():
                reasons.append(f"reply {at} quotes text that differs from the sent message")
                continue
            text, source = spec, "ledger"
        else:
            if not isinstance(qt, str) or not qt.strip() or len(qt) > QUOTE_TEXT_MAX:
                reasons.append(f"reply {at} carries no quoted text, and the send ledger has no entry for {ts}")
                continue
            text, source = qt, "quote"
        cands.append({"approval_ts": at, "kind": "reply", "how": bare(body), "owner": src,
                      "text": text, "source": source})

    ok = []
    for c in cands:
        at = c["approval_ts"]
        if at <= ts:
            reasons.append(f"approval {at} is not newer than the message")
        elif at > now_ms + FUTURE_SLACK_MS:
            reasons.append(f"approval {at} is in the future")
        elif now_ms - at > max_age_hours * 3_600_000:
            reasons.append(f"approval {at} is older than max_age_hours ({max_age_hours:g}h)")
        elif used(at):
            reasons.append(f"approval {at} was already used")
        else:
            ok.append(c)
    if ok:
        return max(ok, key=lambda c: c["approval_ts"])
    if not reactions and not replies:
        where = "" if sealed else " (and the send ledger has no entry for it)"
        raise Refused(f"no approval from the owner in their direct chat for message {ts}{where}")
    raise Refused("; ".join(dict.fromkeys(reasons)) or f"no valid approval for message {ts}")
