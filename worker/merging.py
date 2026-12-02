"""Host-side merging, merge trains, multi-PR orders, standing segment approvals and the default base
(harness decisions of 2026-11-28, items 1 to 4). Pure logic for the dispatcher (worker/dispatch.py),
which does the GitHub calls with the worker's token and keeps the state; nothing here runs gh, so all
of it is testable with plain data.

Merging (`--merge`) is never the worker's: the sandboxed worker's hook still blocks every merge. The
dispatcher merges on the host, with exactly `gh pr merge <N> --merge --match-head-commit <sha>` (plus
`--auto` when the base branch has a merge queue), and only when judge() says so:
  - the repo is on worker.merge_repos (default: none);
  - the PR is open, not a draft, its head a worker/ branch, its author the worker's own account, and its
    head repo origin or that account's fork (never anyone else's PR, so never the partner team's);
  - every check on the head commit is green (none pending, none failed, at least one ran): the head
    sha and its checks come from the same read, and --match-head-commit makes GitHub refuse the merge
    if the head moved after that read;
  - GitHub says it can merge (CLEAN or HAS_HOOKS), or the base has a merge queue (then the PR is
    ENQUEUED, see below). BLOCKED without a queue (a required review, a rule) is refused: protection is
    never bypassed (no --admin, ever). A conflict or an out-of-date branch asks for a tip merge.

Merge queues (local/enqueue, 2026-11-29). `gh pr merge --auto` on a queue branch only turns on auto-merge
(enablePullRequestAutoMerge): GitHub adds the PR to the queue later, if and when it decides to, and that
request is not tied to the sha whose checks were read. So with a queue the dispatcher instead runs the
GraphQL mutation enqueuePullRequest(pullRequestId, expectedHeadOid=<the head sha the checks and the
clearance were read for>): GitHub enqueues exactly that commit or refuses (the head moved). The queue is
detected per base with repository.mergeQueue(branch:) in the same read as the PR's node id, its
isInMergeQueue / mergeQueueEntry and its reviews (GATE_QUERY). The entry is then polled (bounded) until
the PR is merged (MERGED), leaves the queue unmerged (DEQUEUED, seen on two reads in a row) or the wait
runs out.

Clearance (worker.merge_clearance): in a repo with a rule, a PR is merged or enqueued only with a formal
review by one of the rule's reviewers whose FIRST line is exactly "<verdict> at <40-hex sha>" (default
verdict CLEARED; "CLEARED brief at <sha>" clears a plan, never code, and never counts), where the sha is
the head or a commit with the head's tree, and with no later CHANGES / NOT CLEARED verdict (or
changes-requested review) from any of the rule's reviewers. An order whose approved text says --no-seam
waives the rule for its PRs (clearance()).
"""
import re, time
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))   # scripts/branchprefix.py
import branchprefix  # noqa: E402

GREEN = {"SUCCESS", "NEUTRAL", "SKIPPED"}
VIEW_FIELDS = ("number,state,isDraft,author,headRefName,headRefOid,baseRefName,isCrossRepository,"
               "headRepositoryOwner,headRepository,mergeable,mergeStateStatus,statusCheckRollup,autoMergeRequest,"
               "title,body")       # title, body: the header-word check before a merge or enqueue (B2, F31)
QUEUE_QUERY = ("query($owner: String!, $name: String!, $base: String!) { repository(owner: $owner, name: $name) "
               "{ mergeQueue(branch: $base) { id } } }")
GATE_QUERY = ("query($owner: String!, $name: String!, $number: Int!, $base: String!) { repository(owner: $owner, "
              "name: $name) { mergeQueue(branch: $base) { id } pullRequest(number: $number) { id headRefOid "
              "isInMergeQueue mergeQueueEntry { state position } commits(last: 1) { nodes { commit { oid tree "
              "{ oid } } } } reviews(last: 100) { nodes { author { login } body state submittedAt } } } } }")
TREE_QUERY = ("query($owner: String!, $name: String!, $oid: GitObjectID!) { repository(owner: $owner, name: $name) "
              "{ object(oid: $oid) { ... on Commit { oid tree { oid } } } } }")
ENQUEUE_MUTATION = ("mutation($id: ID!, $sha: GitObjectID!) { enqueuePullRequest(input: {pullRequestId: $id, "
                    "expectedHeadOid: $sha}) { mergeQueueEntry { id state position } } }")
