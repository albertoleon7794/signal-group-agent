"""The standing group-posting licence: while the owner is away, the agent may post in the group
without a quoted @mention or an --owner-ts, for coordination only (asking for work, nudging
reviews, PR status). guard.py checks it; send.py --licence <ts> uses it.

Only the owner turns it on, in one of two ways, both read from files the agent cannot write
(<home>/messages.jsonl, written by scope-filter.py, and <home>/sent.jsonl, the sealed send ledger
written by rpc-proxy.py; the home is read-only to the agent):

  - the owner's own direct message saying "group licence on" (or "license"); <ts> is its timestamp;
  - The agent's direct message to the owner with a line "Group licence request:", approved by the
    owner with a 👍/✅/👌 or a swipe-reply yes (the same check as a work order, approvedmsg.verify);
    <ts> is the agent's message.

It lasts DAYS days from the owner's message or approval, and ends earlier when:
  - the owner says "stop" (or "licence off", "revoke licence") in his direct chat afterwards;
  - `task.py revoke-licence` was run afterwards (anyone may: it only narrows). It DMs the owner
    "[group licence revoked] ...", and that DM in the sealed send ledger ends the licence for good.
    It also writes <data>/licence-revoked.jsonl, which counts while it exists (the agent can
    write its data dir, so only the ledger DM and the owner's "stop" are beyond its reach).

At most CAP licensed posts per rolling 24 hours. Each licensed post first DMs the owner a copy
("[posted to group under licence] <text>"); the count is those copies in the sealed send ledger,
so the agent cannot reset it, and a copy that failed never counts. A post whose copy fails is
not sent. Every scan and HARD rule still applies to the post. What the post may say (coordination
only) is a prompt rule, not checked here.

The working-days licence (send.py --working-days <ts>) is a second, separate licence for the
owner's own chats: on working days, in daytime hours, the agent may post there without an @mention.
It exists only when config.json has a "working_days_licence" block (chats: group names; days;
hours "HH:MM-HH:MM"; daily_cap; optional timezone), and is off until the owner's own direct
message "working days licence on" (<ts> is that message). It has no expiry and no DM copy (the
owner is in those chats), and ends the same way as the standing licence: "stop", "licence off",
"working days licence off", task.py revoke-licence. The clock is the machine's (the zone in
/etc/localtime, or the config's "timezone"; never the TZ variable, which the agent controls). The
daily cap counts every group post to those chats in the sealed send ledger since local midnight,
whatever licensed it, so the agent cannot reset it."""
import json, os, re, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import approvedmsg, msglookup
from agentcfg import ACCOUNT, ADMINS, AGENT_UUID, CFG, DATA, DIRECT, GROUPS, MESSAGES, SENT

DAYS = 7
CAP = 4                                   # licensed posts per rolling 24 hours
COPY_PREFIX = "[posted to group under licence] "
REVOKE_PREFIX = "[group licence revoked] "
REVOKED = os.path.join(DATA, "licence-revoked.jsonl")
REQUEST = re.compile(r"^\s*group licen[cs]e request\s*:", re.I | re.M)
ON = {"group licence on", "group license on", "licence on", "license on"}
OFF = {"stop", "licence off", "license off", "group licence off", "group license off", "revoke licence",
       "revoke license", "revoke the licence", "revoke the license", "working days licence off",
       "working days license off", "working-days licence off", "working-days license off"}
WD_ON = {"working days licence on", "working days license on", "working-days licence on",
         "working-days license on"}
WD_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WD_DEFAULTS = {"days": WD_DAYS[:5], "hours": "08:00-18:00", "daily_cap": 12}
WD_MAX_CAP = 50
LOCALTIME = "/etc/localtime"


class Refused(Exception):
    pass


def _norm(text):
    return " ".join(str(text or "").lower().split()).rstrip(".!")


