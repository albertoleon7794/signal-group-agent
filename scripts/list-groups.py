#!/usr/bin/env python3
"""List the groups the agent's account is in, with their IDs, through the running daemon.

Use this (not `signal-cli listGroups`) once the service is running: a second
signal-cli process on the same account hangs and can corrupt the store.
"""
import json, os, socket, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from agentcfg import SOCKET

s = socket.socket(socket.AF_UNIX)
s.connect(SOCKET)
s.settimeout(30)
s.sendall((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "listGroups", "params": {}}) + "\n").encode())
buf = b""
while b"\n" not in buf:
    chunk = s.recv(1 << 20)
    if not chunk:
        break
    buf += chunk
s.close()
for g in json.loads(buf.split(b"\n")[0]).get("result", []):
    print(f"{g['id']}  {g.get('name') or '(no name)'}  members={len(g.get('members') or [])}")
