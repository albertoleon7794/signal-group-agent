"""Shared settings for every script in the kit.

All account-specific values (the agent's number and UUID, the group IDs, who
counts as an admin) live in ONE file, ~/.signal-agent/config.json, so the
scripts themselves carry nothing private and can be shared as they are.
"""
import json, os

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
JOIN_WATCH_GROUP = GROUPS.get(CFG.get("join_watch_group", ""), None)
EXTRA_RULES = [tuple(r) for r in CFG.get("guard_extra_rules", [])]

SOCKET = os.path.join(HOME, "socket")
MESSAGES = os.path.join(HOME, "messages.jsonl")
ATTACHMENT_STORE = os.path.expanduser("~/.local/share/signal-cli/attachments")
