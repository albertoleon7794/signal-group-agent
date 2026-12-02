"""Outbound guardrails. Everything the agent says to other people passes through here.

The rules cover what must never leave (keys, credentials, local paths, emails,
long opaque tokens, any attribution to the AI agent) plus the operational
mistakes that are easy to make from a script: posting twice, posting to the
wrong place, posting while nobody meant it to. Add project-specific rules in
config.json ("guard_extra_rules"), not here.
"""
import hashlib, json, os, re, sys, time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agentcfg import HOME, AUDIT, RECENT, GROUPS, GROUP_NAMES, DIRECT, DIRECT_NAMES, EXTRA_RULES, ADMINS, HARDENED
import licence as standing, msglookup

PAUSE_FILE = os.path.join(HOME, "PAUSED")          # kill switch: `touch` it to mute the agent (not in DATA)

MAX_CHARS = 4000
DEDUPE_WINDOW_SEC = 600

# (name, pattern, why), matched case-insensitively against the outbound text.
# Secret rules are in HARD below: --force cannot override them.
RULES = [
    ("private key",       r"-----BEGIN [A-Z ]*PRIVATE KEY", "key material"),
    ("credential path",   r"\.ssh/|id_ed25519|id_rsa|\.aws/credentials", "credential location"),
    ("local path",        r"/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+", "a path on the operator's machine"),
    ("tunnel host",       r"[A-Za-z0-9-]+\.ngrok\.(app|io|dev)", "identifies a machine and is reusable while up"),
    ("did:peer",          r"did:peer:[0-9A-Za-z]", "a peer DID belongs to someone's device"),
    ("long did",          r"did:[a-z0-9]+:[A-Za-z0-9._%-]{60,}", "long DIDs identify a specific agent"),
    ("email",             r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "a personal address"),
    ("agent attribution", r"\bclaude\b|\banthropic\b", "never sign or attribute posts to the AI agent"),
    ("opaque blob",       r"[A-Za-z0-9_-]{120,}", "a long opaque token: likely a key, ciphertext or encoded document"),
]

# Rules --force can never override: the agent must not post secrets, post while muted,
# post somewhere not configured, post nothing, or speak in a group unprompted.
# Plain mode (no session hardening) keeps the original three: --force could always override the rest there.
HARD = {"paused", "wrong destination", "empty", "private key", "credential path", "opaque blob",
        "unlicensed group post"} if HARDENED else {"paused", "wrong destination", "empty"}

# The owner's own direct chat: paths on this machine (local and repo paths, the shared tree) are
# useful there and leak nothing, and the agent-tool folder names (.claude, CLAUDE.md,
# ~/.claude-signal-worker) are not attribution. Every other rule, and every HARD rule, still applies.
OWNER_DM_RELAXED = {"local path", "operator path"}
OWNER_DM_ATTRIBUTION = r"(?<![./~-])\bclaude\b(?!-|/|\.md\b)|\banthropic\b"

# guard_extra_rules entries are [name, regex, reason] (soft) or [name, regex, reason, "hard"].
for _r in EXTRA_RULES:
    RULES.append(tuple(_r[:3]))
    if len(_r) > 3 and str(_r[3]).lower() == "hard":
        HARD.add(_r[0])


def _load_recent():
    try:
        with open(RECENT) as fh:
            return json.load(fh)
    except Exception:
        return {}


def _save_recent(d):
    cutoff = time.time() - DEDUPE_WINDOW_SEC
    d = {k: v for k, v in d.items() if v > cutoff}
    try:
        with open(RECENT, "w") as fh:
            json.dump(d, fh)
    except Exception:
        pass


def label(dest):
    """'group:<name>' or 'direct:<name>' for a configured destination, else 'unknown'."""
    if dest in GROUP_NAMES:
        return f"group:{GROUP_NAMES[dest]}"
    if str(dest).lower() in DIRECT_NAMES:
        return f"direct:{DIRECT_NAMES[str(dest).lower()]}"
    return "unknown"


def audit(status, dest, text, note="", ts=None):
    if not HARDENED:                      # plain mode: the record is exactly the original one
        entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "status": status, "group": dest, "note": note, "text": text}
    else:
        entry = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": status, "to": label(dest),
            ("recipient" if label(dest).startswith("direct:") else "group"): dest,
            "note": note, "text": text,
        }
        if ts is not None:
            entry["ts"] = ts                  # the sent message's timestamp, for reactions to it
    line = json.dumps(entry)
    with open(AUDIT, "a") as fh:
        fh.write(line + "\n")


def owner_chat(dest):
    """True for a configured direct chat whose UUID is an admin's: the owner's own DM."""
    admins = {str(u).lower() for u in ADMINS}
    return dest in DIRECT.values() and str(dest).lower() in admins


