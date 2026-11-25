#!/usr/bin/env python3
"""Print one line per NEW join request, and per new member who joined directly, in one group.

Optional. Set "join_watch_group" in config.json to the group to watch.
Read-only: listGroups + listContacts over the daemon socket. It never approves,
denies or changes anything (the owner decides who joins). It prints only the
requester's display name, never a number or UUID. join-seen.json keeps a request
from alerting twice, including across restarts.
"""
import datetime, json, os, socket, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agentcfg import HOME, SOCKET, JOIN_WATCH_GROUP

SEEN = os.path.join(HOME, "join-seen.json")
MEMBERS = os.path.join(HOME, "join-members.json")   # last known member set; first run seeds it silently


def rpc(method, params):
    s = socket.socket(socket.AF_UNIX)
    s.connect(SOCKET)
    s.settimeout(30)
    s.sendall((json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n").encode())
    buf = b""
    while b"\n" not in buf:
        chunk = s.recv(1 << 20)
        if not chunk:
            break
        buf += chunk
    s.close()
    return json.loads(buf.split(b"\n")[0])


def display_name(m):
    rid = m.get("uuid") or m.get("number")
    try:
        for c in rpc("listContacts", {"recipient": [rid]}).get("result", []):
            p = c.get("profile") or {}
            name = " ".join(x for x in (p.get("givenName"), p.get("familyName")) if x) or c.get("name")
            if name:
                return name
    except Exception:
        pass
    return "(no display name shared)"


def main():
    if not JOIN_WATCH_GROUP:
        return
    seen = set(json.load(open(SEEN))) if os.path.exists(SEEN) else set()
    groups = rpc("listGroups", {"detailed": True}).get("result", [])
    g = next((g for g in groups if g["id"] == JOIN_WATCH_GROUP), None)
    if g is None:
        print("JOIN CHECK ERROR: watched group not visible")
        return
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    current = g.get("requestingMembers", [])
    for m in current:
        key = m.get("uuid") or m.get("number")
        if key and key not in seen:
            print(f"JOIN REQUEST: {display_name(m)} at {now}", flush=True)
            seen.add(key)
    # Direct joins (invite link with approval off, or added by an admin) never pass
    # through requestingMembers, so diff the member list too. The first run only records it.
    members = {m.get("uuid") or m.get("number") for m in g.get("members", [])}
    if os.path.exists(MEMBERS):
        known = set(json.load(open(MEMBERS)))
        for m in g.get("members", []):
            key = m.get("uuid") or m.get("number")
            if key and key not in known and key not in seen:
                print(f"JOINED DIRECTLY (via link or added): {display_name(m)} at {now}", flush=True)
    with open(MEMBERS, "w") as f:
        json.dump(sorted(k for k in members if k), f)
    # Forget requests that are gone (approved or denied), so a later re-request alerts again.
    live = {m.get("uuid") or m.get("number") for m in current}
    with open(SEEN, "w") as f:
        json.dump(sorted(seen & live), f)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"JOIN CHECK ERROR: {type(e).__name__}", flush=True)