QUEUE_WAIT = 6 * 3600.0           # an enqueued PR is watched this long; then the watch ends (it may still merge)
DEQUEUE_READS = 2                 # reads in a row that must see the PR out of the queue before DEQUEUED
TIP_MERGES_MAX = 2                # tip merges one PR may get in one train before the train stops
SEGMENT_MAX_ACTIONS = 20          # follow-up actions one segment approval covers (worker.segment_max_actions)
SEGMENT_HOURS = 72.0              # and for how long after the 👍 (worker.segment_hours)
DIGEST_SECONDS = 86400            # the segment digest: once a day

MERGE = "merge"                   # judge() verdicts
AUTO = "auto"
WAIT = "wait"
TIP = "tip-merge"
REFUSE = "refuse"
MERGED = "merged"
QUEUED = "queued"


def _check_key(c):
    if "context" in c or c.get("__typename") == "StatusContext":
        return ("status", str(c.get("context") or "?"))
    return ("run", str(c.get("workflowName") or ""), str(c.get("name") or "?"))


def _check_time(c):
    return str(c.get("completedAt") or c.get("startedAt") or c.get("createdAt") or "")


def latest_checks(rollup):
    """F15: statusCheckRollup with superseded runs dropped. Runs of one check (same workflow and name, or
    one status context) are grouped; when every entry of a group has a timestamp (completedAt, else
    startedAt or createdAt) only the newest stays, so an old failed run (a DCO check before the sign-off
    repair, say) no longer blocks once a newer run of the same check passed. A group with an entry
    without a timestamp is kept whole (as before: any failure there still blocks). Order is kept."""
    items = [c for c in (rollup if isinstance(rollup, list) else []) if isinstance(c, dict)]
    groups = {}
    for i, c in enumerate(items):
        groups.setdefault(_check_key(c), []).append(i)
    drop = set()
    for idx in groups.values():
        if len(idx) < 2 or not all(_check_time(items[i]) for i in idx):
            continue
        keep = max(idx, key=lambda i: (_check_time(items[i]), i))
        drop.update(i for i in idx if i != keep)
    return [c for i, c in enumerate(items) if i not in drop]


RUN_IN_URL = re.compile(r"/actions/runs/(\d{1,20})(?:/|$)")


def _run_id(c):
    m = RUN_IN_URL.search(str(c.get("detailsUrl") or c.get("link") or ""))
    return int(m.group(1)) if m else None


def superseded_cancel(c, rollup):
    """Whether check run `c` is CANCELLED and a newer run of the same workflow exists in `rollup` (the PR's
    current head): a concurrency group cancelling a superseded run. "Newer" is a higher Actions run id when
    both links carry one, else a later start, else a run that has not started or finished yet. A cancel with
    no newer run is not superseded (it still counts as failed)."""
    if not isinstance(c, dict) or "context" in c or c.get("__typename") == "StatusContext":
        return False
    if str(c.get("status") or "").upper() != "COMPLETED" or str(c.get("conclusion") or "").upper() != "CANCELLED":
        return False
    wf = str(c.get("workflowName") or "")
    if not wf:
        return False
    rid, start = _run_id(c), str(c.get("startedAt") or "")
    for o in rollup if isinstance(rollup, list) else []:
        if o is c or not isinstance(o, dict) or "context" in o or str(o.get("workflowName") or "") != wf:
            continue
        orid = _run_id(o)
        if rid is not None and orid is not None:
            if orid > rid:
                return True
            continue
        ostart = str(o.get("startedAt") or "")
        if (start and ostart > start) or (not ostart and str(o.get("status") or "").upper() != "COMPLETED"):
            return True
    return False


