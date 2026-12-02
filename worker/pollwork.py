"""Pure helpers for the upkeep poll and the GitHub-side guards (harness round 1130, batch B4).

- poll_order(): the order the poll reads live grants in. Least recently read first (never read first of
  all), then by key, so with N live grants and `limit` reads per poll every grant is read within
  ceil(N / limit) polls in which it is not busy (N1: the poll used to read only the first `limit` by key,
  and grants of merged PRs never ended, so later PRs were never read).
- diff_jump(): G9, a PR whose changed-file count grows more than DIFF_JUMP_FACTOR times between two
  polls (and to at least DIFF_JUMP_MIN files).
- base_drift(): G1/G2, a PR's base changed between two polls without a change the dispatcher made or
  an order asked for.
- base_allowed(): G3/G4, the bases a restack pass may rebase onto and an enqueue may target: the
  repo's default base (worker.default_base, else origin/HEAD's branch) or a worker branch (the configured branch prefix).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))   # scripts/branchprefix.py
import branchprefix  # noqa: E402

DIFF_JUMP_FACTOR = 10
DIFF_JUMP_MIN = 50


def poll_order(live, prs, key):
    """`live` (grant dicts) sorted least recently polled first: prs[key(g)]["polled"] (epoch seconds; absent
    = never) ascending, then by key. The caller reads in this order and stops after its per-poll limit,
    counting only the grants it actually read, and stamps "polled" on each one it read."""
    def k(g):
        ps = prs.get(key(g))
        return (float(ps.get("polled") or 0) if isinstance(ps, dict) else 0.0, key(g))
    return sorted(live, key=k)


def diff_jump(old, new):
    """True when the changed-file count jumped from `old` to `new` (both ints, old > 0)."""
    try:
        old, new = int(old), int(new)
    except (TypeError, ValueError):
        return False
    return old > 0 and new >= DIFF_JUMP_MIN and new > DIFF_JUMP_FACTOR * old


def base_drift(seen, base, expected):
    """None when PR's base `base` is what the poll saw last (`seen`; None = first read) or a change the
    dispatcher expects (`expected`: the base it set, or an order with --retarget asked for); else the old
    base, for a BASE DRIFT alarm."""
    if not seen or not base or seen == base or (expected and expected == base):
        return None
    return seen


def base_allowed(base, default):
    """True when `base` is the repo's default base `default` or a worker/ branch. With no default known the
    check fails open (True), as before this guard."""
    base = str(base or "")
    if base.startswith(branchprefix.current()):
        return True
    return not default or base == default
