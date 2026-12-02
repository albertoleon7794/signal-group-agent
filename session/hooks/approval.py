#!/usr/bin/env python3
"""Owner approvals for actions the deletion guardrail (protect-unpushed.py) blocks.

Run by the agent, inside the sandbox:

  approval.py request --cmd '<exact command or tool summary from the denial>'
      writes a request file into $SIGNAL_AGENT_HOME-data/approval-requests/ and prints the
      request id, its hash and the direct message to send to the owner with send.py.
  approval.py sent <id> --ts <timestamp send.py printed>
      records which Signal message carried the ask.
  approval.py status [<id>]
      shows what the owner has answered so far (read-only).

Request files are UNTRUSTED input: the agent writes them. Approval comes only from an
owner's direct message or reaction in messages.jsonl (written by the daemon, never by the
agent) and is consumed in the guardrail's own state file, which the agent cannot write.
This module is also imported by the guardrail hook for the verification logic.
"""
import argparse, glob, hashlib, json, os, re, secrets, sys, time

TTL_HOURS = float(os.environ.get("SAS_APPROVAL_TTL_HOURS", "24"))
APPROVE_EMOJI = {"\U0001F44D", "✅", "\U0001F44C"}          # thumbs up, check mark, OK hand
DECLINE_EMOJI = {"\U0001F44E", "❌"}                         # thumbs down, cross mark
_EMOJI_NOISE = re.compile("[️\U0001F3FB-\U0001F3FF]")      # variation selector, skin tones
_APPROVE_WORDS = re.compile(r"\b(approve[sd]?|approval granted|yes|ok|okay|go ahead|allowed?|confirmed?)\b", re.I)
_DECLINE_WORDS = re.compile(r"\b(no|nope|decline[sd]?|deny|denied|reject(ed)?|stop|don'?t|do not|cancel)\b", re.I)


def agent_home():
    return os.path.expanduser(os.environ.get("SIGNAL_AGENT_HOME", "~/.signal-agent"))


def agent_data():
    """The agent-writable sibling of the home (agentcfg.DATA). Untrusted: never import from it."""
    return os.path.expanduser(os.environ.get("SIGNAL_AGENT_DATA") or os.path.normpath(agent_home()) + "-data")


def request_dir():
    return os.path.expanduser(os.environ.get("SAS_REQUEST_DIR") or os.path.join(agent_data(), "approval-requests"))


def load_config():
    with open(os.path.join(agent_home(), "config.json"), encoding="utf-8") as fh:
        return json.load(fh)


def key_hash(key):
    """The short hash that binds an approval to one exact command or edit."""
    return hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()[:12]


def owner_name(cfg):
    admins = {u.lower() for u in (cfg.get("admins") or {})}
    for name, uuid in (cfg.get("direct") or {}).items():
        if str(uuid).lower() in admins:
            return name
    return None


_ABS_PATH = re.compile(r"(?<![\w.~/-])/[^\s'\"`;|&<>(){}]+")


def work_dir_path():
    return os.path.normpath(os.environ.get("SAS_WORK_DIR") or os.path.expanduser("~/signal-agent-work"))