def checks_state(rollup):
    """('green' | 'pending' | 'failed' | 'none', [one line per check]) from statusCheckRollup: check runs
    (status, conclusion) and commit statuses (state), the newest run of each check only (latest_checks).
    A CANCELLED run superseded by a newer run of the same workflow (superseded_cancel) counts as pending,
    not failed; a cancel with no newer run still counts as failed (A-rerun-12)."""
    raw = [c for c in (rollup if isinstance(rollup, list) else []) if isinstance(c, dict)]
    items = latest_checks(raw)
    lines, kinds = [], set()
    for c in items:
        if not isinstance(c, dict):
            continue
        if "context" in c or c.get("__typename") == "StatusContext":
            name, st = str(c.get("context") or "?"), str(c.get("state") or "").upper()
            kind = "pass" if st == "SUCCESS" else "pending" if st in ("PENDING", "EXPECTED", "") else "fail"
            shown = st.lower() or "pending"
        else:
            name = str(c.get("name") or c.get("workflowName") or "?")
            status, concl = str(c.get("status") or "").upper(), str(c.get("conclusion") or "").upper()
            kind = ("pending" if status != "COMPLETED" else "pass" if concl in GREEN else "fail")
            shown = concl.lower() if status == "COMPLETED" else (status.lower() or "pending")
            if kind == "fail" and superseded_cancel(c, raw):
                kind, shown = "pending", "cancelled (superseded by a newer run)"
        kinds.add(kind)
        lines.append(f"{name}: {shown}")
    if not lines:
        return "none", []
    if "fail" in kinds:
        return "failed", lines
    if "pending" in kinds:
        return "pending", lines
    return "green", lines


def _login(o):
    return str((o or {}).get("login") or "") if isinstance(o, dict) else ""


def ours(view, login, upstream):
    """None when the PR is ours to merge (a worker/ head by the worker's account, from origin or that
    account's fork), else why not."""
    n = view.get("number")
    head = str(view.get("headRefName") or "")
    if not head.startswith(branchprefix.current()):
        return f"PR #{n}'s head branch {head[:80]!r} is not a {branchprefix.current()} branch: only the worker's own PRs are merged"
    author = _login(view.get("author"))
    if not login or author.lower() != login.lower():
        return (f"PR #{n} was opened by {author or 'someone else'}, not the worker's account "
                f"({login or 'unknown'}): never merged")
    owner = _login(view.get("headRepositoryOwner"))
    up_owner = (upstream or "/").split("/", 1)[0]
    if view.get("isCrossRepository"):
        if owner.lower() != login.lower():
            return f"PR #{n} comes from {owner}'s fork, not origin or {login}'s fork: never merged"
    elif owner and owner.lower() != up_owner.lower():
        return f"PR #{n}'s head repo owner {owner} is not {up_owner}: never merged"
    return None


def judge(view, *, repo, merge_repos, login, upstream, has_queue=False, in_queue=False):
    """(verdict, why, sha). Verdicts: MERGE, AUTO (enqueue into the base's merge queue), WAIT (checks pending or
    GitHub still working out mergeability: look again later), TIP (conflict or behind: a tip merge
    first), REFUSE, MERGED (already merged), QUEUED (auto-merge already on: wait for it)."""
    n = view.get("number")
    sha = str(view.get("headRefOid") or "")
    if repo not in (merge_repos or []):
        return REFUSE, f"{repo} is not on worker.merge_repos: the dispatcher merges only in allowlisted repos", sha
    state = str(view.get("state") or "").upper()
    if state == "MERGED":
        return MERGED, f"PR #{n} is already merged", sha
    if state != "OPEN":
        return REFUSE, f"PR #{n} is {state.lower() or 'not open'}", sha
    why = ours(view, login, upstream)
    if why:
        return REFUSE, why, sha
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        return REFUSE, f"PR #{n}'s head commit could not be read", sha
    if view.get("isDraft"):
        return REFUSE, f"PR #{n} is a draft: it must be marked ready first", sha
    cs, lines = checks_state(view.get("statusCheckRollup"))
    shown = "; ".join(lines[:12])
    if cs == "failed":
        return REFUSE, f"a check failed on {sha[:12]} ({shown})", sha
    if cs == "none":
        return WAIT, f"no checks have run on {sha[:12]} yet", sha
    if cs == "pending":
        return WAIT, f"checks still pending on {sha[:12]} ({shown})", sha
    if in_queue:
        return QUEUED, f"PR #{n} is in {view.get('baseRefName')}'s merge queue", sha
    if view.get("autoMergeRequest"):
        return QUEUED, f"auto-merge is already on for PR #{n}", sha
    mergeable = str(view.get("mergeable") or "").upper()
    ms = str(view.get("mergeStateStatus") or "").upper()
    if mergeable == "CONFLICTING" or ms == "DIRTY":
        return TIP, f"PR #{n} conflicts with its base {view.get('baseRefName')}", sha
    if ms == "BEHIND":
        return TIP, f"PR #{n} is behind its base {view.get('baseRefName')}", sha
    if mergeable == "UNKNOWN" or ms in ("UNKNOWN", ""):
        return WAIT, f"GitHub is still working out whether PR #{n} can merge", sha
    if has_queue:
        return AUTO, (f"every check is green on {sha[:12]} and {view.get('baseRefName')} has a merge queue: "
                      f"enqueued pinned to {sha[:12]}"), sha
    if ms in ("CLEAN", "HAS_HOOKS"):
        return MERGE, f"every check is green on {sha[:12]} ({shown})", sha
    if ms == "UNSTABLE":
        return WAIT, f"GitHub reports PR #{n} unstable although its checks read green", sha
    if ms == "BLOCKED":
        return REFUSE, (f"PR #{n} is blocked by {view.get('baseRefName')}'s protection (a required review or "
                        "rule): never bypassed"), sha
    return REFUSE, f"PR #{n} cannot be merged now ({ms.lower()})", sha


