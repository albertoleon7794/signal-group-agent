"""Typed host fix-ups (harness 1130 B6, the agent's report item 7; decisions D1, D2, D15): the dispatcher's side.

The agent asks with `task.py fixup <verb> ...` (scripts/fixupspec.py: the verbs, their argument patterns and the
canonical line). The request lands in tasks/fixup-requests/<X id>.json; tick() reads it on the next pass, checks
it again, checks the authority, runs the one fixed action as dev, and answers in tasks/fixup-results/<id>.txt
with a FIX-UP event for the second watch. Requests older than MAX_AGE are dropped unanswered.

Authority (never free-form, never without one of these):
  - a 👍: the agent's DM that carries the canonical line, approved by the owner (approvedmsg.verify through the
    dispatcher's approved_message(), the same check as work orders, segment registration and claim releases);
    each 👍 is recorded in the dispatcher's ledger and used once, when its action has run (a refusal leaves it
    unused; every action is safe to repeat: a second run finds nothing to do);
  - for message-fix only: the PR's live standing grant (prwork.live_grant), which the repair spends one upkeep
    action of, as the poll's own sign-off upkeep does.

The actions reuse the dispatcher's guarded code (`D` is the dispatch module, passed in so this module adds no
import cycle and tests can stub it):
  - message-fix: signoff_inspect() + signoff_fix(): only our own worker/ PR, the same trees, re-signed, a push leased
    to the old head, once per head, then sync_local_branch() (B2's repair and B3's sync);
  - enqueue: a non-worker/ PR by worker.owner_login only, open, ready, green at exactly the given head, mergeable,
    on the repo's default base, title and body free of header-word lines, CLEARED where worker.merge_clearance
    has a rule, and a merge queue on its base: enqueuePullRequest pinned to that head (D2). Never a direct merge;
    the dispatcher does not watch the queue afterwards (GitHub notifies the PR's author);
  - merge-abort, stash-drop, scratch-prune: only in task T's own kept worktree (<work_dir>/.wk-worktrees/<repo>/<T>,
    registered with the repo, not a symlink, T finished and not running)."""
import json, os, re, sys, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))
import fixupspec  # noqa: E402
import branchprefix  # noqa: E402

MAX_AGE = 600                  # seconds: an older request is dropped (the agent asks again)
PRUNE_MAX = 1000               # files one scratch-prune removes at most
REQ_DIR, OUT_DIR = "fixup-requests", "fixup-results"


class Refused(Exception):
    pass


def tick(D, cfg, w, active):
    """Answer every pending fix-up request. Never raises (one bad request never stops the pass)."""
    qdir = os.path.join(D.TASKS, REQ_DIR)
    try:
        names = sorted(n for n in os.listdir(qdir) if n.endswith(".json"))
    except OSError:
        return 0
    done = 0
    for n in names:
        p, rid = os.path.join(qdir, n), n[:-5]
        try:
            o = json.loads(D.read_task_file(p).decode("utf-8"))
            age = time.time() - os.path.getmtime(p)
        except (D.Reject, ValueError, UnicodeDecodeError, OSError):
            o, age = None, 0
        try:
            os.remove(p)
        except OSError:
            pass
        if not fixupspec.FIXUP_ID.match(rid):
            continue
        if age > MAX_AGE:
            answer(D, rid, f"dropped: the request waited more than {MAX_AGE // 60} minutes; ask again\n")
            continue
        try:
            text = run_one(D, cfg, w, active, rid, o if isinstance(o, dict) else {})
        except Refused as e:
            text = f"refused: {e}\n"
        except Exception as e:                        # a fix-up must never stop the dispatcher
            D.log("fixup-error", id=rid, error=str(e)[:300])
            text = f"failed: {str(e)[:300]}\n"
        answer(D, rid, text)
        done += 1
    return done


