"""Origin-aware state of a branch an earlier run left behind (batch B3: findings 12, 28, 28b, 29; RC2, RC3).

The dispatcher's checks before a task used to treat anything that differed from the remote head as the
earlier run's unpushed work: a local branch left at a head that a host-side rewrite replaced, a worktree
stopped mid-merge with only the base's content staged. These helpers answer "is anything of ours at risk"
against what the remotes already have. They take `run(*args, cwd=None, check=True)` (the dispatcher's
git(), bound to the main checkout) and have no other side effects than the ones named.
"""

MAX_LIST = 50


def unpushed(run, rev):
    """Commits on `rev` that no remote-tracking ref has (`git rev-list rev --not --remotes`), newest first,
    at most MAX_LIST. Fails closed: when git cannot answer, `rev` itself is returned as unpushed."""
    r = run("rev-list", "-n", str(MAX_LIST), rev, "--not", "--remotes", check=False)
    if r.returncode != 0:
        return [rev]
    return [s for s in r.stdout.split() if s]


def same_tree(run, a, b):
    """True when commits `a` and `b` have the same tree (a message-only or re-signing rewrite)."""
    trees = []
    for c in (a, b):
        r = run("rev-parse", "--verify", "--quiet", c + "^{tree}", check=False)
        trees.append(r.stdout.strip() if r.returncode == 0 else "")
    return bool(trees[0]) and trees[0] == trees[1]


def at_risk(run, local, head):
    """Whether the local branch tip `local` holds work the remote head `head` would lose: ([commits], why).
    Nothing is at risk when `local` is `head` or an ancestor of it, when every commit on it is already on
    some remote-tracking ref, or when its tree equals the head's (the head is a rewrite of the same content,
    such as the dispatcher's sign-off repair or a hand-fixed commit message). Otherwise the commits not on
    any remote are returned (the keep/ ref then backs them up)."""
    if local == head or run("merge-base", "--is-ancestor", local, head, check=False).returncode == 0:
        return [], "contained in the remote head"
    commits = unpushed(run, local)
    if not commits:
        return [], "every commit is already on a remote"
    if same_tree(run, local, head):
        return [], "same tree as the remote head (a rewrite of the same content)"
    return commits, f"{len(commits)}{'+' if len(commits) >= MAX_LIST else ''} commit(s) on no remote"


def merge_head(run, cwd):
    """The MERGE_HEAD sha of the worktree at `cwd` (a merge stopped part-way), or ""."""
    r = run("rev-parse", "--verify", "--quiet", "MERGE_HEAD^{commit}", cwd=cwd, check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def abort_merge_at_head(run, cwd, head):
    """A merge left in progress in the worktree at `cwd` whose HEAD is exactly the remote head `head`:
    `git merge --abort` there (decision D6's rule, applied host-side). Nothing of ours is lost: HEAD is on
    the remote, and the staged changes came from the merged branch. Returns (merge_head, None) when it was
    aborted, ("", None) when no merge is in progress, (merge_head, why) when it was left as it is (HEAD
    is not the remote head, or the abort failed); the caller then treats the worktree as before."""
    mh = merge_head(run, cwd)
    if not mh:
        return "", None
    r = run("rev-parse", "--verify", "--quiet", "HEAD^{commit}", cwd=cwd, check=False)
    here = r.stdout.strip() if r.returncode == 0 else ""
    if not head or here != head:
        return mh, f"HEAD {here[:12] or '?'} is not the remote head {head[:12] or '?'}"
    r = run("merge", "--abort", cwd=cwd, check=False)
    if r.returncode != 0:
        return mh, f"git merge --abort failed: {(r.stderr or r.stdout).strip()[:200]}"
    return mh, None
