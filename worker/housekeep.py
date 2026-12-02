"""Host-side housekeeping for the development worker (decisions of 2026-11-28): the one automatic
retry and the one automatic resume, CI re-runs, merged-branch cleanup and new-dependency flagging.

Everything here runs in the dispatcher, as dev, outside the worker's sandbox. It is pure where it can
be: git, gh and the clock are passed in, so the tests mock them all. Its state lives in the
dispatcher's state dir, which neither sandbox can read or write.

Retry and resume (classify, RetryBook):
  - one automatic retry of an order, without a new approval, only for a named harness failure:
    "builder" (a wk-build answered 65 or 69, recorded by the broker on the host, AND the worker ended
    its report with the line `HARNESS-FAILURE: builder`), or "network" (the claude CLI itself failed
    with a connection error). A failing test, a failing check, a timeout or anything else is not a
    harness failure and is never retried;
  - one automatic resume after a usage limit ("usage_limit"), at the reset time the CLI printed, else
    after worker.retry.usage_resume_minutes; reported to the owner through a notice;
  - each is at most once per order (the order's first task id is the key), and a retry or resume of
    a retry never chains: the budget is the order's, not the run's.

CI re-runs (RerunBook, failed_run_ids): `gh run rerun <id> --failed` on our own worker/ PRs only, at most
twice per head sha (worker.ci_rerun_max, 0 to 2). The upkeep poll's flake retry (worker/cirerun.py) takes
from the same book, so the two together never pass the per-head cap.

Cleanup (cleanup_repo): a worker/ branch (local, and on origin) is deleted, and the worker's own worktree
for it removed, only when its PR is MERGED and every sha being deleted is reachable from the PR's base
(the head is on the base); never otherwise: an open or closed-unmerged PR, a squash-merged head that is
not on the base, a branch a running task holds, a dirty worktree, or one outside the worker's
worktrees root all keep everything. Remote deletion uses a lease on the sha checked. The worker's own
stale worktree records (their directory is gone) are pruned.

Dependencies (dependency_report): the manifests and lockfiles a run changed, and every package that is
new on the branch, flagged in the result as an assumption for the owner.
"""
import datetime, json, os, re, threading, time
import sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "scripts"))   # scripts/branchprefix.py
import branchprefix  # noqa: E402

import statefmt  # the state-file registry (B9.6)

try:
    import tomllib
except ImportError:                       # Python < 3.11: Cargo.toml and pyproject.toml are skipped
    tomllib = None

HARNESS_KINDS = ("builder", "network", "usage_limit")
RETRY_KINDS = ("builder", "network")      # the one retry
RESUME_KINDS = ("usage_limit",)           # the one resume
INTERRUPT_KINDS = ("interrupted",)        # the one requeue after a harness interruption (worker/interrupts.py)
MARKER = re.compile(r"^\s*HARNESS-FAILURE:\s*(\S+)\s*$", re.M)
USAGE_EPOCH = re.compile(r"usage limit reached\|(\d{10})", re.I)
USAGE_TEXT = re.compile(r"(usage limit|limit reached|hit your limit|rate limit)", re.I)
USAGE_RESET = re.compile(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([A-Za-z_/+-]{1,40})\))?", re.I)
NETWORK = re.compile(r"(API Error:\s*(Connection error|Request timed out|.*\b(ECONNRESET|ETIMEDOUT|ENOTFOUND|"
                     r"EAI_AGAIN|ECONNREFUSED|ENETUNREACH|EHOSTUNREACH)\b|.*socket hang up|.*fetch failed)|"
                     r"getaddrinfo (ENOTFOUND|EAI_AGAIN)|Could not resolve host|Network is unreachable)", re.I)
TAIL = 1500                               # the CLI prints its own errors last


def _tail(text, n=TAIL):
    return (text or "")[-n:]