def answer(D, rid, text):
    d = os.path.join(D.TASKS, OUT_DIR)
    os.makedirs(d, mode=0o750, exist_ok=True)
    with open(os.path.join(d, f".{rid}.tmp"), "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(os.path.join(d, f".{rid}.tmp"), os.path.join(d, rid + ".txt"))
    D.log("fixup-answered", id=rid, result=text.strip()[:300])


def run_one(D, cfg, w, active, rid, o):
    try:
        spec = fixupspec.validate(o)
    except ValueError as e:
        raise Refused(str(e))
    if spec["repo"] not in w["repos"]:
        raise Refused(f"repo {spec['repo']!r} is not in worker.repos")
    line = fixupspec.canonical(spec)
    how = authorize(D, cfg, w, rid, spec, o)
    spec["_by_grant"] = o.get("approved_msg") is None   # authorize() allowed the grant route only for message-fix
    D.log("fixup-start", id=rid, action=line, how=how)
    result = ACTIONS[spec["verb"]](D, w, active, rid, spec)
    if spec.get("_ledger"):                           # each 👍 is used once; a refusal above leaves it unused
        D.ledger_add(*spec["_ledger"])
    D.record_action({"order": f"fix-up {rid}", "repo": spec["repo"], "pr": spec.get("pr"),
                     "what": f"fix-up {spec['verb']}", "why": result[:200]})
    D.write_event("fixup", f"FIX-UP {spec['verb']} ({rid}, {how}): {result} DM the owner")
    return f"done: {line}\n{result}\n(authority: {how})\n"


def authorize(D, cfg, w, rid, spec, o):
    """How the action is authorised ("👍 on message <ts>" or "PR #N's standing grant"); raises Refused."""
    ts = o.get("approved_msg")
    if ts is not None:
        if isinstance(ts, bool) or not isinstance(ts, int):
            raise Refused("--approved-msg: the timestamp of your DM carrying the FIX-UP line")
        try:
            approval = D.approved_message(ts, cfg, w)
        except D.Reject as e:
            raise Refused(f"message {ts}: {e}")
        if not fixupspec.text_has(approval.get("text"), spec):
            raise Refused(f"message {ts} does not carry the line `{fixupspec.canonical(spec)}`: DM the owner that exact "
                          "line and ask for his 👍 on that message")
        spec["_ledger"] = (approval["approval_ts"], "fixup:" + rid, ts)   # recorded as used once the action ran
        return f"👍 on message {ts}"
    if o.get("grant") is True:
        if spec["verb"] not in fixupspec.GRANT_VERBS:
            raise Refused(f"{spec['verb']} runs only after the owner's 👍 (decision D1): --approved-msg <ts>")
        g, why = D.prwork.live_grant(D.prwork.load_grants(D.GRANTS), spec["repo"], spec["pr"])
        if not g:
            raise Refused(f"{why}: ask for a 👍 instead (--approved-msg)")
        return f"PR #{spec['pr']}'s standing grant"
    raise Refused("no authority: --approved-msg <ts of your DM with the FIX-UP line that the owner 👍'd>"
                  + (", or --grant (the PR's live standing grant)" if spec["verb"] in fixupspec.GRANT_VERBS else ""))


def _github(D, w, repo):
    if not w.get("allow_push"):
        raise Refused("worker.allow_push is off: no GitHub writes")
    token = D.gh_token()
    if not token:
        raise Refused("the worker has no GitHub token")
    path = D.repo_path(repo, w)
    slug = D.origin_slug(path)
    if not slug:
        raise Refused(f"{repo}'s origin is not on GitHub")
    return token, path, "/".join(slug)


# ------------------------------------------------------------------ the actions

def message_fix(D, w, active, rid, spec):
    repo, pr = spec["repo"], spec["pr"]
    token, path, up = _github(D, w, repo)
    try:
        ctx = D.signoff_inspect(path, token, up, pr)
    except (D.Reject, D.WorktreeError) as e:
        raise Refused(f"could not read PR #{pr}: {e}")
    if not D.signoff.failed(ctx["res"]):
        return (f"nothing to fix: {repo} PR #{pr} passes the message and sign-off check at {ctx['head'][:12]} "
                "(no push, no action used).")
    me = D.worker_login(token)
    try:
        new = D.signoff_fix(repo, ctx, me, f"fix-up {rid}")
    except D.SignoffRefused as e:
        raise Refused(("already refused at this head: " if e.repeat else "") + str(e)[:900])
    if spec.get("_by_grant"):                         # under the PR's grant: one upkeep action, as the poll's repair
        D.spend(repo, pr, "message fix (fix-up)")
    return (f"{repo} PR #{pr} repaired {ctx['head'][:12]} → {new[:12]}: same tree, re-signed and signed off, pushed "
            "with a lease on the old head; the local branch was synced.")


def enqueue(D, w, active, rid, spec):
    repo, pr, head = spec["repo"], spec["pr"], spec["head"]
    if repo not in (w.get("merge_repos") or []):
        raise Refused(f"{repo} is not on worker.merge_repos")
    owner = str(w.get("owner_login") or "").strip()
    if not owner:
        raise Refused("worker.owner_login is not set: owner-PR enqueue is disabled until the owner adds their GitHub "
                      "login to the worker config")
    token, path, up = _github(D, w, repo)
    try:
        view = D.gh_json(token, "pr", "view", str(pr), "--repo", up, "--json", D.merging.VIEW_FIELDS)
    except D.Reject as e:
        raise Refused(f"could not read PR #{pr}: {e}")
    author = str((view.get("author") or {}).get("login") or "")
    branch, base = str(view.get("headRefName") or ""), str(view.get("baseRefName") or "")
    if author.lower() != owner.lower():
        raise Refused(f"PR #{pr} was opened by {author or 'someone else'}, not {owner}: only {owner}'s own PRs (D2)")
    if branch.startswith(branchprefix.current()):
        raise Refused(f"PR #{pr} is a {branchprefix.current()} PR: those merge through a merge order (--pr {pr} --merge)")
    if view.get("isCrossRepository") and str((view.get("headRepositoryOwner") or {}).get("login") or "").lower() \
            != owner.lower():
        raise Refused(f"PR #{pr} comes from another account's fork")
    if str(view.get("state") or "").upper() != "OPEN":
        raise Refused(f"PR #{pr} is {str(view.get('state') or 'not open').lower()}")
    if view.get("headRefOid") != head:
        raise Refused(f"PR #{pr}'s head is {str(view.get('headRefOid'))[:12]}, not {head[:12]}: the 👍 was for that "
                      "exact sha; ask again for the new head")
    if view.get("isDraft"):
        raise Refused(f"PR #{pr} is a draft")
    cs, lines = D.merging.checks_state(view.get("statusCheckRollup"))
    if cs != "green":
        raise Refused(f"PR #{pr}'s checks are {cs} at {head[:12]} ({'; '.join(lines[:8])})")
    if str(view.get("mergeable") or "").upper() in ("CONFLICTING", "UNKNOWN") \
            or str(view.get("mergeStateStatus") or "").upper() in ("DIRTY", "UNKNOWN", "BLOCKED"):
        raise Refused(f"PR #{pr} cannot merge now ({view.get('mergeable')}, {view.get('mergeStateStatus')})")
    default = D.repo_default(w, repo, path)
    if not D.pollwork.base_allowed(base, default) or base.startswith(branchprefix.current()):
        raise Refused(f"PR #{pr}'s base is {base}, not {default or 'the default base'} (G4)")
    words = D.msgcheck.text_problems(str(view.get("title") or "")) + D.msgcheck.text_problems(str(view.get("body") or ""))
    if words:
        raise Refused(f"PR #{pr}'s title or body has {words[0]}, which gets the queue's squash commit signed wrongly")
    try:
        gate = D.pr_gate(token, up, pr, base)
    except D.Reject as e:
        raise Refused(f"could not read {base}'s merge queue: {e}")
    if not gate.get("has_queue"):
        raise Refused(f"{base} has no merge queue: a fix-up only enqueues, it never merges directly")
    if gate.get("in_queue"):
        return f"{repo} PR #{pr} is already in {base}'s merge queue (nothing done)."
    if gate.get("head") and gate["head"] != head:
        raise Refused(f"PR #{pr}'s head moved to {gate['head'][:12]}")
    cleared = D.clearance_check(w, repo, {}, gate, head, token, up)
    if not cleared[0]:
        raise Refused(f"not cleared ({repo} is on worker.merge_clearance): {cleared[1]}")
    if not gate.get("pr_id"):
        raise Refused("the pull request id could not be read")
    ok, entry = D.enqueue(token, gate["pr_id"], head)
    if not ok:
        raise Refused(f"enqueuePullRequest failed: {str(entry)[:300]}")
    return (f"{repo} PR #{pr} (by {owner}) enqueued into {base}'s merge queue at exactly {head[:12]} "
            f"(expectedHeadOid; entry {entry.get('state') or '?'}, position {entry.get('position') or '?'})"
            + (f"; clearance: {cleared[1]}" if cleared[1] else "") + ". The dispatcher does not watch it further.")


def kept_worktree(D, w, active, spec):
    """(main repo path, worktree path) of task T's kept worktree, or Refused."""
    repo, tid = spec["repo"], spec["task"]
    main = D.repo_path(repo, w)
    wt = os.path.normpath(D.worktree_path(repo, tid))
    if tid in active or any(os.path.normpath(str(a.get("worktree") or "")) == wt for a in active.values()):
        raise Refused(f"task {tid} is running: its worktree is not touched")
    if D.finished_status(tid) is None:
        raise Refused(f"task {tid} has not finished (a queued or unknown task has no kept worktree)")
    if not os.path.isdir(wt) or os.path.islink(wt) or os.path.realpath(wt) != wt:
        raise Refused(f"task {tid} has no kept worktree at {wt}")
    listed = {l[len("worktree "):] for l in D.git(main, "worktree", "list", "--porcelain").stdout.splitlines()
              if l.startswith("worktree ")}
    if wt not in {os.path.normpath(x) for x in listed}:
        raise Refused(f"{wt} is not a worktree of {repo}")
    return main, wt


def merge_abort(D, w, active, rid, spec):
    main, wt = kept_worktree(D, w, active, spec)
    r = D.git(main, "rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=wt, check=False)
    if r.returncode != 0:
        return f"nothing to abort: {wt} is not in the middle of a merge."
    mh = r.stdout.strip()
    D.git(main, "merge", "--abort", cwd=wt)
    if D.git(main, "rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=wt, check=False).returncode == 0:
        raise Refused(f"git merge --abort ran in {wt} but the merge is still in progress")
    head = D.git(main, "rev-parse", "HEAD", cwd=wt).stdout.strip()
    return f"aborted the merge of {mh[:12]} in {wt}; HEAD is {head[:12]} (the merge's staged changes are gone)."


STASH_SUBJECT = re.compile(r"^(?:WIP on|On) (.+?): ")


def stash_drop(D, w, active, rid, spec):
    main, wt = kept_worktree(D, w, active, spec)
    out = D.git(main, "stash", "list", "--format=%H%x1f%P%x1f%gd%x1f%gs", cwd=wt, check=False).stdout
    hit = None
    for line in out.splitlines():
        f = line.split("\x1f")
        if len(f) == 4 and f[0] == spec["stash"]:
            hit = f
            break
    if not hit:
        raise Refused(f"no stash entry {spec['stash'][:12]} in {spec['repo']}")
    m = STASH_SUBJECT.match(hit[3])
    on = m.group(1) if m else ""
    branch = D.git(main, "symbolic-ref", "-q", "--short", "HEAD", cwd=wt, check=False).stdout.strip()
    head = D.git(main, "rev-parse", "HEAD", cwd=wt).stdout.strip()
    ours = (on and on == branch and D.workercfg.valid_branch(on)) \
        or (on == "(no branch)" and (hit[1].split() or [""])[0] == head)
    if not ours:
        raise Refused(f"stash {spec['stash'][:12]} was made on {on or 'an unknown branch'}, not on task "
                      f"{spec['task']}'s worktree ({branch or 'detached at ' + head[:12]})")
    r = D.git(main, "stash", "drop", hit[2], cwd=wt)
    if spec["stash"] not in (r.stdout or ""):
        raise Refused(f"git stash drop {hit[2]} answered without naming {spec['stash'][:12]}: {r.stdout.strip()[:200]}")
    return f"dropped stash {hit[2]} ({spec['stash'][:12]}, made on {on}) in {spec['repo']}."


def scratch_prune(D, w, active, rid, spec):
    main, wt = kept_worktree(D, w, active, spec)
    rx = fixupspec.glob_rx(spec["glob"])
    cutoff = time.time() - spec["older_than_days"] * 86400
    out = D.git(main, "ls-files", "--others", "-z", cwd=wt).stdout
    real = os.path.realpath(wt) + os.sep
    removed, young = [], 0
    for rel in out.split("\0"):
        if not rel or not rx.match(rel):
            continue
        p = os.path.join(wt, rel)
        if not (os.path.realpath(os.path.dirname(p)) + os.sep).startswith(real):
            continue                                  # never through a symlinked directory
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if not (os.path.isfile(p) or os.path.islink(p)):
            continue
        if st.st_mtime > cutoff:
            young += 1
            continue
        if len(removed) >= PRUNE_MAX:
            break
        os.unlink(p)
        removed.append(rel)
    shown = ", ".join(removed[:20]) + (f" and {len(removed) - 20} more" if len(removed) > 20 else "")
    return (f"removed {len(removed)} untracked file(s) matching {spec['glob']} older than {spec['older_than_days']} "
            f"day(s) in {wt}" + (f": {shown}" if removed else "") + (f"; {young} newer one(s) kept" if young else "")
            + (f"; stopped at {PRUNE_MAX}" if len(removed) >= PRUNE_MAX else "") + ". Tracked files are never touched.")


ACTIONS = {"message-fix": message_fix, "enqueue": enqueue, "merge-abort": merge_abort, "stash-drop": stash_drop,
           "scratch-prune": scratch_prune}
