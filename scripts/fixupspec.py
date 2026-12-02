"""Typed host fix-ups (harness 1130 B6; decisions D1, D2, D15): the shared, pure part. task.py writes a request
with these fields only; the dispatcher (worker/fixups.py) validates it again with the same code and runs the one
fixed action it names on the host, as dev. Never a free-form command: a verb from VERBS, with arguments that
each match a strict pattern.

  message-fix    --repo R --pr N                 our own worker/ PR: the same-tree message/sign-off repair (B2),
                                                 re-signed, pushed with a lease on the old head; the local
                                                 branch is synced (B3). Under the PR's live grant or a 👍
  enqueue        --repo R --pr N --head <sha>    a NON-worker/ PR authored by worker.owner_login (config only) that
                                                 the 👍'd DM names: into its base's merge queue at exactly that
                                                 head sha, through the clearance gate (D2). 👍 only
  merge-abort    --repo R --task T               `git merge --abort` in task T's kept worktree (D1). 👍 only
  stash-drop     --repo R --task T --stash <sha> drop that stash entry, made on task T's branch (D1). 👍 only
  scratch-prune  --repo R --task T --glob G [--older-than-days D]
                                                 remove untracked files matching G, older than D days (default
                                                 7), in task T's kept worktree (D1). 👍 only

There is no CI-rerun fix-up (D15): the merge gate reads only the newest run of each check, and the dispatcher's
own automatic reruns (worker.ci_rerun_max) cover flakes.

The 👍: the agent DMs the owner a message that contains the request's canonical line (canonical(): it starts with
"FIX-UP "), the owner 👍s that message, and the agent submits the request with --approved-msg <ts of that DM>. The
dispatcher reads the text from the sealed send ledger and the 👍 from messages.jsonl (approvedmsg.verify, the
same check as work orders and claim releases), and refuses unless the text contains the canonical line exactly
(spaces normalised). Each 👍 is used once."""
import re
import os, sys
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import branchprefix  # noqa: E402

VERBS = ("message-fix", "enqueue", "merge-abort", "stash-drop", "scratch-prune")
GRANT_VERBS = ("message-fix",)                   # may run under the PR's live grant instead of a 👍
FIXUP_ID = re.compile(r"^X[0-9]{14}-[0-9a-f]{6}$")
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
TASK_ID = re.compile(r"^T[0-9]{14}-[0-9a-f]{6}$")
SHA = re.compile(r"^[0-9a-f]{40}$")
GLOB = re.compile(r"^[A-Za-z0-9._@+=~/*?-]{1,120}$")
DAYS_DEFAULT = 7
DAYS_MAX = 365
NEEDS = {"message-fix": ("pr",), "enqueue": ("pr", "head"), "merge-abort": ("task",),
         "stash-drop": ("task", "stash"), "scratch-prune": ("task", "glob")}
OPTIONAL = {"scratch-prune": ("older_than_days",)}
REJECTED_VERBS = {"rerun": "there is no CI-rerun fix-up (decision D15): the merge gate reads only the newest run of "
                           f"each check, and the dispatcher re-runs failed runs on our {branchprefix.current()} PRs itself "
                           "(worker.ci_rerun_max). Report a check that stays red to the owner"}


def glob_problem(g):
    """None for a usable scratch-prune glob (relative, no '..', not match-everything), else why not."""
    if not isinstance(g, str) or not GLOB.match(g):
        return "--glob: a relative glob of letters, digits, . _ - / * ? (no spaces or quotes)"
    if g.startswith("/") or ".." in g.split("/") or g.startswith(".git/") or "/.git/" in g or g == ".git":
        return "--glob: relative to the worktree, without '..' or .git"
    if not re.search(r"[A-Za-z0-9]", g.replace("**", "").replace("*", "")):
        return "--glob: matches everything; name the scratch files (e.g. T2026*.log or tmp/**)"
    return None


def glob_rx(g):
    """`**/` any directories (or none), `**` anything, `*` and `?` within one name."""
    out, i = "", 0
    while i < len(g):
        if g.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif g.startswith("**", i):
            out, i = out + ".*", i + 2
        elif g[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif g[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(g[i]), i + 1
    return re.compile(r"\A" + out + r"\Z")


def validate(req):
    """The request's action fields, normalised ({"verb", "repo", ...}); raises ValueError with the reason."""
    if not isinstance(req, dict):
        raise ValueError("not a fix-up request")
    verb = req.get("verb")
    if verb in REJECTED_VERBS:
        raise ValueError(REJECTED_VERBS[verb])
    if verb not in VERBS:
        raise ValueError(f"unknown fix-up {str(verb)[:40]!r}: one of {', '.join(VERBS)} (never a free-form command)")
    if not (isinstance(req.get("repo"), str) and REPO.match(req["repo"])):
        raise ValueError("--repo: one of worker.repos")
    out = {"verb": verb, "repo": req["repo"]}
    allowed = set(NEEDS[verb]) | set(OPTIONAL.get(verb, ()))
    extra = {k for k in ("pr", "head", "task", "stash", "glob", "older_than_days") if req.get(k) is not None} - allowed
    if extra:
        raise ValueError(f"{verb} takes {', '.join('--' + k.replace('_', '-') for k in sorted(allowed))} only, "
                         f"not {', '.join('--' + k.replace('_', '-') for k in sorted(extra))}")
    for k in NEEDS[verb]:
        if req.get(k) is None:
            raise ValueError(f"{verb} needs --{k}")
    if "pr" in allowed:
        pr = req["pr"]
        if isinstance(pr, bool) or not isinstance(pr, int) or not 0 < pr < 10 ** 8:
            raise ValueError("--pr: a pull request number")
        out["pr"] = pr
    if "head" in allowed:
        if not (isinstance(req["head"], str) and SHA.match(req["head"])):
            raise ValueError("--head: the PR's full 40-hex head sha")
        out["head"] = req["head"]
    if "task" in allowed:
        if not (isinstance(req["task"], str) and TASK_ID.match(req["task"])):
            raise ValueError("--task: a task id (T<14 digits>-<6 hex>)")
        out["task"] = req["task"]
    if "stash" in allowed:
        if not (isinstance(req["stash"], str) and SHA.match(req["stash"])):
            raise ValueError("--stash: the stash entry's full 40-hex sha (git stash list --format=%H)")
        out["stash"] = req["stash"]
    if "glob" in allowed:
        why = glob_problem(req["glob"])
        if why:
            raise ValueError(why)
        out["glob"] = req["glob"]
        d = req.get("older_than_days", DAYS_DEFAULT)
        if isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= DAYS_MAX:
            raise ValueError(f"--older-than-days: a whole number from 0 to {DAYS_MAX}")
        out["older_than_days"] = d
    return out


def canonical(spec):
    """The one line the 👍'd DM must contain for this action (spec: validate()'s result)."""
    parts = ["FIX-UP", spec["verb"], "--repo", spec["repo"]]
    for k in ("pr", "head", "task", "stash", "glob", "older_than_days"):
        if k in spec:
            parts += ["--" + k.replace("_", "-"), str(spec[k])]
    return " ".join(parts)


def text_has(text, spec):
    """Whether an approved message's text carries this action's canonical line (whitespace normalised), as whole
    words: "--pr 1" never matches inside "--pr 12", and nothing may follow on the line but a space or the end."""
    norm = " ".join(str(text or "").replace("`", " ").split())
    return re.search(r"(?:^|\s)" + re.escape(canonical(spec)) + r"(?=\s|$)", norm) is not None
