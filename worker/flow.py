"""Flow rules for the dispatcher (2026-11-29 workflow comparison, recommendations 1 and 3). Pure helpers;
worker/dispatch.py does the GitHub reads and the scheduling.

- Held work: a part waits on a PR (--after-pr, --base-pr, a stacked previous part) or on the WIP cap.
  A dependency closed unmerged ends the wait at once (DEPENDENCY CLOSED). At registration the
  dispatcher warns (HELD-RISK) about a dependency that cannot merge on its own: another side's open PR,
  or our own PR with no clearance path. It never refuses on that: The owner decides.
- WIP cap (worker.wip_cap, default 5, 0 = off): no new part that would open a NEW worker/ PR in a repo
  that already has `cap` open worker/ PRs by the worker. Passes on existing PRs are never held.
- Stacking: in a repo with a worker.merge_clearance rule, a new part stacks only on a PR that is merged
  or cleared at its current head (or exempt: a --no-seam merge order for it). Elsewhere every PR is exempt.
- The meter: idle time (no worker run active) and the part of it with approved work held, per blocking
  PR, in <state dir>/flow.json; status.json carries today's totals; the DAILY DIGEST gets one FLOW line.
"""
import time
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))   # scripts/branchprefix.py
import branchprefix  # noqa: E402

WIP_CAP = 5                        # worker.wip_cap default
WIP_POLL = 120.0                   # the open worker/ PR count of a repo is re-read at most this often
METER_MAX_GAP = 600.0              # a longer gap between passes (dispatcher down, a long nap) is not counted
WIP_KEY = "WIP cap "               # blocking key for a part held by the WIP cap: "WIP cap <repo>"


def day(t):
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def opens_new_pr(task):
    """Whether starting `task` may open a NEW pull request: a new branch (no --pr, no --branch), not a
    pass, merge, multi-PR or segment order. Rework, review, merge, restack and CI passes never are."""
    if not isinstance(task, dict):
        return False
    if any(task.get(k) is True for k in ("review_pass", "merge_pass", "restack_pass", "merge")):
        return False
    return not (task.get("pr") or task.get("branch") or task.get("prs") or "segment" in task)


def open_wk_heads(listing, login):
    """The head branches of the open worker/ PRs in a `gh pr list --json number,headRefName,author` answer
    opened by the worker's account `login`."""
    out = set()
    for p in listing if isinstance(listing, list) else []:
        if not isinstance(p, dict):
            continue
        head = str(p.get("headRefName") or "")
        author = str(((p.get("author") or {}) if isinstance(p.get("author"), dict) else {}).get("login") or "")
        if head.startswith(branchprefix.current()) and login and author.lower() == login.lower():
            out.add(head)
    return out


def wip_count(heads, running):
    """Open worker/ PRs plus running new-PR tasks whose branch has no open PR yet (it will open one)."""
    return len(heads) + sum(1 for b in running if b and b not in heads)


def wip_text(repo, n, cap, who):
    return f"WIP CAP: {n}/{cap} open {branchprefix.current()} PRs in {repo}; {who} waits"


def closed_text(who, repo, n, note=""):
    return (f"DEPENDENCY CLOSED: {who} waited on {repo}#{n}, closed unmerged; it will not start." + (" " + note if note else "")
            + " DM the owner")


def dep_risk(n, view, *, ours_why, on_merge_repos, rule, cleared, exempt):
    """Why depending on PR n may hold the worker, or None. `view`: gh pr view (state, headRefName, author);
    `ours_why`: merging.ours() (None when it is the worker's own worker/ PR); `cleared`: (ok, how) of the
    clearance rule at its head, or None when not read. Order of the checks: closed, merged, not ours,
    no merge path, no clearance path."""
    if view is None:
        return f"#{n} could not be read, so its merge path is unknown"
    st = str(view.get("state") or "").upper()
    if st == "MERGED":
        return None
    if st == "CLOSED":
        return f"#{n} is closed unmerged: the part can never start (it fails as DEPENDENCY CLOSED)"
    if ours_why:
        return f"#{n} is not ours and not merged ({ours_why}): it merges only when its owner merges it"
    if not on_merge_repos:
        return f"#{n} is ours, but its repo is not on worker.merge_repos: it merges only on a human merge press"
    if rule and not exempt:
        if cleared is None:
            return f"#{n} is ours; its clearance could not be read"
        if not cleared[0]:
            return f"#{n} is ours with no clearance path yet ({cleared[1]})"
    return None


