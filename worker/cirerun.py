"""CI re-runs beyond the one right after a worker push (the owner, 2026-11-30; supersedes decision D15).

Two host-side paths, both `gh run rerun <id> --failed` with the worker's token, never a model run:

Flake retry in the upkeep poll (flake_scan, FlakeBook):
  - for an open worker/ PR with a live standing approval, read the Actions runs on the PR's CURRENT head
    (gh run list --commit <head>), newest run per workflow and event only (the merge gate counts only the
    newest run per check);
  - a completed run that failed (failure, timed_out) has its failed jobs' logs read, cheaply and bounded:
    at most JOBS_MAX jobs, each streamed and cut to its last LOG_TAIL bytes (reading stops after LOG_READ_MAX
    bytes or LOG_TIMEOUT seconds), and narrowed to the failed step's time window when the job data has one;
  - when that text matches one of worker.ci_flake_patterns (literal, case-insensitive, never inside a
    longer word or number), only the failed jobs are re-run, once per (run, head), and only while the
    shared per-head cap (housekeep.RerunBook, worker.ci_rerun_max) allows;
  - a second failure of that run at that head (a newer attempt that failed again), or a flake the per-head
    cap no longer allows re-running, is reported (CI FLAKE PERSISTS), never retried;
  - each (run, head) is decided once: a failure whose log does not match is never read again.

On request (task.py submit --rerun-failed <run id> --repo <name>; request_guard, RerunState): the guards
are checked in a fixed order and a refusal says exactly which one failed:
  - the repo is on worker.rerun_repos (default none: The owner's config);
  - one pending re-run per run id; at most PER_PR_DAY per PR and PER_REPO_DAY per repo in any 24 hours;
  - the run is completed (failure, cancelled or timed_out) on a worker/ branch whose open PR (same repo) was
    opened by the worker's own account, and the run's head sha is that PR's current head;
  - the PR's standing approval is not revoked. No approval is needed otherwise.
  The CI RERUN event names the run and PR; CI RERUN DONE <result> follows when the new attempt completes
  (pending_due/done_text, checked at most every PENDING_EVERY seconds, given up after PENDING_GIVE_UP).

Pure where it can be: gh, the clock and the log reader are passed in; the state files live in the
dispatcher's state dir, which no sandbox can reach.
"""
import json, os, re, select, subprocess, threading, time
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))   # scripts/branchprefix.py
import branchprefix  # noqa: E402

DEFAULT_PATTERNS = ["jwt:expired", "Failed to download", "ETIMEDOUT", "ECONNRESET", "503"]   # = workercfg's
FLAKE_CONCLUSIONS = ("failure", "timed_out")     # never "cancelled": a superseded run (a concurrency group) or a
                                                 # deliberate cancel is not a flake (A-rerun-7, A-rerun-12)
RERUN_CONCLUSIONS = ("failure", "cancelled", "timed_out")
RUN_FIELDS = "databaseId,status,conclusion,headSha,headBranch,workflowName,event,attempt,createdAt,url"
RUNS_LIMIT = 30
JOBS_MAX = 3                       # failed jobs whose logs are read per run
LOG_TAIL = 64 * 1024               # bytes kept from the end of one job's log
LOG_READ_MAX = 16 * 1024 * 1024    # bytes read from gh at most, per job log
LOG_TIMEOUT = 60.0                 # seconds per job log
LOG_READS_PER_SCAN = 2             # runs whose logs one poll of one PR may read
PER_PR_DAY = 3
PER_REPO_DAY = 10
DAY = 86400
PENDING_EVERY = 120.0              # seconds between checks of a pending requested re-run
PENDING_GIVE_UP = 6 * 3600.0       # a requested re-run not finished after this is no longer tracked
FLAKE_KEEP = 14 * DAY              # FlakeBook entries kept this long
RUN_ID = re.compile(r"^[0-9]{1,15}$")
SHA = re.compile(r"^[0-9a-f]{40}$")
TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z ?")


# ------------------------------------------------------------------------------ small helpers