def licence_name(quote_ts=None, owner_ts=None, licence_ts=None, workdays_ts=None):
    """How a group post is licensed, as recorded in the audit log."""
    if owner_ts:
        return f"owner:{owner_ts}"
    if workdays_ts:
        return f"workdays:{workdays_ts}"
    return f"mention:{quote_ts}" if quote_ts else f"standing:{licence_ts}"


def group_licence(group, quote_ts=None, quote_author=None, owner_ts=None, licence_ts=None, workdays_ts=None):
    """Raise msglookup.Refused unless this group post answers an @mention of the agent
    (quote_ts), is one the owner asked for in their direct chat (owner_ts), falls under the
    owner's standing licence (licence_ts; scripts/licence.py: 7 days, 4 posts per 24h), or under
    the working-days licence for his own chats (workdays_ts; working days, daytime, a daily cap)."""
    if sum(1 for v in (licence_ts, workdays_ts, owner_ts or quote_ts) if v) > 1:
        raise msglookup.Refused("--licence and --working-days are each for a post with no other licence "
                                "(--quote-ts, --owner-ts); give only one")
    if workdays_ts:
        try:
            standing.check_working_days(workdays_ts, group)
        except standing.Refused as e:
            raise msglookup.Refused(str(e))
    elif licence_ts:
        try:
            standing.check(licence_ts)
        except standing.Refused as e:
            raise msglookup.Refused(str(e))
    elif owner_ts:
        msglookup.owner_request(owner_ts)
    elif quote_ts:
        author = msglookup.mention(quote_ts, group)
        if quote_author and quote_author.lower() != author.lower():
            raise msglookup.Refused(f"--quote-author is not the sender of message {quote_ts}")
    else:
        raise msglookup.Refused("in a group the agent only answers an @mention: quote it with --quote-ts "
                                "<its timestamp>, or cite the owner's DM asking for this post with --owner-ts")


def check(text, group, force=False, reason="", quote_ts=None, quote_author=None, owner_ts=None, licence_ts=None,
          workdays_ts=None):
    """Return (ok, problems). Refusals and sends are both audited.

    `group` is the destination: a configured group id, or a configured direct uuid.
    A group post also needs a licence (see group_licence); a direct one does not.
    """
    problems = []
    licence = ""

    if group not in GROUPS.values() and group not in DIRECT.values():
        problems.append(("wrong destination", "not one of the configured groups or direct chats" if HARDENED
                                                else "not one of the configured groups"))
    if os.path.exists(PAUSE_FILE):
        problems.append(("paused", f"{PAUSE_FILE} exists: the agent is muted"))
    if len(text) > MAX_CHARS:
        problems.append(("too long", f"{len(text)} chars, limit {MAX_CHARS}"))
    if not text.strip():
        problems.append(("empty", "nothing to say"))
    if group in GROUPS.values() and HARDENED:        # the mention-only rule is the hardened option; plain mode as before
        try:
            group_licence(group, quote_ts, quote_author, owner_ts, licence_ts, workdays_ts)
            licence = "licence=" + licence_name(quote_ts, owner_ts, licence_ts, workdays_ts)
        except msglookup.Refused as e:
            problems.append(("unlicensed group post", str(e)))
    owner_dm = owner_chat(group)
    for name, pattern, why in RULES:
        if owner_dm and name in OWNER_DM_RELAXED and name not in HARD:
            continue
        if owner_dm and name == "agent attribution":
            pattern = OWNER_DM_ATTRIBUTION
        if re.search(pattern, text, re.IGNORECASE):
            problems.append((name, why))

    # Per destination: the same announcement going to two chats is not a double post.
    digest = hashlib.sha256((group + "\n" + text.strip()).encode()).hexdigest()[:16]
    recent = _load_recent()
    if digest in recent and time.time() - recent[digest] < DEDUPE_WINDOW_SEC:
        problems.append(("duplicate", f"identical message sent {int(time.time() - recent[digest])}s ago"))

    # HARD problems are absolute: --force does not override them.
    blocking = [p for p in problems if p[0] in HARD or not force]
    if blocking:
        audit("REFUSED", group, text, "; ".join(f"{n}: {w}" for n, w in blocking))
        return False, blocking
    if problems and force:
        audit("FORCED", group, text, f"reason={reason!r}; overrode: " + "; ".join(n for n, _ in problems)
              + (f"; {licence}" if licence else ""))

    recent[digest] = time.time()
    _save_recent(recent)
    # Record the ATTEMPT before the message leaves, not after it is acknowledged:
    # a send whose acknowledgement is lost still went out.
    audit("ATTEMPT", group, text, licence)
    return True, []