def classify(status, code, stdout, stderr, builds, now=None, tz=None):
    """(kind, detail, reset_epoch) for a finished run, or (None, why, None) when it is not a named
    harness failure. `builds` are the broker's results for the run (host-recorded)."""
    now = time.time() if now is None else now
    if status not in ("done", "failed"):
        return None, f"status {status} is not retried", None
    out, err = stdout or "", stderr or ""
    tail = _tail(out) + "\n" + _tail(err)
    # usage limit: the CLI's own message, at the end, and the run did not get to a real report
    if USAGE_TEXT.search(tail) and (status == "failed" or len(out.strip()) < 600):
        m = USAGE_EPOCH.search(tail)
        reset = int(m.group(1)) if m else parse_reset(tail, now, tz)
        if reset is not None or re.search(r"usage limit|limit reached|hit your limit", tail, re.I):
            return "usage_limit", "the claude CLI reported a usage limit", reset
    if status == "failed" and NETWORK.search(tail):
        return "network", "the claude CLI failed with a network error: " + NETWORK.search(tail).group(0)[:120], None
    marks = [m.group(1).lower() for m in MARKER.finditer("\n".join(out.splitlines()[-40:]))]
    if "builder" in marks:
        codes = sorted({b.get("exit") for b in builds or [] if b.get("exit") in (65, 69)})
        if codes:
            return "builder", f"wk-build answered exit {', '.join(map(str, codes))} (recorded by the broker)", None
        return None, "the report says HARNESS-FAILURE: builder, but no wk-build answered 65 or 69", None
    if marks:
        return None, f"HARNESS-FAILURE: {marks[0]} is not a named harness failure", None
    return None, "not a named harness failure (a failing test or check is not one)", None


def parse_reset(text, now, tz=None):
    """The epoch of a "resets 3pm (America/Los_Angeles)" / "resets at 15:30" line: its next occurrence
    after `now`, in the named zone (else `tz`, else local time). None when there is none."""
    m = USAGE_RESET.search(text or "")
    if not m:
        return None
    hour, minute, ampm, zone = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower(), m.group(4) or tz
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    tzinfo = None
    if zone:
        try:
            from zoneinfo import ZoneInfo
            tzinfo = ZoneInfo(zone)
        except Exception:
            tzinfo = None
    base = datetime.datetime.fromtimestamp(now, tzinfo) if tzinfo else datetime.datetime.fromtimestamp(now)
    cand = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if cand.timestamp() <= now:
        cand = cand + datetime.timedelta(days=1)
    return int(cand.timestamp())


