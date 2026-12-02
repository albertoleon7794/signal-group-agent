#!/usr/bin/env python3
"""List the groups the agent's account is in, with their IDs, through the running daemon.

With the session hardening on (config.json "session_hardening", or a worker level above off) only the groups
configured in config.json are shown, plus a count of the
others: the agent has no business with groups it does not serve. The operator setting
up a new group uses --all, which lists every group and marks the configured ones.

Use this (not `signal-cli listGroups`) once the service is running: a second
signal-cli process on the same account hangs and can corrupt the store.

Usage:  list-groups.py [--all]
"""
import argparse, os, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from agentcfg import GROUPS, GROUP_NAMES, HARDENED
import daemonrpc

ap = argparse.ArgumentParser()
ap.add_argument("--all", action="store_true", help="list every group the account is in (operator setup)")
a = ap.parse_args()

r = daemonrpc.call("listGroups", {}, timeout=30)
if "error" in r:
    sys.exit("ERROR: " + str(r["error"])[:400])
groups = r.get("result") or []
others = 0
for g in groups:
    name = GROUP_NAMES.get(g.get("id"))
    if not HARDENED:                      # plain mode, as always: every group, one plain line each
        print(f"{g['id']}  {g.get('name') or '(no name)'}  members={len(g.get('members') or [])}")
        continue
    if not name and not a.all:
        others += 1
        continue
    mark = f'[configured as "{name}"]' if name else "[not configured]"
    print(f"{g['id']}  {g.get('name') or '(no name)'}  members={len(g.get('members') or [])}  {mark}")
if others:
    print(f"(+{others} other group{'s' if others != 1 else ''} the account is in, not configured; --all lists them)")
visible = {g.get("id") for g in groups}
for name, gid in GROUPS.items():
    if HARDENED and gid not in visible:
        print(f'!! configured group "{name}" is not among the account\'s groups (wrong id, or the agent was removed)')
