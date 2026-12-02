"""The seam tier on the host (plan A-66; scripts/seamtier.py has the rules). Report only: nothing here labels,
posts, holds or blocks. Used by the dispatcher for

  - task.py tier --pr N (a status request with "tier": true): the PR's head and base fetched, the tier
    computed with the PR's labels (H1 floor), the other side's open PRs (L1) and the base chain (B1);
  - the "seam tier" line of a finished task's result, when worker.seam_tier is enabled for its repo, with the
    seam lines of the same backlog's other parts in the last 24 hours (C1) and the part record updated.

The other side's open PRs are every open PR whose author is neither the worker's login nor worker.owner_login.
An unreadable list is a note (L1 not checked), never F1 (A-plan-7)."""
import json, os, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))
import seamtier  # noqa: E402

C1_HOURS = 24
LIVE_LIMIT = 100


def spec(w):
    """The seamtier spec from worker.seam_tier: relative files stay paths (read from the repo at the merge
    base); absolute ones are read here, on the host, and passed parsed (the worker cannot read host files)."""
    st = (w or {}).get("seam_tier") or {}
    out = {"side": st.get("side") or "ours"}
    for what, key in (("areas", "areas_file"), ("register", "register_file")):
        p = st.get(key)
        if p and os.path.isabs(p):
            try:
                with open(p, encoding="utf-8") as fh:
                    out[what] = seamtier.load_yaml(fh.read(1_000_000))
            except OSError:
                out[key] = p                          # seamtier notes it as missing
            except seamtier.Problem as e:
                raise seamtier.Problem(f"{what} file {p}: {e}")
        elif p:
            out[key] = p
    return out


def live_prs(gh_run, token, up, ours):
    """[{number, files}] of the other side's open PRs, or None when they cannot be read."""
    code, out = gh_run(token, "pr", "list", "--repo", up, "--state", "open", "--limit", str(LIVE_LIMIT),
                       "--json", "number,author,files")
    try:
        prs = json.loads(out) if code == 0 else None
    except ValueError:
        prs = None
    if not isinstance(prs, list):
        return None
    mine = {str(x).lower() for x in ours if x}
    res = []
    for p in prs:
        if not isinstance(p, dict) or str((p.get("author") or {}).get("login") or "").lower() in mine:
            continue
        res.append({"number": p.get("number"), "files": [f.get("path") for f in p.get("files") or []
                                                        if isinstance(f, dict) and f.get("path")]})
    return res


def prior_lines(backlog, index, now=None):
    """C1: the seam lines recorded on the backlog's other parts that finished in the last 24 hours."""
    now = time.time() if now is None else now
    total = 0
    for i, p in enumerate((backlog or {}).get("parts") or []):
        t = p.get("seam_tier") if i != index else None
        if isinstance(t, dict) and now - float(t.get("at") or 0) <= C1_HOURS * 3600:
            total += int(t.get("seam_lines") or 0)
    return total


def short(r, n=3):
    """The summary line plus the first reasons, for a result head line."""
    rs = seamtier.reasons(r, per_rule=1)
    return seamtier.summary(r) + (": " + "; ".join(rs[:n]) + (f"; +{len(rs) - n} more" if len(rs) > n else "")
                                  if rs else "") + " (report only)"


def answer_pr(gh_run, git, token, up, pr, repo_dir, w, login, trunk, git_pre=()):
    """The text for task.py tier --pr N. `git(main, *args, token=)` is the dispatcher's git."""
    code, out = gh_run(token, "pr", "view", str(pr), "--repo", up, "--json", "headRefOid,baseRefName,labels,state")
    try:
        view = json.loads(out) if code == 0 else None
    except ValueError:
        view = None
    if not isinstance(view, dict) or not view.get("headRefOid"):
        return f"unavailable: gh pr view {pr} failed: {out.strip()[:300]}\n"
    base, head = view.get("baseRefName") or trunk, view["headRefOid"]
    refs = [f"+refs/pull/{pr}/head:refs/remotes/origin/pr/{pr}", f"+refs/heads/{base}:refs/remotes/origin/{base}"]
    if trunk and trunk != base:
        refs.append(f"+refs/heads/{trunk}:refs/remotes/origin/{trunk}")
    try:
        git(repo_dir, "fetch", "--no-tags", "--quiet", "origin", *refs, token=token)
    except Exception as e:
        return f"unavailable: could not fetch PR #{pr} and its base: {str(e)[:300]}\n"
    sp = spec_or_f1(w)
    live = live_prs(gh_run, token, up, [login, (w or {}).get("owner_login")])
    labels = [x.get("name") for x in view.get("labels") or [] if isinstance(x, dict)]
    r = seamtier.compute(repo_dir, f"origin/{base}", head, live=live, labels=labels,
                         trunk=f"origin/{trunk}" if trunk else None, spec=sp, git_pre=git_pre)
    return (f"seam tier of {up}#{pr} (state {view.get('state')}, base {base}; report only, A-66)\n"
            + seamtier.text(r) + "\n")


def after_run(repo_dir, branch, base_ref, w, live, prior, trunk_ref=None, git_pre=()):
    """The result dict for a finished task's branch against its base, or None when the branch is gone."""
    return seamtier.compute(repo_dir, base_ref, branch, live=live, prior_lines=prior, trunk=trunk_ref,
                            spec=spec_or_f1(w), git_pre=git_pre)


def spec_or_f1(w):
    try:
        return spec(w)
    except seamtier.Problem:
        return {"areas": {"areas": "unreadable"}}     # parse_areas raises, so the computation reports F1
