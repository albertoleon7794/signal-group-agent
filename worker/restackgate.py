"""Hotfix 1130, bug 1: when an upkeep restack (or a moved-base merge pass) may happen. Pure helpers.

Stacked-ness is decided live, on each poll and again when the pass starts, from GitHub's current base of
the PR, never from what the PR was when its grant or task was made. A PR is stacked only while its base
is the head branch of another OPEN pull request. A PR whose current base is a protected base (the repo's
GitHub default branch, worker.default_base, origin/HEAD's branch, main or master) is never restacked,
rebased or force-pushed by the upkeep: the 2026-11-30 20:56Z incident restacked example-wallet PRs based
directly on feat/example-base (worker.default_base) because the upkeep compared the base only with
GitHub's default branch (main). A restack also never runs over a live CLEARED review at the PR's head,
because the rebase and force-push would void that clearance: it is refused and reported instead.
"""

ALWAYS_PROTECTED = ("main", "master")


def protected_bases(*names):
    """The set of base branch names a PR may sit on without being stacked: the given names (GitHub's
    default branch, worker.default_base, origin/HEAD's branch; None or '' ignored) plus main and master."""
    return {str(n) for n in names if n} | set(ALWAYS_PROTECTED)


def blocked(base, protected, lower_open, cleared_at_head=None):
    """None when an upkeep restack (or moved-base merge pass) may go ahead for a PR whose current base is
    `base`; else the reason it may not, for upkeep-restack-skipped and the report.
      protected: protected_bases(...);
      lower_open: whether `base` is the head branch of another open pull request right now (None: not
                  looked up yet, which counts as no);
      cleared_at_head: the login (or any truthy note) of a live CLEARED review at the PR's current head."""
    base = str(base or "")
    if not base:
        return "its base could not be read"
    if base in protected:
        return (f"its current base {base} is a default base ({', '.join(sorted(protected))}), not a lower PR in "
                "a stack: never restacked, rebased or force-pushed by the upkeep")
    if not lower_open:
        return f"its current base {base} is not the head branch of an open pull request, so it is not stacked now"
    if cleared_at_head:
        return (f"a live CLEARED review ({cleared_at_head}) names its current head, and a restack would change the "
                "head and void it: refused, reported instead")
    return None
