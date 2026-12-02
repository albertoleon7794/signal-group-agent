"""Claims safeguard on the dispatcher's side (harness 1130, items C2 and C3; decisions D7, D8, D9).

scripts/claims.py parses claims.md (worker.claims_file). This module holds what the dispatcher does with it:

- once a pass, read the file and report: CLAIMS INVALID (an invalid line, or an unreadable file: it fails
  open, D7; once per distinct problem), CLAIMS CHANGED (a diff against the last-seen copy, flagging removed or
  rewritten claim lines not owned by the claims owner, D8) and CLAIM STALE (a claim past its review-by date: still
  enforced, once a day per claim);
- a hold record per held task or part (<state dir>/claim-holds/<hold id>.json): written when the worker's
  push guard refused a push with CLAIM HOLD (its marker), or when a start check finds the task's known files
  claimed. The task keeps its approval and its worktree. It is released (D9) when every claim that held it is
  gone from the file (removed, or no longer valid) or its landing PR merged, for a C3 hold when every
  overlapping PR is no longer open, or by the owner's 👍 on the CLAIM HOLD notice (task.py claims release), and
  it ends on a cancel.

Pure: paths, the clock and GitHub lookups are passed in."""
import datetime, json, os, re, time

import claims
import statefmt  # the state-file registry (B9.6)

STALE_PART_HOURS = 12.0                       # worker.stale_part_hours default (C3)
KIND = "claim-hold"                           # the retry-queue kind of a released standalone task


def _read(p, default):
    try:
        with open(p, encoding="utf-8") as fh:
            o = json.load(fh)
    except (OSError, ValueError):
        return default
    return statefmt.accept(p, o)


def _write(p, obj):
    os.makedirs(os.path.dirname(p), mode=0o750, exist_ok=True)
    tmp = p + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640), "w", encoding="utf-8") as fh:
        json.dump(statefmt.stamp(p, obj), fh)
    os.replace(tmp, p)


# ------------------------------------------------------------------------- the file, once a pass

def scan(path, state_dir, repos=None, today=None):
    """Read claims.md and return (st, events): st as claims.load() gives it; events [(kind, text)] to write,
    each problem once (state in <state dir>/claims-state.json, last-seen copy in claims-last.md)."""
    today = today or datetime.date.today()
    st = claims.load(path, repos)
    sp = os.path.join(state_dir, "claims-state.json")
    last_p = os.path.join(state_dir, "claims-last.md")
    state = _read(sp, {})
    state = state if isinstance(state, dict) else {}
    events = []
    if st["error"]:
        if state.get("error") != st["error"]:
            events.append(("claims-invalid", f"CLAIMS INVALID: the claims file could not be read ({st['error']}). "
                                             "Until it can, no claim holds any work (fail open). Fix or restore it."))
        state["error"] = st["error"]
        _write(sp, state)
        return st, events
    if state.get("error"):
        events.append(("claims-invalid", f"CLAIMS INVALID cleared: the claims file {path} can be read again."))
    state["error"] = None
    sig = sorted(raw for _n, raw, _w in st["invalid"])
    if st["invalid"] and sig != state.get("invalid"):
        lines = "\n".join(f"- line {n}: {why}\n  {raw[:200]}" for n, raw, why in st["invalid"][:10])
        events.append(("claims-invalid", f"CLAIMS INVALID: {len(st['invalid'])} line(s) in {path} break the strict "
                                         "format, so they protect nothing until fixed (the rest of the file still "
                                         f"applies; the format is at the top of scripts/claims.py):\n{lines}"))
    state["invalid"] = sig
    try:
        with open(last_p, encoding="utf-8") as fh:
            last = fh.read()
    except OSError:
        last = None
    if last is not None and last != st["text"]:
        ch = claims.changes(last, st["text"])
        flag = ""
        if ch["others"]:
            flag = (f"\nNote: {len(ch['others'])} claim line(s) not owned by {claims.claims_owner()} were removed or rewritten. "
                    "The agent never edits another owner's claim (D8): if it did, restore the line.")
        events.append(("claims-changed", f"CLAIMS CHANGED in {path}:\n{ch['diff'] or '(whitespace only)'}{flag}"))
    if last != st["text"]:
        os.makedirs(state_dir, mode=0o750, exist_ok=True)
        with open(last_p + ".tmp", "w", encoding="utf-8") as fh:
            fh.write(st["text"])
        os.replace(last_p + ".tmp", last_p)
    noted = state.get("stale") if isinstance(state.get("stale"), dict) else {}
    keep = {}
    for c in st["claims"]:
        if claims.stale(c, today):
            keep[c["key"]] = noted.get(c["key"])
            if noted.get(c["key"]) != today.isoformat():
                keep[c["key"]] = today.isoformat()
                events.append(("claim-stale", f"CLAIM STALE: {claims.describe(c)} (line {c['line']}) is past its "
                                              f"review-by date {c['review_by'].isoformat()}. It is still enforced: "
                                              "its owner should extend it or remove it."))
    state["stale"] = keep
    _write(sp, state)
    return st, events


# ------------------------------------------------------------------------- hold records

def holds_dir(state_dir):
    return os.path.join(state_dir, "claim-holds")


def hold_path(state_dir, hid):
    return os.path.join(holds_dir(state_dir), hid.replace(":", "_") + ".json")


def save_hold(state_dir, rec):
    _write(hold_path(state_dir, rec["id"]), rec)


