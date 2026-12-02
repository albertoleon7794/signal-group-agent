"""Work-order ids (WO-n): short names for the agent's work-order DMs, bound to the sealed send ledger.

rpc-proxy.py, outside the agent's sandbox, assigns the id when it forwards a `send` to a direct chat
whose text has a work-order line ("Work order:", "Work order (backlog):", "Work order (track):"):
  - the next number after the highest "wo" in <home>/sent.jsonl (an edit keeps its original's id);
  - the placeholder "WO-?" in the text becomes "WO-<n>"; a text without the placeholder gets a first
    line "WO-<n>". So the id the owner sees is in the text he approves, and in the ledger line ("wo").
The agent can neither write the ledger nor pick the number: a "WO-7" it types itself is only text,
and the proxy still puts the real id in.

`task.py supersede WO-a WO-b` asks the dispatcher to record that WO-b replaces WO-a; from then on a 👍
on WO-a is refused in code (dispatch.py, on the host, from <state dir>/superseded.json). It only
narrows, so anyone's request is honoured. `task.py pending` lists the work orders awaiting a 👍.

Pure functions over the ledger file, shared by rpc-proxy.py, task.py and worker/dispatch.py."""
import json, re

PLACEHOLDER = "WO-?"
HEADER = re.compile(r"^\s*work order(\s*\((backlog|track)\))?\s*:", re.I | re.M)
WO_ID = re.compile(r"^(?:WO-)?([1-9][0-9]{0,6})$", re.I)


def is_work_order(text):
    return isinstance(text, str) and bool(HEADER.search(text))


def parse_id(s):
    """'WO-12' or '12' -> 12; None otherwise."""
    m = WO_ID.match(str(s or "").strip())
    return int(m.group(1)) if m else None


def _entries(path):
    try:
        fh = open(path, encoding="utf-8", errors="replace")
    except OSError:
        return
    with fh:
        for line in fh:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict) and isinstance(o.get("ts"), int) and not isinstance(o.get("ts"), bool):
                yield o


def _wo(e):
    v = e.get("wo")
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def max_id(path):
    return max((_wo(e) or 0 for e in _entries(path)), default=0)


def id_of(path, ts):
    """The WO id the ledger records for message `ts` (or for the message it edits), or None."""
    root = None
    for e in _entries(path):
        if e["ts"] == ts:
            if _wo(e):
                return _wo(e)
            root = e.get("edit_of") if isinstance(e.get("edit_of"), int) else None
    if root:
        for e in _entries(path):
            if e["ts"] == root and _wo(e):
                return _wo(e)
    return None


def stamp(message, n):
    """The text with its id in: the placeholder replaced, or a first line "WO-<n>"."""
    if PLACEHOLDER in message:
        return message.replace(PLACEHOLDER, f"WO-{n}")
    if re.search(rf"(?<![\w-])WO-{n}(?![\w-])", message.splitlines()[0] if message else ""):
        return message
    return f"WO-{n}\n{message}"


def ts_of(path, n):
    """Every message timestamp the ledger ties to WO-n: the order itself and its edits, oldest first."""
    es = list(_entries(path))
    roots = {e["ts"] for e in es if _wo(e) == n}
    return sorted(roots | {e["ts"] for e in es if e.get("edit_of") in roots})


def work_orders(path):
    """{id: the newest ledger entry carrying it} (an edited order's final version)."""
    out = {}
    for e in _entries(path):
        n = _wo(e)
        if n and (n not in out or e["ts"] >= out[n]["ts"]):
            out[n] = e
    return out