def gate_info(data):
    """The parts of a GATE_QUERY answer the dispatcher uses: has_queue, pr_id, head (oid), head_tree (None
    unless the last commit read is the head), in_queue, entry ({state, position} or None), reviews."""
    repo = ((data or {}).get("data") or {}).get("repository") or {}
    prd = repo.get("pullRequest") or {}
    head = str(prd.get("headRefOid") or "")
    nodes = ((prd.get("commits") or {}).get("nodes") or [])
    last = ((nodes[-1] or {}).get("commit") or {}) if nodes and isinstance(nodes[-1], dict) else {}
    tree = str((last.get("tree") or {}).get("oid") or "") if head and last.get("oid") == head else ""
    entry = prd.get("mergeQueueEntry") if isinstance(prd.get("mergeQueueEntry"), dict) else None
    revs = [r for r in ((prd.get("reviews") or {}).get("nodes") or []) if isinstance(r, dict)]
    return {"has_queue": bool((repo.get("mergeQueue") or {}).get("id")), "pr_id": str(prd.get("id") or ""),
            "head": head, "head_tree": tree or None, "in_queue": bool(prd.get("isInMergeQueue") or entry),
            "entry": entry, "reviews": revs}


_CHANGES = re.compile(r"^[\s*_#>]*(?:NOT\s+CLEARED|CHANGES)\b", re.I)


def review_verdict(review, verdict="CLEARED"):
    """('clear', sha) for a formal review (approved or commented) whose first non-blank line is exactly
    "<verdict> at <40 hex>"; ('changes', None) for a changes-requested review or a first line starting
    CHANGES or NOT CLEARED; (None, None) otherwise (a dismissed or pending review, "CLEARED brief at", a
    note)."""
    state = str(review.get("state") or "").upper()
    if state in ("DISMISSED", "PENDING"):
        return None, None
    first = next((l for l in str(review.get("body") or "").splitlines() if l.strip()), "")
    m = re.fullmatch(rf"\s*{re.escape(verdict)} at ([0-9a-f]{{40}})\s*", first)
    if m and state in ("APPROVED", "COMMENTED"):
        return "clear", m.group(1)
    if state == "CHANGES_REQUESTED" or _CHANGES.match(first):
        return "changes", None
    return None, None


def clearance(reviews, rule, head, head_tree, tree_of):
    """(True, how, None) when the clearance rule holds at `head`, else (False, why, kind) with kind
    'changes' (a later CHANGES verdict), 'stale' (cleared, but at a commit whose tree differs from the
    head's) or 'none' (no clearance from the rule's reviewers). tree_of(sha) gives a commit's tree oid, or
    None when it cannot be read (then it does not count as the same tree).

    Same tree: a clearance names the commit the reviewer read. A commit with the same tree has exactly
    the same files, so the PR merges exactly the content that was cleared; only the commit object differs
    (a sign-off trailer or a signature added after the review). Anything else needs a new review."""
    who = {x.lower() for x in (rule or {}).get("reviewers") or []}
    verdict = (rule or {}).get("verdict") or "CLEARED"
    if not who:
        return False, "the clearance rule names no reviewers", "none"
    mine = sorted((r for r in reviews or [] if _login(r.get("author")).lower() in who),
                  key=lambda r: str(r.get("submittedAt") or ""))
    last_changes, clears = None, []
    for r in mine:
        kind, sha = review_verdict(r, verdict)
        if kind == "changes":
            last_changes, clears = r, []         # a CHANGES verdict voids every clearance before it
        elif kind == "clear":
            clears.append((r, sha))
    if not clears:
        if last_changes is not None:
            return False, (f"{_login(last_changes.get('author'))}'s latest verdict "
                           f"({str(last_changes.get('submittedAt') or '?')}) asks for changes"), "changes"
        return False, (f"no formal review with a first line \"{verdict} at <sha>\" by "
                       + ", ".join(sorted(who)) + " (a brief clearance does not count)"), "none"
    stale = None
    for r, sha in reversed(clears):
        login = _login(r.get("author"))
        if sha == head:
            return True, f"{verdict} at {sha[:12]} by {login}", None
        ht = head_tree or tree_of(head)
        if ht and tree_of(sha) == ht:
            return True, f"{verdict} at {sha[:12]} by {login}, the same tree as the head {head[:12]}", None
        stale = stale or f"{login} cleared {sha[:12]}, but the head is now {head[:12]} with different content"
    return False, stale, "stale"


