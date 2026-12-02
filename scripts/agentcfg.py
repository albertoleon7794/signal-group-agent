"""Shared settings for every script in the kit.

All account-specific values (the agent's number and UUID, the group IDs, who
counts as an admin) live in ONE file, ~/.signal-agent/config.json, so the
scripts themselves carry nothing private and can be shared as they are.
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import workercfg

HOME = os.path.expanduser(os.environ.get("SIGNAL_AGENT_HOME", "~/.signal-agent"))
_CFG_PATH = os.path.join(HOME, "config.json")

with open(_CFG_PATH, encoding="utf-8") as fh:
    CFG = json.load(fh)

ACCOUNT = CFG["account"]
AGENT_UUID = CFG["agent_uuid"]
GROUPS = dict(CFG["groups"])                       # name -> group id (the only allowed destinations)
GROUP_NAMES = {gid: name for name, gid in GROUPS.items()}
ADMINS = dict(CFG.get("admins", {}))               # uuid -> label; identity is the UUID ONLY
STALE_HOURS = float(CFG.get("stale_hours", 24))
MENTION_REPLY_HOURS = float(CFG.get("mention_reply_hours", 24))   # how long an @mention licenses a reply
JOIN_WATCH_GROUP = GROUPS.get(CFG.get("join_watch_group", ""), None)
EXTRA_RULES = [tuple(r) for r in CFG.get("guard_extra_rules", [])]
# The development worker (worker/dispatch.py): repos it may work on and its limits. Entries
# that do not validate are dropped (install.sh --check lists them).
WORKER, WORKER_PROBLEMS = workercfg.parse(CFG)
# The session-side hardening (group posts only as an answer to an @mention or under a licence, the scope filter,
# the send ledger, read-only git in the session) is an explicit option: "session_hardening": true, or any worker
# level above off. Off, the agent posts and records as it always did.
HARDENED = workercfg.hardened(CFG)
# The 1:1 chats the agent may talk to: only with the hardening on. Without it the simple agent serves its groups
# alone, as it always did, and "direct" in config.json is ignored.
DIRECT = dict(CFG.get("direct") or {}) if HARDENED else {}   # name -> uuid
DIRECT_NAMES = {uuid.lower(): name for name, uuid in DIRECT.items()}

# Written by the daemon (read-only to the agent's session): the home root.
SOCKET = os.path.join(HOME, "socket")
MESSAGES = os.path.join(HOME, "messages.jsonl")
SENT = os.path.join(HOME, "sent.jsonl")            # rpc-proxy.py: every successful send (the sealed ledger)

# Everything the agent itself writes lives in DATA. With the session hardening on (HARDENED) it is a SIBLING
# of the home (<home>-data), the only agent-owned folder the sandbox may write: it cannot sit inside the home,
# because the session's Edit deny on the home (which keeps the scripts and config read-only) would override
# the write grant. Without the hardening (the default) DATA is the home itself, where the simple agent has
# always kept its audit log, tracker and join state. Nothing is ever imported or executed from DATA: keep it off
# sys.path. SIGNAL_AGENT_DATA overrides the location (tests; set it for the daemon and session alike).
DATA = os.path.expanduser(os.environ.get("SIGNAL_AGENT_DATA")
                          or (os.path.normpath(HOME) + "-data" if HARDENED else HOME))
ATTACHMENT_STORE = os.path.expanduser("~/.local/share/signal-cli/attachments")   # signal-cli's own store (plain mode reads it)
AUDIT = os.path.join(DATA, "outbound.log")         # every send attempt, send and refusal
RECENT = os.path.join(DATA, ".recent-sends.json")
REPORTS_LOG = os.path.join(DATA, "reports.jsonl")
REPORTS_MD = os.path.join(DATA, "REPORTS.md")
INBOX = os.path.join(DATA, "inbox")
JOIN_SEEN = os.path.join(DATA, "join-seen.json")
JOIN_MEMBERS = os.path.join(DATA, "join-members.json")
# Development tasks: task.py writes queue/, the host-side dispatcher moves each task on to
# running/, done/ or rejected/. relayed.json records which outcomes the owner has been told.
TASKS = os.path.join(DATA, "tasks")
# SIGNAL_AGENT_READONLY=1 (set by `resume.sh --peek`): look, never write. The data dir is not
# created, and reports.py files no rows and does not re-render REPORTS.md.
READONLY = os.environ.get("SIGNAL_AGENT_READONLY", "") not in ("", "0")
if not READONLY:
    try:
        os.makedirs(DATA, mode=0o750, exist_ok=True)
    except OSError:
        pass                                       # read-only home: writers report their own error
# Attachments of in-scope messages, staged by scope-filter.py (attstage.py) on the host: read-only
# to the agent, like the rest of the home. signal-cli's own store is not readable from the sandbox.
ATTACHMENTS = os.path.join(HOME, "attachments")
