"""Several PRs' status in one request (task.py status --prs 1233,1239,...; the agent's report item 18).

Back-to-back `task.py status --pr N` calls each wait for a dispatcher pass and hit the agent's 120 s tool
limit. A batch request names up to MAX_PRS PRs (each with its repo); the dispatcher answers all of them in one
file, within BUDGET seconds in all: each gh call gets at most the time that is left (and at most CALL_MAX), and
a PR the budget does not reach is listed as "not read (time budget)" so the agent can ask for it alone.

Each PR gets a compact answer: state, draft, mergeability, base and head, and its checks (the same lines as
task.py status --pr N, from prwork.status_text), without the reviews, threads and overlap lines, which cost more
GitHub reads (ask `task.py status --pr N` for those). Read-only: gh pr view and gh pr checks with the worker's
token. One batch per BATCH_EVERY seconds.

Pure apart from the injected gh_run(token, *args, timeout=...) and clock, so tests need no network."""
import json, time

MAX_PRS = 10
BUDGET = 75.0           # seconds for the whole batch (task.py waits 90 by default)
CALL_MAX = 30.0         # seconds for one gh call
CALL_MIN = 3.0          # below this much time left, no new call starts
BATCH_EVERY = 60        # seconds between two batch answers
RATE_KEY = "batch:prs"
VIEW_FIELDS = "number,state,isDraft,mergeable,reviewDecision,headRefName,headRefOid,baseRefName,statusCheckRollup,url"


def valid(req, repos, valid_pr):
    """[(repo, pr)] from a request's "prs" list ([{"repo", "pr"}]), or raises ValueError with the reason."""
    items = req.get("prs")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_PRS:
        raise ValueError(f"a batch names 1 to {MAX_PRS} PRs")
    out = []
    for it in items:
        if not isinstance(it, dict) or it.get("repo") not in repos or not valid_pr(it.get("pr")):
            raise ValueError("each PR in a batch needs a valid number and one of worker.repos")
        if (it["repo"], it["pr"]) not in out:
            out.append((it["repo"], it["pr"]))
    return out


def answer(items, slug_of, gh_run, token, status_text, budget=BUDGET, clock=time.monotonic, when=None):
    """The answer text for [(repo, pr)]: one compact block per PR, read within `budget` seconds in all.
    slug_of(repo) -> "owner/name" or None; status_text(view, checks, up, pr) -> text (prwork.status_text)."""
    start = clock()
    when = when or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    blocks, missed = [], []

    def left():
        return budget - (clock() - start)
    for repo, pr in items:
        if left() < CALL_MIN:
            missed.append(f"{repo} #{pr}")
            continue
        up = slug_of(repo)
        if not up:
            blocks.append(f"{repo} PR #{pr}: unavailable: {repo}'s origin is not on GitHub\n")
            continue
        code, out = gh_run(token, "pr", "view", str(pr), "--repo", up, "--json", VIEW_FIELDS,
                           timeout=min(CALL_MAX, left()))
        try:
            view = json.loads(out) if code == 0 else None
        except ValueError:
            view = None
        if not isinstance(view, dict):
            blocks.append(f"{repo} PR #{pr}: unavailable: gh pr view failed: {str(out).strip()[:200]}\n")
            continue
        checks = []
        if left() >= CALL_MIN:
            _c, cout = gh_run(token, "pr", "checks", str(pr), "--repo", up, "--json", "name,state,bucket,link",
                              timeout=min(CALL_MAX, left()))
            try:
                checks = json.loads(cout)
            except ValueError:
                checks = []
        blocks.append(status_text(view, checks if isinstance(checks, list) else [], up, pr).rstrip("\n") + "\n")
    head = (f"status of {len(items)} PR(s), as of {when}, read in {clock() - start:.0f} s (budget {budget:g} s). "
            "Compact: no reviews, threads or overlap lines; `task.py status --pr N` gives those for one PR.\n")
    tail = ""
    if missed:
        tail = (f"\nnot read (the {budget:g} s time budget ran out): {', '.join(missed)}. Ask for them in another "
                "batch or one by one.\n")
    return head + "\n" + "\n".join(blocks) + tail


def rate_ok(rate, now):
    """Whether a batch may be answered now (one per BATCH_EVERY seconds); records it in `rate` when so."""
    if now - float(rate.get(RATE_KEY) or 0) < BATCH_EVERY:
        return False
    rate[RATE_KEY] = now
    return True
