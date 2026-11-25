#!/usr/bin/env python3
"""Stage inbound Signal attachments so they can be opened directly.

signal-cli writes attachments into its own store named by attachment id, which
often carries no usable extension. Image viewers and the agent's file reader
both key off the extension, so each attachment is linked into
~/.signal-agent/inbox/ under a name that says what it is, who sent it and when.

Usage:  attachments.py [--limit N]
"""
import argparse, json, io, os, shutil, sys, time

STORE = os.path.expanduser("~/.local/share/signal-cli/attachments")
INBOX = os.path.expanduser("~/.signal-agent/inbox")
MSGS = os.path.expanduser("~/.signal-agent/messages.jsonl")

EXT = {
    "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
    "image/gif": ".gif", "image/webp": ".webp", "image/heic": ".heic",
    "video/mp4": ".mp4", "video/quicktime": ".mov",
    "text/plain": ".txt", "application/json": ".json", "application/pdf": ".pdf",
    "application/zip": ".zip",
}

ap = argparse.ArgumentParser()
ap.add_argument("--limit", type=int, default=10)
a = ap.parse_args()

os.makedirs(INBOX, exist_ok=True)
rows = []
for line in io.open(MSGS, encoding="utf-8"):
    line = line.strip()
    if not line:
        continue
    try:
        d = json.loads(line)
    except Exception:
        continue
    env = d.get("envelope", {})
    dm = env.get("dataMessage") or {}
    for att in (dm.get("attachments") or []):
        rows.append((dm.get("timestamp"), env.get("sourceName") or "?", dm.get("message"), att))

if not rows:
    print("no attachments received yet")
    sys.exit(0)

for ts, who, body, att in rows[-a.limit:]:
    aid = att.get("id") or ""
    src = os.path.join(STORE, aid)
    ctype = (att.get("contentType") or "").lower()
    if not os.path.exists(src):
        print(f"MISSING in store: {aid} ({ctype}) — daemon may not have downloaded it")
        continue

    root, existing = os.path.splitext(aid)
    ext = existing if existing else EXT.get(ctype, ".bin")
    when = time.strftime("%H%M%S", time.localtime((ts or 0) / 1000))
    safe_who = "".join(c for c in who if c.isalnum() or c in "-_") or "unknown"
    dest = os.path.join(INBOX, f"{when}-{safe_who}-{root[:10]}{ext}")

    if not os.path.exists(dest):
        shutil.copy2(src, dest)
    kind = "IMAGE" if ctype.startswith("image/") else ctype or "unknown"
    print(f"[{kind}] {dest}")
    print(f"    from {who} · {att.get('size', '?')} bytes · said: {body!r}")
