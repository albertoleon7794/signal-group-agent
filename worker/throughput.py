"""Throughput rules for the dispatcher (harness round 1130, batch B5). Pure helpers; worker/dispatch.py
does the I/O and the scheduling.

- Host-only orders (finding 14): a queued order that only registers a sequence or acts under a segment
  approval (a --merge or --prs order, any --segment order) runs on the host and never takes a worker
  slot, so it is processed even while every slot is busy or the machine-load gate is waiting.
- QUEUE LOW (finding 5): exactly one task runs and nothing is queued or startable. One event per
  episode, after a grace period; the episode ends when that stops being true.
- Re-clear @mention (finding 4): a review or merge pass ends its PR comment with an @mention of the
  reviewer whose review it answers. The login comes from GitHub's review data, never from prose, and
  must look like a GitHub login.
- Estimate vs actual (finding 20): a backlog part may carry --est-min N; the dispatcher records when
  each part started and finished, and summarises estimate against actual per part kind.
"""
import calendar
import re
import time

QUEUE_LOW_GRACE = 120.0             # seconds the condition must hold before the event
LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
VERDICT = re.compile(r"^\s*(CLEARED|CHANGES)\b")


# ------------------------------------------------------------------ host-only orders

def host_only(t):
    """Whether queued task dict `t` (parsed JSON, not yet checked) is an order the dispatcher handles
    on the host without a worker slot: a --segment order, a --merge order or a --prs order (both only
    register a sequence; its parts start, or merge on the host, later). Anything else, or a malformed
    file, is not: process() checks it in the normal way."""
    if not isinstance(t, dict):
        return False
    if any(t.get(k) is True for k in ("review_pass", "merge_pass", "restack_pass")):
        return False
    return "segment" in t or t.get("merge") is True or "prs" in t


# ------------------------------------------------------------------ QUEUE LOW

def queue_low_step(st, running, startable, now, grace=QUEUE_LOW_GRACE):
    """One check. `st` is the persisted dict (changed in place); returns True when the event fires now.
    The condition: exactly one task running and nothing queued or startable."""
    low = running == 1 and not startable
    if not low:
        st.pop("low_since", None)
        st.pop("low_alarmed", None)
        return False
    if st.get("low_since") is None:
        st["low_since"] = now
    if st.get("low_alarmed") or now - float(st["low_since"]) < grace:
        return False
    st["low_alarmed"] = now
    return True


def queue_low_text(tid, since_iso):
    return (f"QUEUE LOW: only {tid} is running and nothing else is queued or startable (since {since_iso}). "
            "Line up the next approved work now (DM the owner any work order that is ready), so a slot is not "
            "left empty when it finishes")


# ------------------------------------------------------------------ re-clear @mention

def valid_login(s):
    return isinstance(s, str) and bool(LOGIN.match(s))


def answered_reviewers(items):
    """The logins a review pass answers, from review_items(): the authors of formal reviews first,
    else every commenter in the items; valid logins only, in first-seen order, at most 3."""
    def authors(kinds):
        out = []
        for it in items or []:
            if it.get("kind") in kinds:
                for c in it.get("comments") or []:
                    a = c.get("author")
                    if valid_login(a) and a not in out:
                        out.append(a)
        return out
    return (authors({"review"}) or authors({"thread", "comment"}))[:3]


def last_verdict_reviewer(pr_data, allowed, me=""):
    """The author of the newest formal review whose first line is a verdict (CLEARED or CHANGES), by a
    reviewer for whom allowed(login) is true and who is not the token's own account; or None."""
    me = (me or "").lower()
    best = None
    for r in ((pr_data or {}).get("reviews") or {}).get("nodes") or []:
        if not isinstance(r, dict):
            continue
        login = str(((r.get("author") or {}).get("login")) or "")
        first = next((ln for ln in str(r.get("body") or "").splitlines() if ln.strip()), "")
        if not valid_login(login) or login.lower() == me or not VERDICT.match(first):
            continue
        at = str(r.get("submittedAt") or "")
        if best is None or at >= best[0]:
            best = (at, login)
    if best and allowed(best[1]):
        return best[1]
    return None


def mention_rule(logins):
    """The sentence appended to a review or merge pass instruction; '' without a valid login."""
    logins = [x for x in logins or [] if valid_login(x)]
    if not logins:
        return ""
    at = " ".join("@" + x for x in logins)
    return (f" When you post the comment on the PR that says the work is done and asks for a re-clear, end it "
            f"with the line `{at}` (the reviewer whose review this pass answers), so they are notified. Mention "
            "no one else.")


# ------------------------------------------------------------------ estimate vs actual

def part_kind(p):
    """A part's kind for the estimate summary: merge, track, continue (an existing PR or branch) or new."""
    if p.get("merge"):
        return "merge"
    if p.get("track"):
        return "track"
    if p.get("pr") or p.get("branch"):
        return "continue"
    return "new"


def _epoch(s):
    try:
        return float(calendar.timegm(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, TypeError, OverflowError):
        return None


def actual_min(p):
    """Minutes from a part's start to its finish (a track's parts share their run's times), or None."""
    a, b = _epoch(p.get("started")), _epoch(p.get("finished"))
    if a is None or b is None or b < a:
        return None
    return (b - a) / 60


def part_note(p):
    """', est N min, took M min' for a part line ('' when neither is known)."""
    out = ""
    if isinstance(p.get("est_min"), int):
        out += f", est {p['est_min']} min"
    m = actual_min(p)
    if m is not None:
        out += f", took {m:.0f} min" + (" (the track's run)" if p.get("track") else "")
    return out


def est_stats(backlogs, since=None, until=None):
    """{kind: {"parts", "est", "actual"}} over finished parts that carry both an estimate and a start
    and finish time, finished in (since, until] when given. A track counts once per run: its estimate
    is the sum of its parts' estimates and its actual time is the run's."""
    out = {}
    for b in (backlogs or {}).values():
        if not isinstance(b, dict):
            continue
        parts = [p for p in b.get("parts") or [] if isinstance(p, dict)]
        runs, seen = [], set()
        for i, p in enumerate(parts):
            if i in seen:
                continue
            run = [i]
            if p.get("track"):
                j = i + 1
                while j < len(parts) and parts[j].get("track") == p["track"] and parts[j].get("task") == p.get("task"):
                    run.append(j)
                    j += 1
            seen.update(run)
            runs.append([parts[k] for k in run])
        for run in runs:
            ests = [p.get("est_min") for p in run]
            if not all(isinstance(e, int) for e in ests):
                continue
            m = actual_min(run[0])
            fin = _epoch(run[0].get("finished"))
            if m is None or (since is not None and fin <= since) or (until is not None and fin > until):
                continue
            k = part_kind(run[0])
            s = out.setdefault(k, {"parts": 0, "est": 0, "actual": 0.0})
            s["parts"] += 1
            s["est"] += sum(ests)
            s["actual"] += m
    return out


def est_line(stats):
    """One line: 'ESTIMATES: new 3 parts, est 90 min, took 140 min (x1.6); ...', or a note."""
    if not stats:
        return "ESTIMATES: no finished part with an --est-min estimate."
    bits = []
    for k in sorted(stats):
        s = stats[k]
        ratio = f" (x{s['actual'] / s['est']:.1f})" if s["est"] else ""
        bits.append(f"{k} {s['parts']} part(s), est {s['est']} min, took {s['actual']:.0f} min{ratio}")
    return "ESTIMATES (estimate vs actual, per part kind): " + "; ".join(bits) + "."