def owners():
    """Lowercase uuids of the owner: an admin that is also a configured direct chat."""
    admins = {u.lower() for u in ADMINS}
    return {u.lower() for u in DIRECT.values()} & admins - {AGENT_UUID.lower()}


def owner_uuid():
    o = sorted(owners())
    if not o:
        raise Refused("config.json names no owner (an admins UUID that is also a direct chat)")
    return [u for u in DIRECT.values() if u.lower() == o[0]][0]


def granted(ts, now_ms):
    """(start ms, how) of the licence named by `ts`. Raises Refused."""
    own = owners()
    if not own:
        raise Refused("config.json names no owner (an admins UUID that is also a direct chat)")
    try:
        env, dm, src = msglookup.owner_dm(ts)
    except msglookup.Refused:
        env = None
    if env is not None and src.lower() in own and not (dm.get("groupV2") or dm.get("groupId")):
        if _norm(dm.get("message")) not in ON:
            raise Refused(f"the owner's message {ts} does not turn the licence on (he says \"group licence on\")")
        return ts, f"the owner's message {ts}"
    try:
        a = approvedmsg.verify(ts, MESSAGES, SENT, own, [AGENT_UUID, ACCOUNT], DAYS * 24, now_ms)
    except approvedmsg.Refused as e:
        raise Refused(f"no licence from the owner for {ts}: {e}")
    if a["source"] != "ledger":
        raise Refused(f"message {ts} is not in the sealed send ledger: a licence needs the recorded text")
    if not REQUEST.search(a["text"]):
        raise Refused(f"message {ts} is not a licence request (a line \"Group licence request:\")")
    return a["approval_ts"], f"the owner's {a['kind']} {a['how']} on message {ts}"


def revoked_after(start_ms):
    """Why the licence that started at `start_ms` was revoked, or None."""
    own = owners()
    for env in msglookup.envelopes():
        dm = env.get("dataMessage") if isinstance(env.get("dataMessage"), dict) else {}
        at = env.get("timestamp")
        if (isinstance(at, int) and at > start_ms and str(env.get("sourceUuid") or "").lower() in own
                and not (dm.get("groupInfo") or dm.get("groupV2") or dm.get("groupId"))
                and _norm(dm.get("message")) in OFF):
            return f"the owner said {dm.get('message')!r} at {at}"
    for e in owner_dms(start_ms + 1):
        if e["message"].startswith(REVOKE_PREFIX):
            return f"task.py revoke-licence (DM to the owner at {e['ts']})"
    try:
        with open(REVOKED, encoding="utf-8") as fh:
            for line in fh:
                try:
                    at = json.loads(line).get("at_ms")
                except (ValueError, AttributeError):
                    continue
                if isinstance(at, int) and at > start_ms:
                    return f"task.py revoke-licence at {at}"
    except OSError:
        pass
    return None


def owner_dms(since_ms):
    """The agent's direct messages to the owner in the sealed ledger since `since_ms`."""
    own = owners()
    out = []
    for e in approvedmsg.sent_entries(SENT):
        rc = {str(r).lower() for r in (e.get("recipients") or [])}
        if e["ts"] >= since_ms and not e.get("group") and rc and rc <= own and isinstance(e.get("message"), str):
            out.append(e)
    return out


def copies_since(since_ms):
    """Licence copies to the owner in the sealed ledger since `since_ms`."""
    return sum(1 for e in owner_dms(since_ms) if e["message"].startswith(COPY_PREFIX))


