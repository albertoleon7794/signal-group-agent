#!/usr/bin/env python3
"""Split the daemon's raw output (stdin, one JSON envelope per line) by scope.

The agent serves exactly the chats named in config.json: the groups in "groups"
and the 1:1 chats in "direct". daemon.sh pipes signal-cli's stdout through this
script, which appends every line, byte for byte, to one of two files:

  messages.jsonl       in scope: everything the agent's scripts read
  out-of-scope.jsonl   everything else (mode 600). Kept so nothing is lost, but no
                       script reads it, and the agent must not either.

A line is in scope only if a rule below says so; anything else, including a line
that cannot be parsed, is out of scope (default deny). config.json is re-read
whenever it changes, so adding a chat needs no restart; a config that fails to
load is reported to stderr and the last good one stays in force.

Capture must never stop, so a bad line is routed, never fatal.

After an in-scope line is written, attstage.py copies its attachments (allowed types, size
capped) from signal-cli's store into <home>/attachments/, which the agent can read but not
write. Out-of-scope lines are never staged, and a staging failure never affects the line.
"""
import json, os, sys

try:
    import attstage
except Exception as _e:                      # capture must run even without the stager
    attstage = None
    _ATTSTAGE_ERROR = f"{_e.__class__.__name__}: {_e}"

HOME = os.path.expanduser(os.environ.get("SIGNAL_AGENT_HOME", "~/.signal-agent"))
CONFIG = os.path.join(HOME, "config.json")
IN_SCOPE = os.path.join(HOME, "messages.jsonl")
OUT_OF_SCOPE = os.path.join(HOME, "out-of-scope.jsonl")


def log(msg):
    try:
        sys.stderr.write(f"scope-filter: {msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def parse_scope(cfg):
    """config dict -> the allowlist (group ids, direct uuids, agent uuid) plus what attachment
    staging needs (owner uuids, chat labels, limits). Raises on a malformed config."""
    groups = cfg["groups"]
    direct = cfg.get("direct") or {}
    if not isinstance(groups, dict) or not isinstance(direct, dict):
        raise ValueError("groups and direct must be objects")
    if not all(isinstance(v, str) for v in list(groups.values()) + list(direct.values())):
        raise ValueError("group ids and direct uuids must be strings")
    admins = {str(u).lower() for u in (cfg.get("admins") or {})}
    labels = {gid: f"group:{name}" for name, gid in groups.items()}
    labels.update({u.lower(): f"direct:{name}" for name, u in direct.items()})
    return {
        "groups": frozenset(groups.values()),
        "direct": frozenset(u.lower() for u in direct.values()),
        "agent": str(cfg.get("agent_uuid") or "").lower(),
        # The owner: an admin who is also one of the direct chats (as session/launch.sh renders it).
        "owners": frozenset(u.lower() for u in direct.values() if u.lower() in admins),
        "labels": labels,
        "attach": attstage.limits(cfg) if attstage else {"enabled": False},
    }


EMPTY = {"groups": frozenset(), "direct": frozenset(), "agent": "", "owners": frozenset(),
         "labels": {}, "attach": {"enabled": False}}


def in_scope(obj, scope):
    """True if this decoded daemon line belongs to an allowed chat. Default deny."""
    if not isinstance(obj, dict):
        return False
    env = obj.get("envelope") or (obj.get("params") or {}).get("envelope")
    if not isinstance(env, dict):
        return False
    src = str(env.get("sourceUuid") or env.get("source") or "").lower()

    if env.get("storyMessage"):
        return False

    sync = env.get("syncMessage")
    if sync:
        # Only the agent's own sends, to an allowed chat (from its phone, the primary
        # device). Contacts, read syncs, blocked lists and the rest stay out.
        sent = sync.get("sentMessage") if isinstance(sync, dict) else None
        if not scope["agent"] or src != scope["agent"] or not isinstance(sent, dict):
            return False
        if sent.get("storyMessage"):
            return False
        if "groupInfo" in sent:
            return (sent.get("groupInfo") or {}).get("groupId") in scope["groups"]
        dest = str(sent.get("destinationUuid") or sent.get("destination") or "").lower()
        return bool(dest) and dest in scope["direct"]

    # Anything carrying a group context is judged by the group alone.
    dm = env.get("dataMessage") or {}
    edit = (env.get("editMessage") or {}).get("dataMessage") or {}
    typing = env.get("typingMessage") or {}
    for part in (dm, edit):
        if "groupInfo" in part:
            return (part.get("groupInfo") or {}).get("groupId") in scope["groups"]
    if typing.get("groupId"):
        return typing["groupId"] in scope["groups"]

    # No group: a 1:1 message, receipt or typing indicator. Only allowed people.
    return bool(src) and src in scope["direct"]


class Scope:
    """The allowlist, reloaded from config.json whenever the file changes."""

    def __init__(self, path):
        self.path = path
        self.current = EMPTY
        self.sig = None          # signature of the config last tried (good or bad)
        self.refresh()

    def refresh(self):
        try:
            st = os.stat(self.path)
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError as e:
            if self.sig != "missing":
                log(f"cannot read config ({e.__class__.__name__}); keeping the previous allowlist")
                self.sig = "missing"
            return self.current
        if sig == self.sig:
            return self.current
        self.sig = sig
        try:
            with open(self.path, encoding="utf-8") as fh:
                new = parse_scope(json.load(fh))
        except Exception as e:
            log(f"config reload failed ({e.__class__.__name__}: {e}); keeping the previous allowlist")
            return self.current
        if new != self.current:
            log(f"allowlist loaded: {len(new['groups'])} group(s), {len(new['direct'])} direct")
        self.current = new
        return self.current


def append(path, line):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def route(line, scope):
    """Return the file a raw line (bytes) belongs in."""
    try:
        ok = in_scope(json.loads(line), scope)
    except Exception:
        ok = False
    return IN_SCOPE if ok else OUT_OF_SCOPE


def stage(line, scope):
    """Copy an in-scope line's attachments into <home>/attachments/. Never raises."""
    if attstage is None:
        return
    try:
        attstage.stage_line(line, scope, HOME, log)
    except Exception as e:
        log(f"attachment staging failed ({e.__class__.__name__}); message kept")


def main():
    if attstage is None:
        log(f"attachment staging off: attstage.py did not load ({_ATTSTAGE_ERROR})")
    scope = Scope(CONFIG)
    stdin = sys.stdin.buffer
    while True:
        try:
            line = stdin.readline()
        except Exception as e:
            log(f"read error ({e.__class__.__name__}: {e}); exiting so daemon.sh restarts capture")
            sys.exit(1)
        if not line:
            return                                  # EOF: signal-cli has exited
        if not line.strip():
            continue
        if not line.endswith(b"\n"):
            line += b"\n"
        dest = OUT_OF_SCOPE
        current = EMPTY
        try:
            current = scope.refresh()
            dest = route(line, current)
        except Exception as e:
            dest = OUT_OF_SCOPE
            log(f"routing error ({e.__class__.__name__}); line kept out of scope")
        try:
            append(dest, line)
        except Exception as e:
            log(f"write to {os.path.basename(dest)} failed ({e.__class__.__name__}: {e}); line lost")
        if dest == IN_SCOPE:                        # only after the line is safely written
            stage(line, current)


if __name__ == "__main__":
    main()