def risk_text(who, risks):
    return (f"HELD-RISK: {who} depends on " + "; ".join(risks) + ". It may hold the worker until then: plan an "
            "independent lane as filler, or re-plan. Nothing was refused; the owner decides")


# ---------------------------------------------------------------- the meter

def _bucket():
    return {"idle_s": 0.0, "held_idle_s": 0.0, "blocking": {}}


def _add(bk, dt, idle, on):
    if not idle:
        return
    bk["idle_s"] = round(bk.get("idle_s", 0.0) + dt, 1)
    if on:
        bk["held_idle_s"] = round(bk.get("held_idle_s", 0.0) + dt, 1)
        bl = bk.setdefault("blocking", {})
        for k in sorted(set(on)):
            bl[k] = round(bl.get(k, 0.0) + dt, 1)


def tick(state, now, idle, on):
    """Account the time since the last tick to what was observed then (idle, and held on `on`), then record
    this observation. `state` is changed in place and returned."""
    st = state if isinstance(state, dict) else {}
    last, obs = st.get("last"), st.get("obs") or {}
    today = day(now)
    if st.get("day") != today:
        st["day"], st["today"] = today, _bucket()
    st.setdefault("today", _bucket())
    st.setdefault("since_digest", _bucket())
    if isinstance(last, (int, float)) and 0 < now - last <= METER_MAX_GAP:
        dt = now - last
        for bk in (st["today"], st["since_digest"]):
            _add(bk, dt, bool(obs.get("idle")), obs.get("on") or [])
    if idle and not obs.get("idle"):
        st["idle_since"] = now
    elif not idle:
        st["idle_since"] = None
    held = bool(idle and on)
    if held and not st.get("held_since"):
        st["held_since"] = now
    elif not held:
        st["held_since"] = None
    st["last"], st["obs"] = now, {"idle": bool(idle), "on": sorted(set(on or []))}
    return st


def hours(s):
    return f"{float(s or 0) / 3600:.1f} h"


def status(state, now):
    """The heartbeat's `flow` block."""
    st = state if isinstance(state, dict) else {}
    td = st.get("today") if st.get("day") == day(now) else _bucket()
    td = td or _bucket()
    obs = st.get("obs") or {}
    return {"day": day(now), "idle_s_today": td.get("idle_s", 0.0), "held_idle_s_today": td.get("held_idle_s", 0.0),
            "blocking_today": dict(sorted((td.get("blocking") or {}).items(), key=lambda kv: -kv[1])[:10]),
            "idle_since": iso(st["idle_since"]) if st.get("idle_since") else None,
            "held_since": iso(st["held_since"]) if st.get("held_since") else None,
            "held_on": list(obs.get("on") or []) if obs.get("idle") else []}


def digest_line(state):
    """FLOW line for the DAILY DIGEST (since the last one); the caller resets since_digest after."""
    bk = (state or {}).get("since_digest") or _bucket()
    top = sorted((bk.get("blocking") or {}).items(), key=lambda kv: -kv[1])[:6]
    return (f"FLOW: worker idle {hours(bk.get('idle_s'))}, of which {hours(bk.get('held_idle_s'))} with approved "
            "work held" + (" (behind " + ", ".join(f"{k} {hours(v)}" for k, v in top) + ")" if top else "") + ".")


def reset_digest(state):
    if isinstance(state, dict):
        state["since_digest"] = _bucket()
    return state