def _repo_root(p):
    d = p
    while d and d != "/":
        if os.path.lexists(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return None


def display_path(p):
    """A path as the owner should see it in a Signal message, which the send guard refuses to
    carry operator paths (the shared tree, home directories): inside a git repo, the repo's name
    (relative to work_dir, or its directory name) and the path within it; elsewhere under work_dir,
    relative to work_dir; under the home directory, with ~; otherwise unchanged."""
    p = os.path.normpath(p)
    work_dir = work_dir_path()
    home = os.path.expanduser("~")
    root = _repo_root(p)
    if root:
        name = os.path.relpath(root, work_dir) if root.startswith(work_dir + "/") else os.path.basename(root)
        if "/.wk-worktrees/" in root + "/":
            name = os.path.relpath(root, os.path.join(work_dir, ".wk-worktrees"))
        rel = os.path.relpath(p, root)
        return name if rel == "." else f"{name}/{rel}"
    if p == work_dir or p.startswith(work_dir + "/"):
        return "work_dir" + p[len(work_dir):]
    if home not in ("", "/") and (p == home or p.startswith(home + "/")):
        return "~" + p[len(home):]
    return p


def display_cmd(cmd):
    """The command with every absolute path shown by display_path(). Only for the message: the
    approval itself stays bound to the exact command through its hash."""
    return _ABS_PATH.sub(lambda m: display_path(m.group(0)), cmd)


def dm_text(req):
    return (f"Approval request {req['id']} [{req['hash']}]: the agent wants to run:\n{display_cmd(req['cmd'])}\n"
            f"Reply with a thumbs-up to approve it once, or a thumbs-down to decline "
            f"(or quote this message and say approve / decline). Expires in {TTL_HOURS:g}h.")


# ---------------------------------------------------------------- messages.jsonl

def envelopes(messages_path):
    try:
        fh = open(messages_path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            env = o.get("envelope") or (o.get("params") or {}).get("envelope")
            if isinstance(env, dict):
                yield env


def _words(text):
    if _DECLINE_WORDS.search(text or ""):
        return "decline"
    if _APPROVE_WORDS.search(text or ""):
        return "approve"
    return None


def owner_responses(req_id, req_hash, ask_ts, cfg, messages_path, ttl_hours=None):
    """Owner answers to the ask message `ask_ts`, oldest first: [(verdict, owner_ts, how)].

    Only an admin's DIRECT message (no groupInfo), sent after the ask and within the TTL,
    counts: a reaction on exactly the ask (sent by the agent), a quote of the ask whose
    quoted text carries the request hash, or a plain reply naming the request id."""
    ttl_ms = (TTL_HOURS if ttl_hours is None else ttl_hours) * 3_600_000
    admins = {u.lower() for u in (cfg.get("admins") or {})}
    agent = str(cfg.get("agent_uuid") or "").lower()
    out, reactions = [], {}
    for env in envelopes(messages_path):
        src = str(env.get("sourceUuid") or "").lower()
        dm = env.get("dataMessage")
        if src not in admins or not isinstance(dm, dict) or dm.get("groupInfo"):
            continue
        ts = dm.get("timestamp") or env.get("timestamp")
        if not isinstance(ts, int) or ts <= ask_ts or ts > ask_ts + ttl_ms:
            continue
        r = dm.get("reaction")
        if isinstance(r, dict):
            target_author = str(r.get("targetAuthorUuid") or r.get("targetAuthor") or "").lower()
            if r.get("targetSentTimestamp") != ask_ts or target_author != agent:
                continue
            emoji = _EMOJI_NOISE.sub("", str(r.get("emoji") or ""))
            if r.get("isRemove"):
                reactions.pop(emoji, None)
                continue
            verdict = "approve" if emoji in APPROVE_EMOJI else "decline" if emoji in DECLINE_EMOJI else None
            if verdict:
                reactions[emoji] = (verdict, ts, f"reaction {emoji}")
            continue
        text = dm.get("message") or ""
        q = dm.get("quote")
        if isinstance(q, dict) and q.get("id") == ask_ts:
            if req_hash not in str(q.get("text") or ""):
                continue                                   # quoting some other text: not this ask
            v = _words(text)
            if v:
                out.append((v, ts, "quoted reply"))
            continue
        if req_id and re.search(r"(?<![A-Za-z0-9])" + re.escape(req_id) + r"(?![A-Za-z0-9])", text, re.I):
            v = _words(text.replace(req_id, " "))
            if v:
                out.append((v, ts, "reply naming the request id"))
    out.extend(reactions.values())
    return sorted(out, key=lambda x: x[1])


def verdict(responses):
    """Any decline wins; otherwise the first approval; otherwise None."""
    if any(v == "decline" for v, _, _ in responses):
        return next(x for x in responses if x[0] == "decline")
    return next((x for x in responses if x[0] == "approve"), None)


def read_requests(hash_=None):
    """Request files, newest first. Untrusted: malformed ones are skipped."""
    reqs = []
    for p in glob.glob(os.path.join(request_dir(), "*.json")):
        try:
            if os.path.getsize(p) > 65536:
                continue
            with open(p, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not isinstance(d.get("hash"), str):
            continue
        if hash_ and d["hash"] != hash_:
            continue
        reqs.append(d)
    return sorted(reqs, key=lambda d: d.get("created") or 0, reverse=True)


# ---------------------------------------------------------------- CLI

def _req_path(rid):
    if not re.fullmatch(r"R[0-9a-f]{6}", rid):
        sys.exit(f"bad request id {rid!r}")
    return os.path.join(request_dir(), rid + ".json")


def cmd_request(a):
    cfg = load_config()
    rid = "R" + secrets.token_hex(3)
    req = {"id": rid, "hash": key_hash(a.cmd), "cmd": a.cmd, "created": int(time.time() * 1000), "ask_ts": None}
    os.makedirs(request_dir(), mode=0o750, exist_ok=True)
    with open(_req_path(rid), "x", encoding="utf-8") as fh:
        json.dump(req, fh)
    who = owner_name(cfg) or "<owner name from config direct>"
    text = dm_text(req)
    print(f"request id: {rid}\nhash: {req['hash']}\n\nsend this to the owner:\n")
    print(f"  python3 {agent_home()}/send.py {_shq(text)} --to {who}\n")
    print(f"then record the timestamp send.py prints:\n\n  python3 {os.path.abspath(__file__)} sent {rid} --ts <timestamp>\n")
    print("When the owner approves, retry the exact same command or edit; the approval works once.")


def _shq(s):
    import shlex
    return shlex.quote(s)


def cmd_sent(a):
    p = _req_path(a.id)
    with open(p, encoding="utf-8") as fh:
        req = json.load(fh)
    req["ask_ts"] = a.ts
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(req, fh)
    os.replace(tmp, p)
    print(f"{a.id}: ask recorded as message {a.ts}; waiting for the owner")


def cmd_status(a):
    cfg = load_config()
    msgs = os.path.join(agent_home(), "messages.jsonl")
    for req in read_requests():
        if a.id and req["id"] != a.id:
            continue
        ask = req.get("ask_ts")
        if not isinstance(ask, int):
            print(f"{req['id']} [{req['hash']}]: not sent yet (run `sent`)")
            continue
        v = verdict(owner_responses(req["id"], req["hash"], ask, cfg, msgs))
        state = "waiting for the owner" if not v else f"{v[0]}d by the owner ({v[2]}, message {v[1]})"
        expired = time.time() * 1000 > ask + TTL_HOURS * 3_600_000
        print(f"{req['id']} [{req['hash']}]: {state}{' (EXPIRED)' if expired else ''}  {req.get('cmd', '')[:120]!r}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="op", required=True)
    r = sub.add_parser("request"); r.add_argument("--cmd", required=True); r.set_defaults(fn=cmd_request)
    s = sub.add_parser("sent"); s.add_argument("id"); s.add_argument("--ts", type=int, required=True); s.set_defaults(fn=cmd_sent)
    t = sub.add_parser("status"); t.add_argument("id", nargs="?"); t.set_defaults(fn=cmd_status)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
