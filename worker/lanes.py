"""Lane and area WIP caps (plan A-67). Pure: the dispatcher (lane_area_hold) reads the backlogs, the open worker/
PRs and the clearance state, and asks these rules whether a backlog part may start.

  Lane cap (worker.lane_wip_cap, default 2): at most this many open slices per lane. A slice is a backlog part
    (any backlog) in the same repo and lane (its parallel-map row, A-65) that is running, or done with its
    branch still an open worker/ PR.
  Area cap (worker.area_wait_cap, default 2): at most this many of our open T1/T2 PRs per area waiting on the
    other side, i.e. not cleared at their head. A part's tier is the computed one recorded after its run
    (worker.seam_tier, A-66), else the map's predicted one; unknown counts as T1. T0 never counts, and a part
    predicted T0 is never held by the area cap.

Only parts that would open a new PR are held, and only parts whose map row names a lane or an area: a part
without one has no cap (A-plan-10). 0 turns a cap off."""

LANE_CAP = 2
AREA_CAP = 2
LANE_KEY = "lane cap "             # blocking key: "lane cap <repo>:<lane>"
AREA_KEY = "area cap "             # blocking key: "area cap <repo>:<area>"


def row(p):
    """(lane, area) of a backlog part's parallel-map row, each None when absent."""
    m = p.get("map") if isinstance(p, dict) and isinstance(p.get("map"), dict) else {}
    return m.get("lane") or None, m.get("area") or None


def part_tier(p):
    """The tier that counts for the area cap: the computed one (seam_tier.tier "T0".."T2"), else the map's
    predicted one (0..2), else 1 (unknown counts as T1)."""
    st = p.get("seam_tier") if isinstance(p.get("seam_tier"), dict) else None
    if st and str(st.get("tier") or "")[1:] in ("0", "1", "2"):
        return int(str(st["tier"])[1:])
    m = p.get("map") if isinstance(p.get("map"), dict) else {}
    return m["tier"] if m.get("tier") in (0, 1, 2) else 1


def _parts(backlogs):
    for bid, b in sorted((backlogs or {}).items()):
        for i, p in enumerate((b or {}).get("parts") or []):
            if isinstance(p, dict):
                yield bid, i, p


def lane_open(backlogs, repo, lane, heads, skip=None):
    """The "bid:part" ids of the open slices in (repo, lane). `heads`: the open worker/ PR head branches."""
    out = []
    for bid, i, p in _parts(backlogs):
        if (bid, i) == skip or p.get("repo") != repo or row(p)[0] != lane or p.get("merge"):
            continue
        if p.get("state") == "running" or (p.get("state") == "done" and p.get("branch") in heads):
            out.append(f"{bid}:{p.get('n', i + 1)}")
    return out


def area_waiting(backlogs, repo, area, heads, cleared, skip=None):
    """The "bid:part" ids of our open T1/T2 PRs in (repo, area) not cleared at their head. `cleared(branch)`
    -> True, False, or None when unknown (counts as waiting)."""
    out = []
    for bid, i, p in _parts(backlogs):
        if (bid, i) == skip or p.get("repo") != repo or row(p)[1] != area or p.get("merge"):
            continue
        if p.get("state") != "done" or p.get("branch") not in heads or part_tier(p) < 1:
            continue
        if cleared(p["branch"]) is not True:
            out.append(f"{bid}:{p.get('n', i + 1)}")
    return out


def lane_text(repo, lane, ids, cap, who):
    return (f"LANE CAP: {len(ids)}/{cap} open slices in lane {lane} of {repo} ({', '.join(ids[:5])}); {who} waits "
            "until one merges or closes")


def area_text(repo, area, ids, cap, who):
    return (f"AREA CAP: {len(ids)}/{cap} of our open T1/T2 PRs in area {area} of {repo} wait on the other side "
            f"({', '.join(ids[:5])}); {who} waits until one is cleared, merges or closes")