def check(ts, now_ms=None):
    """A live licence for one more post, or Refused. Returns a short description."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if isinstance(ts, bool) or not isinstance(ts, int) or ts <= 0:
        raise Refused("--licence needs a message timestamp")
    start, how = granted(ts, now_ms)
    if start > now_ms + approvedmsg.FUTURE_SLACK_MS:
        raise Refused(f"licence {ts} starts in the future")
    if now_ms - start > DAYS * 86_400_000:
        raise Refused(f"licence {ts} expired ({DAYS} days after {start}); ask the owner for a new one")
    why = revoked_after(start)
    if why:
        raise Refused(f"licence {ts} was revoked: {why}")
    used = copies_since(now_ms - 86_400_000)
    if used >= CAP:
        raise Refused(f"already {used} licensed posts in the last 24 hours (at most {CAP})")
    return f"{how}; {used + 1} of {CAP} in 24h"


def working_days_config(cfg=None):
    """The validated "working_days_licence" block: {chats, days, start, end (minutes), daily_cap,
    timezone}. Raises Refused when it is missing or wrong (then the licence is off)."""
    raw = (CFG if cfg is None else cfg).get("working_days_licence")
    if not raw:
        raise Refused("config.json has no working_days_licence block: the working-days licence is off")
    if not isinstance(raw, dict):
        raise Refused("working_days_licence must be an object")
    chats = raw.get("chats")
    if not isinstance(chats, list) or not chats or not all(isinstance(c, str) for c in chats):
        raise Refused("working_days_licence.chats must list group names from config.json \"groups\"")
    unknown = [c for c in chats if c not in GROUPS]
    if unknown:
        raise Refused(f"working_days_licence.chats names unknown groups: {', '.join(unknown)}")
    days = raw.get("days", WD_DEFAULTS["days"])
    if (not isinstance(days, list) or not days
            or not all(isinstance(d, str) and d.lower()[:3] in WD_DAYS for d in days)):
        raise Refused("working_days_licence.days must list days (mon..sun)")
    hours = raw.get("hours", WD_DEFAULTS["hours"])
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", hours) if isinstance(hours, str) else None
    start = end = None
    if m:
        h1, m1, h2, m2 = map(int, m.groups())
        if h1 < 24 and m1 < 60 and (h2 < 24 and m2 < 60 or (h2, m2) == (24, 0)):
            start, end = h1 * 60 + m1, h2 * 60 + m2
    if start is None or start >= end:
        raise Refused("working_days_licence.hours must be \"HH:MM-HH:MM\", start before end, on one day")
    cap = raw.get("daily_cap", WD_DEFAULTS["daily_cap"])
    if isinstance(cap, bool) or not isinstance(cap, int) or not 1 <= cap <= WD_MAX_CAP:
        raise Refused(f"working_days_licence.daily_cap must be a whole number from 1 to {WD_MAX_CAP}")
    tz = raw.get("timezone")
    if tz is not None and not isinstance(tz, str):
        raise Refused("working_days_licence.timezone must be a zone name such as \"America/Los_Angeles\"")
    return {"chats": list(chats), "days": {d.lower()[:3] for d in days}, "start": start, "end": end,
            "hours": hours.strip(), "daily_cap": cap, "timezone": tz}


def machine_zone(name=None):
    """The machine's time zone: the config's name, else /etc/localtime. Never $TZ."""
    import zoneinfo
    try:
        if name:
            return zoneinfo.ZoneInfo(name)
        with open(LOCALTIME, "rb") as fh:
            return zoneinfo.ZoneInfo.from_file(fh, key="localtime")
    except (OSError, ValueError, zoneinfo.ZoneInfoNotFoundError) as e:
        raise Refused(f"cannot tell the machine's local time ({e}); set working_days_licence.timezone")


def local_time(now_ms, zone):
    import datetime
    return datetime.datetime.fromtimestamp(now_ms / 1000, zone)


def in_working_hours(wd, now_ms, zone):
    """None when `now_ms` is a working day in working hours, else why not."""
    t = local_time(now_ms, zone)
    day = WD_DAYS[t.weekday()]
    if day not in wd["days"]:
        return f"today ({day}) is not a working day ({', '.join(d for d in WD_DAYS if d in wd['days'])})"
    minute = t.hour * 60 + t.minute
    if not wd["start"] <= minute < wd["end"]:
        return f"{t:%H:%M} is outside working hours ({wd['hours']}, machine time)"
    return None


def local_midnight_ms(now_ms, zone):
    t = local_time(now_ms, zone).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(t.timestamp() * 1000)


def group_posts_since(gids, since_ms):
    """Group posts to `gids` in the sealed ledger since `since_ms`."""
    return sum(1 for e in approvedmsg.sent_entries(SENT) if e["ts"] >= since_ms and e.get("group") in gids)


def working_days_granted(ts):
    """The owner's direct message `ts` saying "working days licence on". Raises Refused."""
    own = owners()
    if not own:
        raise Refused("config.json names no owner (an admins UUID that is also a direct chat)")
    try:
        env, dm, src = msglookup.owner_dm(ts)
    except msglookup.Refused as e:
        raise Refused(f"no working-days licence from the owner for {ts}: {e}")
    if src.lower() not in own or dm.get("groupV2") or dm.get("groupId") or dm.get("groupInfo"):
        raise Refused(f"message {ts} is not the owner's direct message")
    if _norm(dm.get("message")) not in WD_ON:
        raise Refused(f"the owner's message {ts} does not turn the working-days licence on "
                      "(he says \"working days licence on\")")
    return ts