def signoff_line(ident):
    """'Signed-off-by: Name <email>' for an identity 'Name <email>', or '' when it is not one."""
    ident = (ident or "").strip()
    return f"Signed-off-by: {ident}" if re.fullmatch(r"[^<>\n]+ <[^<>\s]+@[^<>\s]+>", ident) else ""


def merge_body(pr, sha, ident):
    """The merge commit's body (gh pr merge --body): GitHub writes the merge commit, so the dispatcher gives
    it the worker's Signed-off-by: trailer (sign-off everywhere, 2026-11-29). A merge queue builds its own
    commits from the queue's settings and takes no body: those carry no trailer (see docs/OPERATING.md)."""
    line = signoff_line(ident)
    if not line:
        raise ValueError("no worker identity (git user.name and user.email) for the merge commit's Signed-off-by:")
    return f"Merge pull request #{int(pr)} at {sha[:12]} (host-side, approved order)\n\n{line}"


def merge_args(pr, upstream, sha, ident, auto=False):
    """The one merge command the dispatcher ever runs. Never --admin, never --rebase or --squash (a
    merge commit keeps every commit's signature and sign-off), and always --body with the worker's
    Signed-off-by: trailer (merge_body(); ValueError without an identity: the merge is then refused)."""
    args = ["pr", "merge", str(int(pr)), "--repo", upstream, "--merge", "--body", merge_body(pr, sha, ident),
            "--match-head-commit", sha]
    if auto:
        args.append("--auto")
    assert "--admin" not in args
    return args


def head_moved(out):
    """Whether gh's failure says the head moved since the read (--match-head-commit)."""
    return bool(re.search(r"head (branch )?(was )?modified|does not match|expected head|head sha", out or "", re.I))


# ------------------------------------------------------------------ orders naming PRs and bases

def prs_named(text, prs):
    """The PRs of `prs` that the text does not name (as #N, PR N or pull request N)."""
    t = text or ""
    return [n for n in prs if not re.search(rf"#{int(n)}(?!\d)", t)
            and not re.search(rf"\b(?:PRs?|pull requests?)\b[^.\n]{{0,80}}?(?<!\d){int(n)}(?!\d)", t, re.I)]


BRANCHY = re.compile(r"^(main|master|develop|development|dev|staging|trunk|"
                     r"(feat|feature|release|fix|hotfix|chore|docs|refactor)/[A-Za-z0-9._/-]+)$")
_BASE_OPT = re.compile(r"--base\s+`?([A-Za-z0-9][A-Za-z0-9._/-]*)`?")
_BASE_WORD = re.compile(r"\b(?:base(?:\s+branch)?|into|against|onto|targets?|targeting)\s*(?:is|=|:|of)?\s*"
                        r"(`?)([A-Za-z0-9][A-Za-z0-9._/-]*[A-Za-z0-9])(`?)", re.I)


