"""The follow-up grant for a single work order's PR (the agent's report item 10; the owner, 2026-11-30).

A backlog or track 👍 is also a standing SEGMENT approval (merging.new_segment(): 72 h, 20 actions): its own
PRs may be merged once green and CLEARED, marked ready and tip-merged with no new 👍 (task.py submit --segment
B... --pr N --merge | --ready | --tip-merge), each one a segment action in the daily digest, and "stop"
(task.py revoke-segment) ends it. A PR from a single work order had no such approval, so every follow-up needed
a new 👍.

From rule RULE on, a single work order's 👍 gives the same follow-up approval: when its task ends with an open
PR, the dispatcher records a segment record for the ORDER (kind "order", keyed by the 👍's timestamp, so every PR
of that one order shares one segment and its action cap) and links the PR's grant to it, exactly as a backlog
part's PR is linked (segment_link). Nothing else changes: the same segment_order() checks run, with the same caps,
window, digest and stop.

Only orders approved after this rule took effect (the time the dispatcher first ran it, recorded once in
<state dir>/grant-rules.json) get it; older orders keep their behaviour. Each record and grant carries
grant_rule = RULE, so a later rule can be told apart.

Covered: a standalone 👍-approved work order, and each PR of a multi-PR (--prs) order, whose sequence record
has no segment of its own. Not covered: review, merge and restack passes (they run under a PR grant, not an
order), backlog and track parts (they already have their backlog's segment), merge-only orders (no new PR), and
orders from the owner's own direct message with no 👍-approved text (no approval record)."""
import json, os, time

RULE = "single-order-1"
RULES_FILE = "grant-rules.json"
KIND = "order"
STATE = "segment"                  # never "active": backlog_start() only starts parts of active records


def rule_since(state_dir, now=None):
    """The epoch seconds RULE took effect: recorded the first time this is called (at dispatcher start), then
    read back. Never raises; when the file cannot be written the rule starts now (so it never reaches back)."""
    now = time.time() if now is None else now
    p = os.path.join(state_dir, RULES_FILE)
    try:
        with open(p, encoding="utf-8") as fh:
            st = json.load(fh)
        st = st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        st = {}
    rec = st.get(RULE)
    if isinstance(rec, dict) and isinstance(rec.get("since"), (int, float)):
        return float(rec["since"])
    st[RULE] = {"since": now, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
    try:
        os.makedirs(state_dir, mode=0o750, exist_ok=True)
        with open(os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640), "w", encoding="utf-8") as fh:
            json.dump(st, fh)
        os.replace(p + ".tmp", p)
    except OSError:
        pass
    return now


def eligible(task, approval, backlog_kind, since):
    """(True, None) when this task's new PR gets the single-order follow-up approval, else (False, why)."""
    if not isinstance(approval, dict) or not isinstance(approval.get("approval_ts"), (int, float)):
        return False, "no 👍-approved order"
    if task.get("segment") or any(task.get(k) for k in ("review_pass", "merge_pass", "restack_pass")):
        return False, "a pass or a segment action, not an order"
    if task.get("backlog") and backlog_kind != "sequence":
        return False, "a backlog or track part: it has its backlog's segment approval"
    if approval["approval_ts"] / 1000 < since:
        return False, f"approved before rule {RULE} took effect"
    return True, None


def find(backlogs, approval_ts):
    """The order's existing segment record (same 👍), or None."""
    for b in backlogs.values():
        if isinstance(b, dict) and b.get("kind") == KIND and b.get("order_key") == str(approval_ts):
            return b
    return None


def record(bid, task, approval, new_segment, max_actions, hours, now_iso):
    """The order's segment record. new_segment = merging.new_segment."""
    at = approval["approval_ts"] / 1000
    return {"id": bid, "kind": KIND, "state": STATE, "grant_rule": RULE, "order_key": str(approval["approval_ts"]),
            "from_task": task.get("id"), "approved_msg": task.get("approved_msg"), "wo": approval.get("wo"),
            "approval": {k: approval[k] for k in ("approval_ts", "kind", "how", "owner", "source") if k in approval},
            "registered_at": now_iso, "text": "", "parts": [],
            "segment": new_segment(at, max_actions, hours)}


def head_line(bid, seg, repo, n):
    """The result file's line naming the follow-up approval and how to use it."""
    return (f"single-order follow-up approval {bid} (rule {RULE}): until {seg.get('expires_at')}, at most "
            f"{seg.get('max_actions')} actions on this order's PRs with no new 👍: task.py submit --segment {bid} "
            f"--repo {repo} --pr {n} --merge | --ready | --tip-merge (merge once green and CLEARED). Stop: "
            f"task.py revoke-segment {bid}")
