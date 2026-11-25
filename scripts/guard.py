"""Outbound guardrails. Everything the agent says to other people passes through here.

The rules cover what must never leave (keys, credentials, local paths, emails,
long opaque tokens, any attribution to the AI agent) plus the operational
mistakes that are easy to make from a script: posting twice, posting to the
wrong place, posting while nobody meant it to. Add project-specific rules in
config.json ("guard_extra_rules"), not here.
"""
import hashlib, json, os, re, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agentcfg import HOME, GROUPS, EXTRA_RULES

PAUSE_FILE = os.path.join(HOME, "PAUSED")          # kill switch: `touch` it to mute the agent
AUDIT = os.path.join(HOME, "outbound.log")         # every attempt, send and refusal
RECENT = os.path.join(HOME, ".recent-sends.json")

MAX_CHARS = 4000
DEDUPE_WINDOW_SEC = 600

# (name, pattern, why), matched case-insensitively against the outbound text.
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
] + list(EXTRA_RULES)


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


def audit(status, group, text, note=""):
    line = json.dumps({
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": status, "group": group, "note": note, "text": text,
    })
    with open(AUDIT, "a") as fh:
        fh.write(line + "\n")


def check(text, group, force=False, reason=""):
    """Return (ok, problems). Refusals and sends are both audited."""
    problems = []

    if group not in GROUPS.values():
        problems.append(("wrong destination", "not one of the configured groups"))
    if os.path.exists(PAUSE_FILE):
        problems.append(("paused", f"{PAUSE_FILE} exists: the agent is muted"))
    if len(text) > MAX_CHARS:
        problems.append(("too long", f"{len(text)} chars, limit {MAX_CHARS}"))
    if not text.strip():
        problems.append(("empty", "nothing to say"))
    for name, pattern, why in RULES:
        if re.search(pattern, text, re.IGNORECASE):
            problems.append((name, why))

    # Per group: the same announcement going to two groups is not a double post.
    digest = hashlib.sha256((group + "\n" + text.strip()).encode()).hexdigest()[:16]
    recent = _load_recent()
    if digest in recent and time.time() - recent[digest] < DEDUPE_WINDOW_SEC:
        problems.append(("duplicate", f"identical message sent {int(time.time() - recent[digest])}s ago"))

    # `paused`, `wrong destination` and `empty` are absolute: --force does not override them.
    hard = {"paused", "wrong destination", "empty"}
    blocking = [p for p in problems if p[0] in hard or not force]
    if blocking:
        audit("REFUSED", group, text, "; ".join(f"{n}: {w}" for n, w in blocking))
        return False, blocking
    if problems and force:
        audit("FORCED", group, text, f"reason={reason!r}; overrode: " + "; ".join(n for n, _ in problems))

    recent[digest] = time.time()
    _save_recent(recent)
    # Record the ATTEMPT before the message leaves, not after it is acknowledged:
    # a send whose acknowledgement is lost still went out.
    audit("ATTEMPT", group, text)
    return True, []