class RetryBook:
    """retries.json: {order id: {"retry": {...} | absent, "resume": {...} | absent, "requeue": {...} | absent}}.
    One of each, ever."""

    def __init__(self, path):
        self.path = path

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            return {}
        d = statefmt.accept(self.path, d)
        return d if isinstance(d, dict) else {}

    def save(self, d):
        os.makedirs(os.path.dirname(self.path), mode=0o750, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(statefmt.stamp(self.path, d), fh, indent=1)
        os.replace(tmp, self.path)

    @staticmethod
    def slot(kind):
        return ("retry" if kind in RETRY_KINDS else "resume" if kind in RESUME_KINDS
                else "requeue" if kind in INTERRUPT_KINDS else None)

    def claim(self, order, kind, tid, new_tid, due):
        """(True, entry) when `order` may still use its `kind` slot (and records it), else (False, why)."""
        slot = self.slot(kind)
        if slot is None:
            return False, f"{kind} is not a named harness failure"
        d = self.load()
        e = d.setdefault(order, {})
        if slot in e:
            return False, (f"order {order} already had its one automatic {slot} ({e[slot].get('kind')}, "
                           f"{e[slot].get('tid')})")
        e[slot] = {"kind": kind, "of": tid, "tid": new_tid, "due": due, "at": time.time()}
        self.save(d)
        return True, e[slot]


def plan_rerun(kind, reset, now, cfg):
    """The epoch a retry or resume becomes due. A usage limit waits for its reset time (plus a minute),
    at most usage_resume_max_hours; without one, usage_resume_minutes. A retry waits retry_delay_minutes."""
    if kind in RESUME_KINDS:
        cap = now + cfg.get("usage_resume_max_hours", 12) * 3600
        if reset and reset > now:
            return min(reset + 60, cap)
        return now + cfg.get("usage_resume_minutes", 60) * 60
    return now + cfg.get("retry_delay_minutes", 5) * 60


# ------------------------------------------------------------------------------ the retry queue

def queue_put(qdir, new_tid, entry):
    os.makedirs(qdir, mode=0o750, exist_ok=True)
    p = os.path.join(qdir, new_tid + ".json")
    with open(p + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(statefmt.stamp(p, entry), fh, indent=1)
    os.replace(p + ".tmp", p)
    return p


def queue_due(qdir, now):
    """[(path, entry)] of queued retries and resumes that are due, oldest first."""
    try:
        names = sorted(n for n in os.listdir(qdir) if n.endswith(".json"))
    except OSError:
        return []
    out = []
    for n in names:
        p = os.path.join(qdir, n)
        try:
            with open(p, encoding="utf-8") as fh:
                e = json.load(fh)
        except (OSError, ValueError):
            continue
        e = statefmt.accept(p, e)
        if isinstance(e, dict) and float(e.get("due") or 0) <= now:
            out.append((p, e))
    return sorted(out, key=lambda x: x[1].get("due") or 0)


# ------------------------------------------------------------------------------ CI re-runs

RUN_LINK = re.compile(r"/actions/runs/(\d{1,20})(?:/|$)")


def failed_run_ids(checks):
    """The Actions run ids of the failed checks (gh pr checks --json name,state,bucket,link)."""
    ids = []
    for c in checks or []:
        if isinstance(c, dict) and c.get("bucket") == "fail":
            m = RUN_LINK.search(str(c.get("link") or ""))
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
    return ids


class RerunBook:
    """ci-reruns.json: {"<owner/repo>@<sha>": count}. At most `cap` (<= 2) re-runs per head sha."""
    HARD_CAP = 2
    _LOCK = threading.Lock()              # the post-push re-run (a task thread) and the poll's flake retry

    def __init__(self, path):
        self.path = path

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            return {}
        d = statefmt.accept(self.path, d)
        return d if isinstance(d, dict) else {}

    def count(self, upstream, sha):
        return int(self.load().get(f"{upstream}@{sha}") or 0)

    def take(self, upstream, sha, cap):
        with self._LOCK:
            return self._take(upstream, sha, cap)

    def _take(self, upstream, sha, cap):
        cap = max(0, min(int(cap), self.HARD_CAP))
        d = self.load()
        k = f"{upstream}@{sha}"
        n = int(d.get(k) or 0)
        if n >= cap:
            return False, n
        d[k] = n + 1
        os.makedirs(os.path.dirname(self.path), mode=0o750, exist_ok=True)
        with open(self.path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(statefmt.stamp(self.path, d), fh, indent=1)
        os.replace(self.path + ".tmp", self.path)
        return True, n + 1


SHA = re.compile(r"^[0-9a-f]{40}$")


def rerun_failed(gh_run, token, upstream, branch, sha, checks, book, cap=2, log=None):
    """Re-run the failed jobs of `checks` on our worker/ PR at head `sha`, once more, within the per-sha cap.
    Returns a report line, or "" when there was nothing to do."""
    if not (isinstance(branch, str) and branch.startswith(branchprefix.current())):
        return ""
    if not SHA.match(sha or ""):
        return ""
    ids = failed_run_ids(checks)
    if not ids:
        return ""
    ok, n = book.take(upstream, sha, cap)
    if not ok:
        return (f"CI re-run not done: the failed jobs at {sha[:12]} were already re-run {n} time(s), the most "
                f"allowed per head ({min(cap, RerunBook.HARD_CAP)}).")
    done, bad = [], []
    for rid in ids[:10]:
        code, out = gh_run(token, "run", "rerun", rid, "--failed", "--repo", upstream)
        (done if code == 0 else bad).append(rid if code == 0 else f"{rid} ({str(out).strip()[:120]})")
    if log:
        log("ci-rerun", repo=upstream, sha=sha, runs=done, failed=bad, n=n)
    line = (f"Re-ran the failed jobs of run(s) {', '.join(done) or 'none'} at {sha[:12]} "
            f"(re-run {n} of at most {min(cap, RerunBook.HARD_CAP)} for this head).")
    if bad:
        line += " Could not re-run: " + "; ".join(bad) + "."
    return line


# ------------------------------------------------------------------------------ merged-branch cleanup

def _ok(r):
    return r.returncode == 0


def cleanup_repo(main, upstream, git, gh_json, token, wt_root, active_branches=(), remote_url="origin",
                 limit=20, clean_status=None, log=None):
    """Delete merged worker/ branches whose heads are on the base, remove the worker's own clean worktrees
    for them, and prune the worker's stale worktree records. Returns a list of report lines.

    `git(*args, cwd=None, check=False, token=None)` runs host git on `main`; `gh_json(*args)` returns
    parsed gh JSON (raising on error); `clean_status(path)` gives the worktree's status text with the
    sandbox's placeholders filtered out (default: git status --porcelain --untracked-files=all)."""
    notes = []
    wt_root = os.path.realpath(wt_root).rstrip("/") + "/"
    trees, cur = {}, None
    r = git("worktree", "list", "--porcelain")
    prunable_ours, prunable_other = [], []
    for line in (r.stdout if _ok(r) else "").splitlines():
        if line.startswith("worktree "):
            cur = line[len("worktree "):]
        elif line.startswith("branch refs/heads/") and cur:
            trees[line[len("branch refs/heads/"):]] = cur
        elif line.startswith("prunable") and cur:
            (prunable_ours if (os.path.realpath(cur) + "/").startswith(wt_root) else prunable_other).append(cur)
    if prunable_ours and not prunable_other:      # `git worktree prune` is repo-wide: only when all are ours
        if _ok(git("worktree", "prune")):
            notes.append(f"pruned {len(prunable_ours)} stale worker worktree record(s)")
    elif prunable_ours:
        notes.append(f"left {len(prunable_ours)} stale worker worktree record(s): the repo also has stale "
                     "records that are not the worker's, and pruning is repo-wide")
    r = git("for-each-ref", "--format=%(refname:short) %(objectname)", f"refs/heads/{branchprefix.current()}")
    branches = [l.split(" ", 1) for l in (r.stdout if _ok(r) else "").splitlines() if " " in l]
    for branch, tip in branches[:limit]:
        why = keep_reason(main, upstream, branch, tip, git, gh_json, token, trees, wt_root, active_branches,
                          remote_url, clean_status)
        if isinstance(why, str):
            continue                                   # kept: not merged, not on the base, held, dirty, ...
        pr, base, rsha, wt = why["pr"], why["base"], why["remote_sha"], why["worktree"]
        done = []
        if wt:
            if not _ok(git("worktree", "remove", wt)):
                notes.append(f"kept {branch}: could not remove its worktree {wt}")
                continue
            done.append(f"worktree {wt}")
        if _ok(git("update-ref", "-d", "refs/heads/" + branch, tip)):
            done.append("local branch")
        if rsha and why["same_repo"]:
            r = git("push", f"--force-with-lease=refs/heads/{branch}:{rsha}", remote_url, ":refs/heads/" + branch,
                    token=token)
            done.append("remote branch" if _ok(r) else f"remote branch NOT deleted ({(r.stderr or '').strip()[:120]})")
        line = f"{branch} (PR #{pr}, merged into {base}): deleted " + ", ".join(done)
        notes.append(line)
        if log:
            log("cleanup-branch", branch=branch, pr=pr, base=base, sha=tip, remote_sha=rsha, done=done)
    return notes


def keep_reason(main, upstream, branch, tip, git, gh_json, token, trees, wt_root, active_branches, remote_url,
                clean_status=None):
    """Why `branch` must be kept (a string), or what to delete (a dict). Deletes only when the PR whose
    head is the branch is MERGED and the local tip and the remote head are both on the PR's base."""
    if branch in set(active_branches or ()):
        return "a running task holds it"
    if not (branch.startswith(branchprefix.current()) and SHA.match(tip or "")):
        return f"not a {branchprefix.current()} branch"
    try:
        prs = gh_json("pr", "list", "--repo", upstream, "--head", branch, "--state", "all", "--json",
                      "number,state,baseRefName,headRefName,headRefOid,isCrossRepository")
    except Exception as e:
        return f"cannot read its PR: {e}"
    prs = [p for p in prs if isinstance(p, dict) and p.get("headRefName") == branch] if isinstance(prs, list) else []
    if not prs:
        return "no PR"
    if any(p.get("state") == "OPEN" for p in prs):
        return "it has an open PR"
    merged = [p for p in prs if p.get("state") == "MERGED"]
    if not merged:
        return "its PR is not merged"
    pr = merged[0]
    base = str(pr.get("baseRefName") or "")
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$", base) or ".." in base:
        return "its base is not a plain branch name"
    r = git("fetch", "--no-tags", "--quiet", remote_url, f"+refs/heads/{base}:refs/remotes/origin/{base}",
            token=token, timeout=300)
    if not _ok(r):
        return f"cannot fetch its base {base}"
    r = git("ls-remote", "--heads", remote_url, "refs/heads/" + branch, token=token)
    rsha = r.stdout.split()[0] if _ok(r) and r.stdout.strip() else ""
    for sha in filter(None, (tip, rsha)):
        if not _ok(git("merge-base", "--is-ancestor", sha, f"refs/remotes/origin/{base}")):
            return f"{sha[:12]} is not on {base} (squash-merged or changed since)"
    wt = trees.get(branch)
    if wt:
        if not (os.path.realpath(wt) + "/").startswith(wt_root):
            return f"it is checked out in {wt}, which is not a worker worktree"
        st = clean_status(wt) if clean_status else git("status", "--porcelain", "--untracked-files=all",
                                                         cwd=wt).stdout
        if (st or "").strip():
            return f"its worktree {wt} has uncommitted or untracked changes"
    return {"pr": pr.get("number"), "base": base, "remote_sha": rsha, "worktree": wt,
            "same_repo": not pr.get("isCrossRepository")}


# ------------------------------------------------------------------------------ dependencies

MANIFESTS = ("package.json", "Cargo.toml", "pyproject.toml", "go.mod")
LOCKS = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "bun.lockb",
         "Cargo.lock", "go.sum", "poetry.lock", "uv.lock", "Pipfile.lock", "Gemfile.lock", "composer.lock")
REQS = re.compile(r"(^|/)requirements[^/]*\.txt$")


def _names_package_json(text):
    try:
        d = json.loads(text)
    except ValueError:
        return set()
    out = set()
    for k in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        v = d.get(k) if isinstance(d, dict) else None
        if isinstance(v, dict):
            out |= set(v)
    return out


def _names_cargo(text):
    if not tomllib:
        return set()
    try:
        d = tomllib.loads(text)
    except Exception:
        return set()
    out = set()

    def take(t):
        for k in ("dependencies", "dev-dependencies", "build-dependencies"):
            if isinstance(t.get(k), dict):
                out.update(t[k])
    take(d)
    if isinstance(d.get("workspace"), dict):
        take(d["workspace"])
    for t in (d.get("target") or {}).values() if isinstance(d.get("target"), dict) else []:
        if isinstance(t, dict):
            take(t)
    return out


def _pep508(s):
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", s or "")
    return m.group(1).lower().replace("_", "-") if m else None


def _names_pyproject(text):
    if not tomllib:
        return set()
    try:
        d = tomllib.loads(text)
    except Exception:
        return set()
    out = set()
    p = d.get("project") if isinstance(d.get("project"), dict) else {}
    for s in p.get("dependencies") or []:
        out.add(_pep508(s))
    for v in (p.get("optional-dependencies") or {}).values():
        for s in v or []:
            out.add(_pep508(s))
    poetry = ((d.get("tool") or {}).get("poetry") or {}) if isinstance(d.get("tool"), dict) else {}
    for k in ("dependencies", "dev-dependencies"):
        if isinstance(poetry.get(k), dict):
            out.update(n.lower() for n in poetry[k] if n.lower() != "python")
    return {n for n in out if n}


def _names_requirements(text):
    return {n for n in (_pep508(l) for l in (text or "").splitlines()
                        if l.strip() and not l.strip().startswith(("#", "-"))) if n}


def _names_gomod(text):
    out, block = set(), False
    for l in (text or "").splitlines():
        s = l.split("//")[0].strip()
        if s.startswith("require ("):
            block = True
            continue
        if block and s == ")":
            block = False
            continue
        m = re.match(r"^require\s+(\S+)\s+\S+", s) or (block and re.match(r"^(\S+)\s+v\S+", s))
        if m:
            out.add(m.group(1))
    return out


def package_names(path, text):
    base = os.path.basename(path)
    if base == "package.json":
        return _names_package_json(text)
    if base == "Cargo.toml":
        return _names_cargo(text)
    if base == "pyproject.toml":
        return _names_pyproject(text)
    if base == "go.mod":
        return _names_gomod(text)
    if REQS.search(path):
        return _names_requirements(text)
    return set()


def is_dep_file(path):
    b = os.path.basename(path)
    return b in MANIFESTS or b in LOCKS or bool(REQS.search(path))


def dependency_report(git, base, head):
    """{"files": [changed manifests and lockfiles], "new": [(file, package)], "locks": [lockfiles]}
    between `base` and `head` (host git on the repo). Empty lists when nothing changed."""
    out = {"files": [], "new": [], "locks": []}
    if not (base and head) or base == head:
        return out
    r = git("diff", "--name-only", "--no-renames", f"{base}..{head}")
    if not _ok(r):
        return out
    for path in [p for p in r.stdout.splitlines() if p and is_dep_file(p)][:200]:
        out["files"].append(path)
        if os.path.basename(path) in LOCKS:
            out["locks"].append(path)
            continue
        old = git("show", f"{base}:{path}")
        new = git("show", f"{head}:{path}")
        before = package_names(path, old.stdout) if _ok(old) else set()
        after = package_names(path, new.stdout) if _ok(new) else set()
        out["new"] += [(path, n) for n in sorted(after - before)]
    return out


def dependency_text(rep, builds=()):
    """The result file's Dependencies section, or "" when no dependency file changed."""
    if not rep.get("files"):
        return ""
    lines = ["Changed dependency files: " + ", ".join(f"`{f}`" for f in rep["files"][:30])]
    if rep.get("new"):
        lines.append("")
        lines.append("ASSUMPTION for the owner (new packages, not yet approved by him; check each before merging):")
        lines += [f"- `{n}` (new in `{f}`)" for f, n in rep["new"][:50]]
    if rep.get("locks"):
        on_builder = [b for b in builds or [] if b.get("lock_patch")]
        lines.append("")
        lines.append("Lockfiles changed: " + ", ".join(f"`{f}`" for f in rep["locks"][:20]) + ". " +
                     (f"{len(on_builder)} wk-build --lockfile run(s) brought lockfiles back from the builder."
                      if on_builder else "No wk-build --lockfile run brought them back from the builder: they were "
                                         "regenerated in the sandbox, so treat them as unverified."))
    return "\n".join(lines)