def check_working_days(ts, gid, now_ms=None, cfg=None):
    """A live working-days licence for one more post to group `gid`, or Refused."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if isinstance(ts, bool) or not isinstance(ts, int) or ts <= 0:
        raise Refused("--working-days needs the timestamp of the owner's \"working days licence on\" message")
    wd = working_days_config(cfg)
    gids = {GROUPS[c] for c in wd["chats"]}
    if gid not in gids:
        raise Refused(f"the working-days licence covers only {', '.join(wd['chats'])}, not this chat")
    start = working_days_granted(ts)
    if start > now_ms + approvedmsg.FUTURE_SLACK_MS:
        raise Refused(f"working-days licence {ts} starts in the future")
    why = revoked_after(start)
    if why:
        raise Refused(f"working-days licence {ts} was revoked: {why}; the owner turns it on again with a new "
                      "\"working days licence on\"")
    zone = machine_zone(wd["timezone"])
    why = in_working_hours(wd, now_ms, zone)
    if why:
        raise Refused(f"working-days licence: {why}")
    used = group_posts_since(gids, local_midnight_ms(now_ms, zone))
    if used >= wd["daily_cap"]:
        raise Refused(f"already {used} posts in {', '.join(wd['chats'])} today (the working-days licence allows "
                      f"{wd['daily_cap']} a day, every group post counted)")
    return f"the owner's message {ts}; {used + 1} of {wd['daily_cap']} today"


def revoke(why="", now_ms=None):
    """End the licence now: a record in the data dir, then a DM to the owner, which lands in the
    sealed ledger. Returns (DM timestamp or None, a note on how the DM went)."""
    import daemonrpc, guard
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    os.makedirs(DATA, mode=0o750, exist_ok=True)
    with open(os.open(REVOKED, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at_ms": now_ms, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}) + "\n")
    owner = owner_uuid()
    text = REVOKE_PREFIX + "The agent will not post in the group under the standing or working-days licence any more." + (
        f" Reason: {why}" if why else "")
    ok, problems = guard.check(text, owner)
    if not ok:
        return None, "the DM was blocked: " + "; ".join(f"{n}: {w}" for n, w in problems)
    try:
        r = daemonrpc.call("send", {"recipient": [owner], "message": text}, rid="revoke-licence")
    except (OSError, daemonrpc.RPCError) as e:
        return None, f"the DM did not go through ({e})"
    if "error" in r:
        return None, "the DM did not go through: " + json.dumps(r["error"])[:300]
    ts = (r.get("result") or {}).get("timestamp")
    guard.audit("SENT", owner, text, "licence revoked", ts=ts)
    return ts, "the owner was told by DM"