def _epoch(s):
    import calendar
    try:
        return float(calendar.timegm(time.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, TypeError):
        return None


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _json(code, out, kind):
    if code != 0:
        return None
    try:
        v = json.loads(out)
    except (ValueError, TypeError):
        return None
    return v if isinstance(v, kind) else None


def _load(path):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(path, d):
    os.makedirs(os.path.dirname(path), mode=0o750, exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(d, fh, indent=1)
    os.replace(path + ".tmp", path)


# ------------------------------------------------------------------------------ patterns and logs

def compile_patterns(patterns):
    """One regex for the patterns: each literal, case-insensitive, and never in the middle of a longer word
    or number (so "503" does not match "15030" or a timestamp's digits). None for no patterns."""
    pats = [p for p in patterns or [] if isinstance(p, str) and p]
    if not pats:
        return None
    alts = []
    for p in pats:
        left = r"(?<![A-Za-z0-9])" if p[0].isalnum() else ""
        right = r"(?![A-Za-z0-9])" if p[-1].isalnum() else ""
        alts.append(left + re.escape(p) + right)
    return re.compile("|".join(alts), re.I)


def flake_match(text, patterns):
    """The first pattern that the log text matches (as configured), or None."""
    rx = compile_patterns(patterns)
    if rx is None or not text:
        return None
    for line in str(text).splitlines():
        m = rx.search(TS.sub("", line, count=1))
        if m:
            low = m.group(0).lower()
            return next((p for p in patterns if p.lower() == low), m.group(0))
    return None


def step_text(log_text, step):
    """The lines of a job log inside the failed step's time window (GitHub's step started_at/completed_at,
    to the second, one second of slack). The whole text when there is no usable window or nothing in it."""
    start, end = _epoch((step or {}).get("started_at")), _epoch((step or {}).get("completed_at"))
    if start is None or end is None or end < start:
        return log_text
    keep, inside = [], False
    for line in str(log_text).splitlines():
        m = TS.match(line)
        if m:
            t = _epoch(m.group(1))
            inside = t is not None and start <= t <= end + 1
        if inside:
            keep.append(line)
    return "\n".join(keep) if keep else log_text


def stream_tail(argv, env, keep=LOG_TAIL, read_max=LOG_READ_MAX, timeout=LOG_TIMEOUT):
    """(exit code, the last `keep` bytes of stdout) of argv, reading at most `read_max` bytes and for at most
    `timeout` seconds; the process is killed past either bound (code -1). Never raises."""
    try:
        p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                             env=env)
    except OSError as e:
        return -1, str(e).encode()
    buf, total, deadline, killed = bytearray(), 0, time.time() + timeout, False
    timer = threading.Timer(timeout + 5, p.kill)
    timer.start()
    try:
        fd = p.stdout.fileno()
        while True:
            left = deadline - time.time()
            if left <= 0:
                killed = True
                break
            r, _w, _x = select.select([fd], [], [], min(left, 5.0))
            if not r:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            buf += chunk
            if len(buf) > keep:
                del buf[:len(buf) - keep]
            if total >= read_max:
                killed = True
                break
    except (OSError, ValueError):
        killed = True
    finally:
        if killed:
            p.kill()
        try:
            p.stdout.close()
        except OSError:
            pass
        try:
            code = p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            code = -1
        timer.cancel()
    return (-1 if killed else code), bytes(buf)


def failed_log_text(gh_run, gh_tail, token, up, rid):
    """(text, why): the failed steps' log text of run `rid`'s latest attempt, bounded; text '' when nothing
    could be read (why says what)."""
    jobs = _json(*gh_run(token, "api", f"repos/{up}/actions/runs/{rid}/jobs?filter=latest&per_page=50"), dict)
    if jobs is None:
        return "", "the run's jobs could not be read"
    failed = [j for j in jobs.get("jobs") or [] if isinstance(j, dict)
              and j.get("conclusion") in FLAKE_CONCLUSIONS and RUN_ID.match(str(j.get("id") or ""))][:JOBS_MAX]
    if not failed:
        return "", "no failed job"
    parts = []
    for j in failed:
        code, raw = gh_tail(token, "api", f"repos/{up}/actions/jobs/{j['id']}/logs")
        if code != 0 and not raw:
            continue
        text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
        step = next((s for s in j.get("steps") or [] if isinstance(s, dict)
                     and s.get("conclusion") in FLAKE_CONCLUSIONS), None)
        parts.append(step_text(text, step))
    return "\n".join(parts), ("" if parts else "no failed job's log could be read")


def newest_runs(runs):
    """The newest run per (workflow, event): gh run list gives newest first; a re-run keeps its id."""
    seen, out = set(), []
    for r in sorted((r for r in runs or [] if isinstance(r, dict)),
                    key=lambda r: str(r.get("createdAt") or ""), reverse=True):
        k = (r.get("workflowName"), r.get("event"))
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


# ------------------------------------------------------------------------------ flake retry (poll)

class FlakeBook:
    """ci-flake.json: {"<owner/repo>#<run id>@<head sha>": {"state", "at", "attempt", "pattern", "pr"}}.
    state: "no-match" (read once, not a flake), "retried", "persists" (reported), "capped" (reported)."""

    def __init__(self, path):
        self.path = path

    @staticmethod
    def key(up, rid, sha):
        return f"{up}#{rid}@{sha}"

    def load(self):
        return _load(self.path)

    def get(self, key):
        v = self.load().get(key)
        return v if isinstance(v, dict) else None

    def put(self, key, now, **v):
        d = self.load()
        d = {k: e for k, e in d.items() if isinstance(e, dict) and now - float(e.get("t") or 0) < FLAKE_KEEP}
        d[key] = dict(v, t=now, at=iso(now))
        _save(self.path, d)


def flake_scan(gh_run, gh_tail, token, up, pr, branch, head, book, rerun_book, cap, patterns, now=None, log=None):
    """One poll of PR `pr` (head `head`, branch `branch`) for flaky failed runs. Returns a list of
    (kind, text) for the caller to report: kind "retried" (digest only), "persists" (CI FLAKE PERSISTS
    event) or "error" (gh run rerun failed). Never raises over GitHub data."""
    now = time.time() if now is None else now
    log = log or (lambda *a, **k: None)
    if not (isinstance(branch, str) and branch.startswith(branchprefix.current()) and SHA.match(head or "")):
        return []
    if not patterns or int(cap or 0) <= 0:
        return []
    runs = _json(*gh_run(token, "run", "list", "--repo", up, "--commit", head, "--json", RUN_FIELDS,
                         "--limit", str(RUNS_LIMIT)), list)
    if runs is None:
        return []
    out, reads = [], 0
    for r in newest_runs(runs):
        rid = str(r.get("databaseId") or "")
        if not RUN_ID.match(rid) or r.get("headSha") != head or r.get("status") != "completed":
            continue
        key, conc = FlakeBook.key(up, rid, head), r.get("conclusion")
        attempt = int(r.get("attempt") or 1) if str(r.get("attempt") or "1").isdigit() else 1
        e = book.get(key)
        name = f"{r.get('workflowName') or 'run'} run {rid}"
        if conc not in FLAKE_CONCLUSIONS:
            if e and e.get("state") == "retried" and attempt > int(e.get("attempt") or 0):
                book.put(key, now, state="recovered", attempt=attempt, pattern=e.get("pattern"), pr=pr)
                log("ci-flake-recovered", repo=up, pr=pr, run=rid, sha=head, conclusion=conc)
            continue
        if e is None:
            if reads >= LOG_READS_PER_SCAN:
                continue                              # the next poll reads it
            reads += 1
            text, why = failed_log_text(gh_run, gh_tail, token, up, rid)
            pat = flake_match(text, patterns)
            if not pat:
                book.put(key, now, state="no-match", attempt=attempt, pr=pr)
                log("ci-flake-no-match", repo=up, pr=pr, run=rid, sha=head, why=why or "no pattern matched")
                continue
            ok, n = rerun_book.take(up, head, cap)
            if not ok:
                book.put(key, now, state="capped", attempt=attempt, pattern=pat, pr=pr)
                log("ci-flake-capped", repo=up, pr=pr, run=rid, sha=head, pattern=pat, n=n)
                out.append(("persists", f"{name} failed again at {head[:12]} with a known flake ({pat!r}), but the "
                                        f"failed jobs at this head were already re-run {n} time(s), the most allowed "
                                        "per head (worker.ci_rerun_max): not re-run"))
                continue
            code, msg = gh_run(token, "run", "rerun", rid, "--failed", "--repo", up)
            if code != 0:
                book.put(key, now, state="rerun-failed", attempt=attempt, pattern=pat, pr=pr)
                log("ci-flake-rerun-failed", repo=up, pr=pr, run=rid, sha=head, error=str(msg).strip()[:300])
                out.append(("error", f"{name} at {head[:12]} failed with a known flake ({pat!r}), but gh run rerun "
                                     f"failed: {str(msg).strip()[:200]}"))
                continue
            book.put(key, now, state="retried", attempt=attempt, pattern=pat, pr=pr)
            log("ci-flake-rerun", repo=up, pr=pr, run=rid, sha=head, pattern=pat, n=n)
            out.append(("retried", f"re-ran the failed jobs of {name} at {head[:12]} (attempt {attempt} failed with "
                                   f"a known flake, {pat!r}; re-run {n} of at most {cap} for this head)"))
        elif e.get("state") == "retried" and attempt > int(e.get("attempt") or 0):
            book.put(key, now, state="persists", attempt=attempt, pattern=e.get("pattern"), pr=pr)
            log("ci-flake-persists", repo=up, pr=pr, run=rid, sha=head, attempt=attempt)
            out.append(("persists", f"{name} failed again at {head[:12]} after its one flake re-run (attempt "
                                    f"{attempt}; the first failure matched {e.get('pattern')!r}): not re-run again"))
    return out


# ------------------------------------------------------------------------------ requested re-runs

class RerunState:
    """ci-rerun.json: {"pending": {"<owner/repo>#<run id>": {...}}, "done": [{"t", "repo", "pr", "run"}]}.
    "done" keeps the last 24 hours of requested re-runs, for the per-PR and per-repo caps."""

    def __init__(self, path):
        self.path = path

    def load(self):
        d = _load(self.path)
        p = d.get("pending")
        done = d.get("done")
        return {"pending": p if isinstance(p, dict) else {},
                "done": [e for e in done if isinstance(e, dict)] if isinstance(done, list) else []}

    def save(self, d, now):
        d["done"] = [e for e in d["done"] if now - float(e.get("t") or 0) < DAY]
        _save(self.path, d)


def counts(state, repo, pr, now):
    """(re-runs of PR `pr` in the last 24 h, re-runs in `repo` in the last 24 h)."""
    recent = [e for e in state["done"] if now - float(e.get("t") or 0) < DAY and e.get("repo") == repo]
    return sum(1 for e in recent if e.get("pr") == pr), len(recent)


class Refused(Exception):
    pass


def request_checks(o, w):
    """(repo, run id) of a request dict, or Refused: the checks that need no GitHub read."""
    repo, rid = o.get("repo"), o.get("run")
    if isinstance(rid, bool) or not isinstance(rid, int) or not RUN_ID.match(str(rid)) or rid <= 0:
        raise Refused("the request names no valid workflow run id")
    if not isinstance(repo, str) or repo not in (w.get("repos") or {}):
        raise Refused(f"repo {str(repo)[:64]!r} is not in worker.repos")
    allowed = w.get("rerun_repos") or []
    if repo not in allowed:
        raise Refused(f"{repo} is not on worker.rerun_repos (the owner's config; now "
                      f"{', '.join(allowed) if allowed else 'empty'}): requested CI re-runs are off there")
    return repo, str(rid)


def request_guard(gh_run, token, me, up, repo, rid, state, grant, now):
    """The guards that read GitHub, in order. Returns (pr, view of the run); raises Refused with the reason.
    `grant`: the PR's standing approval record or None (looked up by the caller once the PR is known:
    pass a callable pr -> grant)."""
    key = f"{up}#{rid}"
    p = state["pending"].get(key)
    if isinstance(p, dict):
        raise Refused(f"run {rid} already has a re-run pending (requested {p.get('at')} on {repo}#{p.get('pr')}); one "
                      "at a time per run: wait for CI RERUN DONE")
    _npr, nrepo = counts(state, repo, None, now)
    if nrepo >= PER_REPO_DAY:
        raise Refused(f"{repo} already had {nrepo} requested re-runs in the last 24 hours (at most {PER_REPO_DAY} "
                      "per repo per day)")
    run = _json(*gh_run(token, "run", "view", rid, "--repo", up, "--json",
                        "databaseId,status,conclusion,headSha,headBranch,workflowName,attempt,url,event"), dict)
    if run is None:
        raise Refused(f"run {rid} could not be read in {up} (gh run view failed)")
    if run.get("status") != "completed":
        raise Refused(f"run {rid} is {run.get('status') or 'in an unknown state'}, not completed: only a completed "
                      "run is re-run")
    if run.get("conclusion") not in RERUN_CONCLUSIONS:
        raise Refused(f"run {rid} ended {run.get('conclusion') or 'with no conclusion'}: only a failed, cancelled or "
                      "timed-out run is re-run")
    branch, head = str(run.get("headBranch") or ""), str(run.get("headSha") or "")
    if not branch.startswith(branchprefix.current()):
        raise Refused(f"run {rid} is on branch {branch[:100] or '?'}, not a {branchprefix.current()} branch: only the worker's own PRs")
    prs = _json(*gh_run(token, "pr", "list", "--repo", up, "--head", branch, "--state", "open", "--json",
                        "number,author,headRefName,headRefOid,isCrossRepository"), list)
    if prs is None:
        raise Refused(f"the open pull requests for {branch[:100]} could not be read")
    prs = [x for x in prs if isinstance(x, dict) and x.get("headRefName") == branch
           and not x.get("isCrossRepository")]
    if not prs:
        raise Refused(f"{branch[:100]} has no open pull request in {up}: only an open {branchprefix.current()} PR's run is re-run")
    pr = prs[0]
    n = pr.get("number")
    author = str((pr.get("author") or {}).get("login") or "")
    if not me or author.lower() != me.lower():
        raise Refused(f"PR #{n} was opened by {author or 'someone else'}, not the worker's account: only PRs the "
                      "worker opened")
    cur = str(pr.get("headRefOid") or "")
    if cur != head:
        raise Refused(f"run {rid} ran on {head[:12] or '?'}, but PR #{n}'s head is now {cur[:12] or '?'}: only a run "
                      "on the PR's current head is re-run")
    g = grant(n) if callable(grant) else grant
    if isinstance(g, dict) and g.get("revoked"):
        raise Refused(f"the standing approval for PR #{n} was revoked at {g['revoked']}: no re-runs on it")
    npr, _nrepo = counts(state, repo, n, now)
    if npr >= PER_PR_DAY:
        raise Refused(f"PR #{n} already had {npr} requested re-runs in the last 24 hours (at most {PER_PR_DAY} per PR "
                      "per day)")
    return n, run


def record_request(state, up, repo, pr, rid, run, now):
    """Note a requested re-run that gh accepted: pending until its new attempt completes; counted for the caps."""
    att = run.get("attempt")
    state["pending"][f"{up}#{rid}"] = {"repo": repo, "pr": pr, "run": rid, "up": up, "t": now, "at": iso(now),
                                       "attempt": att if isinstance(att, int) and not isinstance(att, bool) else 1,
                                       "head": str(run.get("headSha") or ""), "workflow": run.get("workflowName"),
                                       "checked": now}
    state["done"].append({"t": now, "repo": repo, "pr": pr, "run": rid})


def pending_due(state, now):
    """The pending re-runs to look at now: [(key, entry)]."""
    return [(k, e) for k, e in sorted(state["pending"].items())
            if isinstance(e, dict) and now - float(e.get("checked") or 0) >= PENDING_EVERY]


def pending_step(e, view, now):
    """(result or None, text) for one pending re-run given `view` (gh run view status,conclusion,attempt, or
    None when it could not be read). result None: keep waiting."""
    if now - float(e.get("t") or 0) >= PENDING_GIVE_UP:
        return "unknown", (f"run {e.get('run')} on {e.get('repo')}#{e.get('pr')}: not finished "
                           f"{round(PENDING_GIVE_UP / 3600)} h after the re-run; no longer tracked")
    if not isinstance(view, dict):
        return None, ""
    att = view.get("attempt")
    att = att if isinstance(att, int) and not isinstance(att, bool) else 0
    if view.get("status") != "completed" or att <= int(e.get("attempt") or 0):
        return None, ""
    res = str(view.get("conclusion") or "unknown")
    return res, (f"run {e.get('run')} ({e.get('workflow') or 'workflow'}) on {e.get('repo')}#{e.get('pr')} at "
                 f"{str(e.get('head') or '')[:12]}: attempt {att} ended {res}")