def named_bases(text, repos=()):
    """The base branches an order's text names: `--base X`; and after base/into/against/onto/target, a
    backticked name or one that looks like a branch (main, develop, feat/..., release/...). A leading
    origin/ is dropped. Repo names are never taken for branches."""
    t = text or ""
    found = []
    for m in _BASE_OPT.finditer(t):
        found.append(m.group(1))
    for m in _BASE_WORD.finditer(t):
        tok, ticked = m.group(2), m.group(1) == "`" and m.group(3) == "`"
        if ticked or BRANCHY.match(tok.removeprefix("origin/")):
            found.append(tok)
    out = []
    for b in found:
        b = b.removeprefix("origin/").rstrip(".,;:")
        if b and b not in repos and not b.startswith(branchprefix.current()) and b not in out:
            out.append(b)
    return out


def base_mismatch(text, effective, repos=()):
    """Why an order for a new branch must be refused, or None: its text names a base that is not the
    one its options (or the repo's default base) set."""
    named = named_bases(text, repos)
    wrong = [b for b in named if b != effective]
    if not wrong:
        return None
    return (f"the order's text names base {', '.join(wrong)} but its options set "
            + (f"{effective}" if effective else "no base (and the repo has no default base)")
            + ": resend it with --base matching the text")


# ------------------------------------------------------------------------ segment approval

def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def new_segment(approved_at, max_actions=SEGMENT_MAX_ACTIONS, hours=SEGMENT_HOURS):
    """The standing approval a backlog or track's 👍 also gives: follow-up actions on the segment's own
    PRs (re-lands, tip merges, ready flips, review and restack passes, merging its green PRs), at most
    max_actions, until hours after the 👍."""
    return {"max_actions": int(max_actions), "hours": float(hours), "expires_at": iso(approved_at + hours * 3600),
            "actions": [], "prs": [], "revoked": None}


def segment_live(seg, now, parse_iso):
    """(True, None) while the segment approval covers another action, else (False, why)."""
    if not isinstance(seg, dict):
        return False, "this work order carries no segment approval"
    if seg.get("revoked"):
        return False, f"the segment approval was revoked at {seg['revoked']}"
    if parse_iso(seg.get("expires_at")) <= now:
        return False, f"the segment approval expired at {seg.get('expires_at')}"
    if len(seg.get("actions") or []) >= int(seg.get("max_actions") or 0):
        return False, f"the segment approval's {seg.get('max_actions')} actions are used up"
    return True, None


def segment_use(seg, what, now, repo=None, pr=None, task=None):
    seg.setdefault("actions", []).append({"at": iso(now), "what": what, "repo": repo, "pr": pr, "task": task})
    return len(seg["actions"]) >= int(seg.get("max_actions") or 0)       # True: that was the last one


def digest_text(entries, since, now):
    """The daily digest of host-side actions (segment actions, merges and merge refusals) since `since`."""
    lines = [f"DAILY DIGEST {iso(since)} to {iso(now)}: {len(entries)} action(s) under standing approvals."]
    by = {}
    for e in entries:
        by.setdefault(e.get("segment") or e.get("order") or "-", []).append(e)
    for k, es in sorted(by.items()):
        lines.append(f"{k}:")
        for e in es:
            lines.append(f"  {e.get('at')} {e.get('repo') or ''} " + (f"PR #{e['pr']} " if e.get("pr") else "")
                         + f"{e.get('what')}" + (f" - {e['why']}" if e.get("why") else ""))
    return "\n".join(lines)


# ----------------------------------------------------------------- our own PRs colliding (overlap)

OVERLAP_SHOW = 15                 # files listed per other PR or task in a warning


def overlaps(own, others):
    """[(label, pr, [files both touch])] for each other piece of active work (label, pr, files) whose
    files meet `own` (the paths this task's branch or PR touches)."""
    mine = {f for f in own or [] if isinstance(f, str)}
    out = []
    for label, pr, files in others or []:
        both = sorted(mine & {f for f in files or [] if isinstance(f, str)})
        if both:
            out.append((label, pr, both))
    return out


def overlap_text(found, what="this task"):
    """The warning for overlaps(): one line per other PR or task, with the shared files. '' when none."""
    if not found:
        return ""
    lines = [f"OVERLAP WARNING: {what} touches files that other active work of ours also changes; the PRs "
             "may conflict, so merge them one after the other (a tip merge or restack in between) or fold "
             "them together. Not refused."]
    for label, _pr, files in found:
        more = f" (+{len(files) - OVERLAP_SHOW} more)" if len(files) > OVERLAP_SHOW else ""
        lines.append(f"  - {label}: " + ", ".join(files[:OVERLAP_SHOW]) + more)
    return "\n".join(lines)