def load_holds(state_dir):
    out = {}
    try:
        names = sorted(os.listdir(holds_dir(state_dir)))
    except OSError:
        return out
    for n in names:
        if n.endswith(".json"):
            o = _read(os.path.join(holds_dir(state_dir), n), None)
            if isinstance(o, dict) and isinstance(o.get("id"), str) and claims.HOLD_ID.match(o["id"]):
                out[o["id"]] = o
    return out


def drop_hold(state_dir, hid):
    try:
        os.unlink(hold_path(state_dir, hid))
    except OSError:
        pass


def marker_path(state_dir, tid):
    return os.path.join(state_dir, "runs", tid + ".claim-hold.json")


def take_marker(state_dir, tid):
    """The push guard's CLAIM HOLD record for run `tid` (removed here), or None."""
    p = marker_path(state_dir, tid)
    o = _read(p, None)
    try:
        os.unlink(p)
    except OSError:
        pass
    return o if isinstance(o, dict) and (o.get("claims") or o.get("prs")) else None


def released_path(state_dir):
    return os.path.join(state_dir, "claim-released.json")


def mark_released(state_dir, hid, how, now=None):
    """The owner's 👍 released hold `hid`: its next run skips the claim checks (start and push)."""
    now = time.time() if now is None else now
    d = _read(released_path(state_dir), {})
    d = {k: v for k, v in (d if isinstance(d, dict) else {}).items()        # kept 14 days
         if isinstance(v, dict) and now - float(v.get("at") or 0) < 14 * 86400}
    d[hid] = {"at": now, "how": how}
    _write(released_path(state_dir), d)


def is_released(state_dir, hid):
    d = _read(released_path(state_dir), {})
    return isinstance(d, dict) and hid in d


def forget_released(state_dir, hid):
    d = _read(released_path(state_dir), {})
    if isinstance(d, dict) and d.pop(hid, None) is not None:
        _write(released_path(state_dir), d)


def new_hold(hid, where, marker, job=None, resume=None, part=None):
    """A hold record. where: "push" (the guard's marker) or "start" (the dispatcher's start check)."""
    return {"id": hid, "where": where, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "repo": marker.get("repo"), "branch": marker.get("branch"), "claims": marker.get("claims") or [],
            "prs": marker.get("prs") or [], "job": job, "resume": resume, "part": part}


def release_reason(rec, st, pr_state):
    """Why hold `rec` ends now, or None. `st`: this pass's claims.load() result (None or an error: no
    automatic release, since nothing is known); pr_state(repo, n) -> "OPEN"/"MERGED"/"CLOSED"/"" (unknown)."""
    if rec.get("claims") and (st is None or st.get("error")):
        return None
    live = {c["key"]: c for c in (st or {}).get("claims") or []}
    why = []
    for c in rec.get("claims") or []:
        if c.get("key") not in live:
            why.append(f"the claim by {c.get('owner')} ({c.get('landing')}) was removed")
        elif c.get("landing_pr") and pr_state(rec.get("repo"), c["landing_pr"]) == "MERGED":
            why.append(f"its landing PR #{c['landing_pr']} merged")
        else:
            return None
    for p in rec.get("prs") or []:
        s = pr_state(rec.get("repo"), p.get("number"))
        if s in ("MERGED", "CLOSED"):
            why.append(f"PR #{p.get('number')} is {s.lower()}")
        else:
            return None
    return "; ".join(why) or None


# ------------------------------------------------------------------------- texts

def hold_text(rec, who):
    """The CLAIM HOLD notice (event and task notice). `who`: "task T..." or "backlog B... part n"."""
    hid = rec["id"]
    what = "; ".join([f"{', '.join(c.get('files', [])[:5])} claimed by {c.get('owner')} (landing {c.get('landing')})"
                      for c in rec.get("claims") or []]
                     + [f"{', '.join(p.get('files', [])[:5])} also changed by open PR #{p.get('number')} "
                        f"({p.get('author') or 'unknown author'})" for p in rec.get("prs") or []])
    when = ("was stopped before pushing" if rec.get("where") == "push" else "is held before it starts")
    ends = []
    if rec.get("claims"):
        ends.append("the claim is removed or its landing PR merges")
    if rec.get("prs"):
        ends.append("that PR is merged or closed")
    return (f"CLAIM HOLD {hid}: {who} on {rec.get('repo')}" + (f" (branch {rec['branch']})" if rec.get("branch") else "")
            + f" {when}: its changes touch {what}. Its approval"
            + (" and its worktree are" if rec.get("where") == "push" else " is") + " kept. It goes on by itself when "
            + " and ".join(ends) + ". To let it go on now, the owner 👍s this message (the agent then runs "
            f"`task.py claims release {hid} --approved-msg <ts of this DM>`); to drop it: "
            + (f"`task.py backlog cancel {hid.split(':')[0]}`" if ":" in hid else f"`task.py cancel {hid}`") + ".")


def release_note(hid, how):
    return (f"[dispatcher] This run resumes {hid}, which a claim held ({how}). Its worktree is kept as it was: "
            "check git status and git log first, then continue from where it stopped and push.")


def approved_release(text, hid):
    """True when an approved DM's text is the CLAIM HOLD notice for exactly `hid`."""
    return bool(re.search(r"(^|\W)CLAIM HOLD " + re.escape(hid) + r"(?![\w-]|:[0-9])", text or ""))


def stale_order(auth_ts_ms, hours, now=None):
    """C3: the order was approved more than `hours` ago (auth_ts in ms; unknown -> False). hours 0 = off."""
    if not hours or not isinstance(auth_ts_ms, (int, float)) or isinstance(auth_ts_ms, bool):
        return False
    return ((time.time() if now is None else now) - auth_ts_ms / 1000.0) > hours * 3600
