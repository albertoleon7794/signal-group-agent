"""The build broker: runs the worker's wk-build requests on the builder machine, on the host.

The worker's sandbox has no ssh and never holds dev's key. While a task runs, the dispatcher runs
a Broker thread that watches the task's request dir (<build dir>/<task id>/, the only dir outside
work_dir and the cache the sandbox may write) for <n>.json files written by wk-build, and for each:

  1. checks it: a regular file of bounded size, named <n>.json, with only the known keys; "task"
     is the running task; exactly one of a known preset or a check string (<= 2000 characters);
     bounded mem_gib, jobs and wait_min;
  2. checks the worktree, here on the host: HEAD is the task branch's tip (a commit on the task's
     branch) and the request's head and branch match it. The working tree's state never refuses a
     run: the builder gets the commit HEAD and checks it out fresh (`git worktree add --detach`),
     which is exactly the tree `git archive HEAD` exports, so untracked or uncommitted files in the
     sandbox are simply not part of the build; the result says how many were left out;
  3. probes the builder (a 10 s ssh); when it does not answer and worker.builder_wake is set, wakes
     it (Wake-on-LAN or a configured command; worker/wake.py) and re-probes, bounded. Still
     unreachable means exit 69, so the worker falls back to wk-heavy. Nothing ever suspends it;
  4. makes sure the builder has a clone of the repo (~/work/<repo>; a first-time `git clone` of
     origin over HTTPS, bounded and logged);
  5. runs remote-check from the worktree as dev: `bun remote-check/src/cli.ts run <branch> ...
     --host H --remote-repo work/<repo> --remote-name wk-builder`. The builder remote exists only
     in this process's GIT_CONFIG_* env, never in the owner's .git/config. remote-check fetches
     origin on the builder, pushes the commit to refs/remote-check/<branch> there (our own machine,
     never GitHub; no Claude hook is involved, this is the host) and applies the builder's own
     memory/CPU admission policy;
  6. with "lockfile": true (wk-build --lockfile), after a passing run, fetches the diff of the
     lockfiles the check changed in the builder's worktree (bounded, LOCK_PATCH_MAX) into
     <n>.lock.patch beside the result, for the worker to `git apply` and commit: a dependency
     change resolves on the builder, which has the network;
  7. writes <n>.json, atomically and read-only, into the task's read-only dir (builds/), where
     wk-build reads it and the worker cannot forge it, and logs a "build" line to worker.log.

Requests are handled one at a time; a task's builds never outlive it (stop() stops the local
remote-check; a run already started on the builder finishes there and its log stays in ~/runs).

B9.4 (blue/green): the local remote-check of step 5 runs in its own transient user unit,
wkbuild-<task>-<n>, under worker/bin/wkrun (taskunit.launch, kind "build"): its stdout, stderr and
exit record go to the broker's host-only unit dir (<state dir>/builds/<task>/<n>.out, .err,
.exit.json), and <n>.build.json records the unit, the wall-clock start and time limit, and the result
so far. So a build survives a dispatcher handover: detach() lets go of the unit without signalling
it, and the next leader's broker for the same task adopts it from that record, waits for it and
publishes the result (lock patch included) exactly once. A request whose result is already in the
results dir is never run again. stop() (the task ended) still stops the unit.
"""
import json, os, re, shlex, shutil, signal, stat, subprocess, sys, threading, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "bin"))
import sandboxdots  # noqa: E402  (the sandbox's empty mount points are not changes)
import wake as builder_wake  # noqa: E402  (waking the builder on demand; never suspending it)
import runrec  # noqa: E402  (atomic, fsynced, versioned record writes; B9.4)
import statefmt  # noqa: E402
import taskunit  # noqa: E402  (the build's own unit; B9.4)

PRESETS = ("check", "build", "check-build", "cargo", "clippy", "doc")
REQ_NAME = re.compile(r"^([1-9][0-9]{0,2})\.json$")
REQ_KEYS = {"task", "n", "head", "branch", "wait_min", "preset", "check", "mem_gib", "jobs", "lockfile"}
REQ_MAX_BYTES = 8192
CHECK_MAX = 2000
WAIT_MAX = 240
REQ_MAX = 100                       # requests per task
TAIL_LINES, TAIL_CHARS = 80, 8000
REMOTE_NAME = "wk-builder"
EX_DATAERR, EX_UNAVAILABLE, EX_TIMEOUT = 65, 69, 124
PROBE_TIMEOUT = 20
CLONE_TIMEOUT = 900
# remote-check's own admission wait on the builder (at most 20 min) plus setup, on top of wait_min
RC_SLACK_MIN = 25
GITHUB_SSH = re.compile(r"^(?:git@github\.com:|ssh://git@github\.com/)(.+)$")
SHA = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
# Lockfiles a --lockfile run brings back from the builder (any depth), and the patch's size bound.
# Item 4: an ssh failure that is a connect timeout or an unreachable host (a wake could help), as
# opposed to one that ssh itself reports for another reason (host key, auth, name, config).
SSH_CONNECT_FAIL = re.compile(r"timed out|connection timed out|no route to host|network is unreachable|"
                              r"connection refused|host is down|operation timed out", re.I)
FINGERPRINT = re.compile(r"(SHA256|MD5):[A-Za-z0-9+/=:]+")
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock", "Cargo.lock",
             "go.sum", "poetry.lock", "uv.lock", "Pipfile.lock", "Gemfile.lock", "composer.lock")
LOCK_PATCH_MAX = 8 * 1024 * 1024
UNIT_PREFIX = taskunit.unit_prefix() + "wkbuild-"   # SW_UNIT_PREFIX: smoke runs only
UNIT_BACKSTOP = 5 * 60              # RuntimeMaxSec = the build's time limit + this (no broker to stop it)
TERM_GRACE = 10                     # SIGTERM, then SIGKILL, when a build is stopped
OUT_MAX = 256 * 1024                # how much of a build's stdout/stderr is read back (the tail)


def unit_name(tid, n):
    return f"{UNIT_PREFIX}{tid}-{n}"


def build_record_path(unit_dir, n):
    return os.path.join(unit_dir, f"{n}.build.json")


def _read_tail(path, limit=OUT_MAX):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read().decode("utf-8", "replace")
    except OSError:
        return ""


def stop_units(unit_dir, log=None, tid=None):
    """A recovered task's builds (B9.4): stop every wkbuild unit its records name that still runs
    (SIGTERM, then SIGKILL) and remove the unit dir. Returns the units stopped."""
    stopped = []
    try:
        names = sorted(os.listdir(unit_dir))
    except OSError:
        return stopped
    for name in names:
        m = re.match(r"^([1-9][0-9]{0,2})\.build\.json$", name)
        if not m:
            continue
        try:
            rec = runrec._read(os.path.join(unit_dir, name))
        except statefmt.StateVersionError:
            continue                                     # a newer release's record: not ours to touch
        ur = (rec or {}).get("unit")
        if not isinstance(ur, dict) or not str(ur.get("unit") or "").startswith(UNIT_PREFIX):
            continue
        h = taskunit.Handle.from_record(ur, unit_dir)
        if h.poll() is None and h.alive():
            for sig in (signal.SIGTERM, signal.SIGKILL):
                h.terminate(sig)
                if h.wait(TERM_GRACE if sig == signal.SIGTERM else 5) is not None:
                    break
            stopped.append(h.unit)
            if log:
                log("build-unit-stopped", id=tid, unit=h.unit)
    shutil.rmtree(unit_dir, ignore_errors=True)
    return stopped


def builder_worktree(branch):
    """remote-check's worktree for `branch` on the builder (its safeName rule), relative to $HOME."""
    return "work/wt/" + re.sub(r"^[._]+", "", re.sub(r"[^A-Za-z0-9._-]+", "_", branch))


class Refused(Exception):
    pass


class Detached(Exception):
    """The broker was detached (a handover): the build is left running and no result is written."""


def pending_requests(reqdir, resdir):
    """[(n, mtime)] of this task's wk-build requests that have no result yet, oldest first (finding 8:
    the builder queue depth in task.py health). The broker runs one at a time per task, so the first
    is running or being set up and the rest wait behind it."""
    try:
        names = os.listdir(reqdir)
    except OSError:
        return []
    out = []
    for name in names:
        m = REQ_NAME.match(name)
        if not m or os.path.lexists(os.path.join(resdir, name)):
            continue
        try:
            out.append((int(m.group(1)), os.lstat(os.path.join(reqdir, name)).st_mtime))
        except OSError:
            continue
    return sorted(out)


def queue_depth(per_task, now):
    """status.json's builder_queue from {tid: pending_requests(...)}: the requests running (one per
    task at most) and waiting, and the oldest one's age."""
    running = sum(1 for v in per_task.values() if v)
    waiting = sum(max(0, len(v) - 1) for v in per_task.values())
    oldest = min((t for v in per_task.values() for _n, t in v), default=None)
    return {"running": running, "waiting": waiting,
            "tasks": {tid: [n for n, _t in v] for tid, v in sorted(per_task.items()) if v},
            "oldest_age_s": round(now - oldest) if oldest is not None else None}


def _num(v, lo, hi, integer=False):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (integer and not isinstance(v, int)):
        return False
    return lo < v <= hi if not integer else lo <= v <= hi


def parse_request(raw, n, tid):
    """The request dict, or Refused with a reason."""
    try:
        r = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("the request is not valid JSON")
    if not isinstance(r, dict):
        raise Refused("the request is not a JSON object")
    extra = sorted(set(r) - REQ_KEYS)
    if extra:
        raise Refused("unexpected fields: " + ", ".join(repr(k)[:40] for k in extra[:10]))
    if r.get("task") != tid:
        raise Refused("the request names another task")
    if r.get("n") != n:
        raise Refused("the request number does not match its file name")
    if ("preset" in r) == ("check" in r):
        raise Refused("give exactly one of preset and check")
    if "preset" in r and r["preset"] not in PRESETS:
        raise Refused(f"unknown preset (known: {', '.join(PRESETS)})")
    if "check" in r and (not isinstance(r["check"], str) or not 0 < len(r["check"]) <= CHECK_MAX
                         or "\0" in r["check"]):
        raise Refused(f"check must be a string of 1 to {CHECK_MAX} characters")
    if not isinstance(r.get("head"), str) or not SHA.match(r["head"]):
        raise Refused("head must be the commit sha wk-build saw")
    if not isinstance(r.get("branch"), str):
        raise Refused("branch must be a string")
    if "wait_min" in r and not _num(r["wait_min"], 0, WAIT_MAX):
        raise Refused(f"wait_min must be between 0 and {WAIT_MAX}")
    if "mem_gib" in r and not _num(r["mem_gib"], 0, 64):
        raise Refused("mem_gib must be between 0 and 64")
    if "jobs" in r and not _num(r["jobs"], 1, 64, integer=True):
        raise Refused("jobs must be a whole number from 1 to 64")
    if "lockfile" in r and r["lockfile"] is not True:
        raise Refused("lockfile must be true when given")
    return r


def read_request(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("the request is not a regular file")
        if st.st_size > REQ_MAX_BYTES:
            raise Refused(f"the request is larger than {REQ_MAX_BYTES} bytes")
        return os.read(fd, REQ_MAX_BYTES + 1)
    finally:
        os.close(fd)


def https_url(url):
    """origin's URL as the builder should clone it: GitHub over HTTPS (the builder has no GitHub
    key), other https URLs as they are; None for anything else."""
    m = GITHUB_SSH.match(url or "")
    if m:
        return "https://github.com/" + m.group(1)
    if re.match(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9._/~-]+$", url or ""):
        return url
    return None


def tail(text):
    lines = (text or "").splitlines()[-TAIL_LINES:]
    return "\n".join(lines)[-TAIL_CHARS:]


def write_result(resdir, n, result):
    os.makedirs(resdir, mode=0o755, exist_ok=True)
    p = os.path.join(resdir, f"{n}.json")
    tmp = os.path.join(resdir, f".{n}.json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(result, fh, indent=1)
        fh.write("\n")
    os.chmod(tmp, 0o444)
    os.replace(tmp, p)
    return p


FLAT_REMOTE_CHECK = ""   # no flat tree by default: SW_REMOTE_CHECK or a release's pinned copy (B9.11)


def default_remote_check(env=None):
    """remote-check's cli.ts: SW_REMOTE_CHECK when set (shadow points it at a stub); else, for a release
    start (SW_RELEASE_DIR), the release's own pinned copy (B9.11) when it has one; else the flat tree."""
    env = os.environ if env is None else env
    if env.get("SW_REMOTE_CHECK"):
        return env["SW_REMOTE_CHECK"]
    rel = env.get("SW_RELEASE_DIR")
    if rel:
        p = os.path.join(rel, "tools", "remote-check", "src", "cli.ts")
        if os.path.isfile(p):
            return p
    return FLAT_REMOTE_CHECK


class Broker(threading.Thread):
    """One per running task. `git(*args, cwd=..., check=False)` runs host-side git on the owner's
    repo (dispatch.git, bound to it); `log(event, **kw)` writes worker.log."""

    def __init__(self, tid, repo, main, wt, branch, host, reqdir, resdir, deadline, git, log,
                 bun="bun", remote_check=None, ssh="ssh",
                 safe_dirs=(), poll=2.0, base_env=None, wake=None, wake_sleep=None, unit_dir=None, health=None,
                 python=None):
        super().__init__(name=f"broker-{tid}", daemon=True)
        self.tid, self.repo, self.main, self.wt, self.branch = tid, repo, main, wt, branch
        self.host, self.reqdir, self.resdir, self.deadline = host, reqdir, resdir, deadline
        self.git, self.log = git, log
        self.bun, self.remote_check, self.ssh = bun, remote_check or default_remote_check(), ssh
        self.safe_dirs, self.poll = list(safe_dirs), poll
        self.base_env = base_env if base_env is not None else os.environ
        self.wake, self.wake_sleep = wake, wake_sleep      # worker.builder_wake (parsed), or None
        self.last_probe = None                              # (returncode, stderr) of the last failed probe
        self.done, self.results = set(), []
        if not unit_dir:
            raise ValueError("a host-only unit dir is needed (B9.4: <state dir>/builds/<task>)")
        self.unit_dir = unit_dir                           # host only: unit records, out/err/exit files
        self.health = health                               # () -> {"ok", "reason"}: the user manager (usermgr)
        self.python = python
        self._halt = threading.Event()
        self._detached = threading.Event()
        self._unit = None                                  # taskunit.Handle of the build running now
        self._build_end = None
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- loop
    def run(self):
        while not self._halt.is_set():
            try:
                self.scan()
            except Exception as e:                       # never let the thread die silently
                self.log("build-broker-error", id=self.tid, error=str(e)[:300])
            self._halt.wait(self.poll)

    def stop(self, timeout=15):
        """The task ended: stop the build that runs (its unit gets SIGTERM; the request gets an
        "interrupted" result) and end the thread."""
        self._halt.set()
        with self._lock:
            h = self._unit
        if h is not None:
            h.terminate(signal.SIGTERM)
        if self.is_alive():
            self.join(timeout)

    def detach(self, timeout=5):
        """B9.4, a handover: end the thread without touching the build's unit and without writing its
        result; the next leader's broker adopts it from <n>.build.json. After this returns no new unit
        is launched by this broker (the launch and its record happen under the same lock)."""
        with self._lock:
            self._detached.set()
            self._halt.set()
        if self.is_alive():
            self.join(timeout)
        return self.is_alive()

    def busy_left(self):
        """Seconds a running build may still take (its own time limit), or None when none runs."""
        with self._lock:
            if self._unit is None or self._build_end is None:
                return None
            return max(0.0, self._build_end - time.monotonic())

    def scan(self):
        try:
            names = os.listdir(self.reqdir)
        except OSError:
            return
        todo = sorted((int(m.group(1)), n) for n in names if (m := REQ_NAME.match(n)))
        for n, name in todo:
            if self._halt.is_set():
                return
            if n in self.done:
                continue
            self.done.add(n)
            if os.path.lexists(os.path.join(self.resdir, name)):
                self.known_result(n)                         # B9.4: answered before a handover: never again
                continue
            self.handle(n, os.path.join(self.reqdir, name))

    def known_result(self, n):
        """A result written before this broker started (by the leader before a handover): counted in
        self.results for the report, never run again; its unit record, if one is left, is removed."""
        try:
            with open(os.path.join(self.resdir, f"{n}.json"), encoding="utf-8") as fh:
                res = json.load(fh)
            if isinstance(res, dict):
                self.results.append(res)
        except (OSError, ValueError):
            pass
        self.drop_record(n)

    # ------------------------------------------------------------- unit records (B9.4)
    def load_record(self, n):
        try:
            rec = runrec._read(build_record_path(self.unit_dir, n))
        except statefmt.StateVersionError as e:
            self.log("build-record-unreadable", id=self.tid, n=n, error=str(e)[:300])
            return None
        if not rec or rec.get("n") != n or rec.get("task") != self.tid or not isinstance(rec.get("unit"), dict) \
                or rec["unit"].get("unit") != unit_name(self.tid, n) or not isinstance(rec.get("res"), dict):
            return None
        return rec

    def drop_record(self, n):
        """The unit record and then the unit's files (out, err, exit record, env file): the result has
        what is kept of them (the tail)."""
        for p in (build_record_path(self.unit_dir, n), *taskunit.paths(self.unit_dir, str(n), "build").values()):
            try:
                os.unlink(p)
            except OSError:
                pass

    # ------------------------------------------------------------- one request
    def handle(self, n, path):
        rec = self.load_record(n)
        if rec is not None:                                  # B9.4: a build left running by a handover
            return self.adopt(n, rec)
        t0 = time.time()
        res = {"n": n, "task": self.tid, "branch": self.branch, "started": _iso(t0)}
        req = {}
        try:
            if len(self.done) > REQ_MAX:
                raise Refused(f"more than {REQ_MAX} build requests in one task")
            req = parse_request(read_request(path), n, self.tid)
            res["check"] = ("preset " + req["preset"]) if "preset" in req else req["check"]
            res["sha"], left_out = self.check_tree(req)
            if left_out:
                res["left_out"] = left_out
            if not self.host:
                res.update(status="unreachable", exit=EX_UNAVAILABLE,
                           message="no builder is configured (worker.builder_host): run the check locally "
                                   "with wk-heavy")
            elif not (up := self.probe_or_wake())[0]:
                res.update(status="unreachable", exit=EX_UNAVAILABLE, wake=up[1],
                           message=(f"builder unreachable ({self.host}; {up[1]}): it is not always on. Run the "
                                    "check locally with wk-heavy instead, and say so in the report.") if len(up) < 3
                           else (f"builder ssh failed ({self.host}; {up[1]}). Run the check locally with wk-heavy "
                                 "instead, and say so in the report (the owner needs to fix the ssh setup)."))
            else:
                if up[1] != "up":
                    res["wake"] = up[1]
                self.ensure_clone()
                res.update(self.remote_run(req, n, res))
                if req.get("lockfile") and res.get("status") == "passed":
                    res.update(self.fetch_lock_patch(n))
        except Detached:
            self.log("build-handed-over", id=self.tid, n=n)
            return
        except Refused as e:
            res.update(status="refused", exit=EX_DATAERR, message=str(e))
        except OSError as e:
            res.update(status="refused", exit=EX_DATAERR, message=f"cannot read the request: {e.strerror}")
        except Unavailable as e:
            res.update(status="unreachable", exit=EX_UNAVAILABLE, message=str(e))
        except BrokerError as e:
            res.update(status="error", exit=1, message=str(e))
        self.publish(n, res, t0)

    def publish(self, n, res, t0):
        """Write the result (atomic, read-only), then drop the unit record: a crash between the two
        leaves a record whose result exists, which the next broker only removes (known_result)."""
        adopted = res.pop("_adopted", False)
        if self._detached.is_set():                          # a handover: the next leader publishes it
            self.log("build-handed-over", id=self.tid, n=n)
            return
        res["finished"] = _iso(time.time())
        write_result(self.resdir, n, res)
        self.drop_record(n)
        self.results.append(res)
        self.log("build", id=self.tid, n=n, status=res.get("status"), exit=res.get("exit"),
                 run_id=res.get("run_id"), sha=res.get("sha"), check=(res.get("check") or "")[:200],
                 message=(res.get("message") or "")[:300], seconds=round(time.time() - t0),
                 **({"adopted": True} if adopted else {}))

    def adopt(self, n, rec):
        """B9.4: the unit record of a build the previous leader left running (or that ended after it
        let go): follow it to its end under its own wall-clock limit and publish the result once."""
        h = taskunit.Handle.from_record(rec["unit"], self.unit_dir)
        res, t0 = dict(rec["res"]), float(rec.get("started_wall") or time.time())
        end = time.monotonic() + (t0 + float(rec.get("limit_s") or 0) - time.time())
        self.log("build-adopted", id=self.tid, n=n, unit=h.unit, pid=h.pid)
        try:
            res.update(self.follow(h, end, rec.get("command") or [], float(rec.get("limit_s") or 0)))
            if rec.get("lockfile") and res.get("status") == "passed":
                res.update(self.fetch_lock_patch(n))
        except Detached:
            self.log("build-handed-over", id=self.tid, n=n)
            return
        res["_adopted"] = True
        self.publish(n, res, t0)

    def check_tree(self, req):
        """The commit to run (the branch tip), or Refused."""
        def out(*a):
            r = self.git(*a, cwd=self.wt, check=False)
            return r.stdout.strip() if r.returncode == 0 else ""
        cur = out("symbolic-ref", "--quiet", "--short", "HEAD")
        if cur != self.branch:
            raise Refused(f"the worktree is not on the task branch {self.branch} (it is on {cur or 'a detached HEAD'})")
        if req.get("branch") != self.branch:
            raise Refused(f"the request is for branch {req.get('branch')!r}, not the task branch {self.branch}")
        head = out("rev-parse", "HEAD")
        tip = out("rev-parse", "--verify", "--quiet", "refs/heads/" + self.branch)
        if not head or head != tip:
            raise Refused("HEAD is not the tip of the task branch")
        if req["head"] != head:
            raise Refused(f"HEAD moved since wk-build ran (now {head[:12]}); run wk-build again")
        r = self.git("status", "--porcelain", "--untracked-files=normal", cwd=self.wt, check=False)
        lines = sandboxdots.filter_status(self.wt, r.stdout) if r.returncode == 0 else []
        untracked = sum(1 for l in lines if l.startswith("??"))
        note = (f"built the committed HEAD only (a clean export, as git archive HEAD gives): left out "
                f"{len(lines) - untracked} uncommitted and {untracked} untracked path(s)") if lines else ""
        return head, note

    # ------------------------------------------------------------- the builder
    def _ssh(self, cmd, timeout):
        argv = [self.ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self.host, cmd]
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                                  env=self.env())
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(argv, 124, "", "timed out")
        except OSError as e:
            return subprocess.CompletedProcess(argv, 127, "", str(e))

    def probe(self):
        r = self._ssh("true", PROBE_TIMEOUT)
        self.last_probe = None if r.returncode == 0 else (r.returncode, r.stderr or "")
        return r.returncode == 0

    def ssh_error(self):
        """ssh's own error line from the last failed probe (its last non-empty stderr line, trimmed, key
        fingerprints masked), or ''."""
        lines = [ln.strip() for ln in (self.last_probe or (0, ""))[1].splitlines() if ln.strip()]
        return FINGERPRINT.sub(r"\1:<fingerprint>", lines[-1])[:200] if lines else ""

    def probe_or_wake(self):
        """(up, note), or (False, note, "ssh") when ssh failed for a reason other than reaching the host (a
        host key, auth or name error: no wake would help, so none is tried). Otherwise: probe; when down
        and worker.builder_wake is set, wake it and wait (bounded). The note carries ssh's own error line."""
        kw = {"sleep": self.wake_sleep} if self.wake_sleep else {}
        if self.probe():
            return True, "up"
        line = self.ssh_error()
        if line and self.last_probe[0] != 124 and not SSH_CONNECT_FAIL.search(line):
            return False, f"ssh exited {self.last_probe[0]}: {line}", "ssh"
        first = [False]                                     # the probe above, so the builder is not probed twice
        up, note = builder_wake.wake_and_wait(lambda: first.pop() if first else self.probe(), self.wake,
                                              log=lambda ev, **k: self.log(ev, id=self.tid, **k),
                                              halted=self._halt.is_set, **kw)
        line = self.ssh_error() if not up else ""
        return up, note + (f"; ssh said: {line}" if line else "")

    def fetch_lock_patch(self, n):
        """Bring back the lockfiles the check changed in the builder's worktree, as <n>.lock.patch in the
        results dir (read-only). Bounded; an empty diff is reported as such."""
        wt = '"$HOME"/' + shlex.quote(builder_worktree(self.branch))
        specs = " ".join(shlex.quote(f":(glob)**/{f}") for f in LOCKFILES)
        r = self._ssh(f"cd {wt} && git diff --binary -- {specs} | head -c {LOCK_PATCH_MAX + 1}", PROBE_TIMEOUT * 3)
        if r.returncode != 0:
            return {"lock_patch": None, "message": "could not read the lockfile diff on the builder: "
                                                   + (r.stderr or "").strip()[-300:]}
        patch = r.stdout or ""
        if not patch.strip():
            return {"lock_patch": None, "message": "the check changed no lockfile on the builder"}
        if len(patch.encode()) > LOCK_PATCH_MAX:
            return {"lock_patch": None, "message": f"the lockfile diff is larger than {LOCK_PATCH_MAX} bytes"}
        os.makedirs(self.resdir, mode=0o755, exist_ok=True)
        p = os.path.join(self.resdir, f"{n}.lock.patch")
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(patch)
        os.chmod(tmp, 0o444)
        os.replace(tmp, p)
        files = re.findall(r"^diff --git a/(\S+) ", patch, re.M)
        return {"lock_patch": p, "lock_files": files[:50]}

    def remote_repo(self):
        return "work/" + self.repo

    def ensure_clone(self):
        r = self.git("remote", "get-url", "origin", cwd=self.main, check=False)
        url = https_url(r.stdout.strip()) if r.returncode == 0 else None
        d = '"$HOME"/' + shlex.quote(self.remote_repo())
        if url:
            clone = (f"mkdir -p \"$(dirname {d})\" && rm -rf {d}.wk-clone && "
                     f"timeout {CLONE_TIMEOUT - 30} git clone --quiet -- {shlex.quote(url)} {d}.wk-clone && "
                     f"mv {d}.wk-clone {d} && echo cloned")
        else:
            clone = "echo 'no https origin URL to clone' >&2; exit 3"
        cmd = f"if [ -d {d}/.git ]; then echo present; else {clone}; fi"
        r = self._ssh(cmd, CLONE_TIMEOUT)
        if r.returncode != 0:
            raise BrokerError(f"could not set up the clone ~/{self.remote_repo()} on the builder: "
                              f"{(r.stderr or r.stdout).strip()[-400:]}")
        if "cloned" in r.stdout:
            self.log("builder-clone", id=self.tid, repo=self.repo, url=url, path="~/" + self.remote_repo())

    def env(self):
        keep = ("HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "SSH_AUTH_SOCK", "TERM")
        env = {k: self.base_env[k] for k in keep if k in self.base_env}
        pairs = [("safe.directory", d) for d in [self.main, *self.safe_dirs]]
        pairs.append((f"remote.{REMOTE_NAME}.url", f"{self.host}:{self.remote_repo()}"))
        env["GIT_CONFIG_COUNT"] = str(len(pairs))
        for i, (k, v) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
        env.update(GIT_TERMINAL_PROMPT="0")
        return env

    def time_limit(self, wait):
        """Seconds remote-check may take: the wait, plus its admission wait on the builder and
        setup, never past the broker's deadline (the task's end plus the build extension)."""
        return min((wait + RC_SLACK_MIN) * 60, self.deadline - time.monotonic())

    def remote_run(self, req, n, res_so_far):
        left_min = (self.deadline - time.monotonic()) / 60
        wait = min(float(req.get("wait_min") or 60), left_min - 2)
        if wait < 1:
            raise Refused("too little of the task's time is left for a builder run")
        if not self.remote_check:
            raise Refused("no remote-check is configured (set SW_REMOTE_CHECK, or pin one in the release)")
        argv = [self.bun, self.remote_check, "run", self.branch]
        argv += ["--preset", req["preset"]] if "preset" in req else ["--check", req["check"]]
        argv += ["--host", self.host, "--remote-repo", self.remote_repo(), "--remote-name", REMOTE_NAME,
                 "--max-wait-min", f"{wait:g}", "--tail", str(TAIL_LINES)]
        if "mem_gib" in req:
            argv += ["--mem-gib", f"{req['mem_gib']:g}"]
        if "jobs" in req:
            argv += ["--jobs", str(req["jobs"])]
        limit = max(self.time_limit(wait), 1)
        if self.health is not None:                         # B9.1's check: never launch into a sick manager
            um = self.health()
            if not um.get("ok"):
                raise Unavailable(f"the build unit was not started: {um.get('reason')}. Run the check locally "
                                  "with wk-heavy instead, and say so in the report")
        with self._lock:                                    # the launch and its record, or neither (detach)
            if self._halt.is_set():
                if self._detached.is_set():
                    raise Detached()
                raise BrokerError("the task ended before the build started")
            started = time.time()
            try:
                h = taskunit.launch(str(n), argv, self.wt, self.env(), None, self.unit_dir, limit,
                                    python=self.python, description=f"The agent wk-build {self.tid} #{n}",
                                    unit=unit_name(self.tid, n), kind="build",
                                    runtime_max=int(limit + UNIT_BACKSTOP))
            except (taskunit.LaunchError, OSError) as e:
                raise BrokerError(f"cannot run remote-check: {e}")
            self._unit, self._build_end = h, time.monotonic() + limit   # busy_left() from the launch on
            try:
                runrec._write(build_record_path(self.unit_dir, n),
                              {"n": n, "task": self.tid, "unit": h.to_record(), "started_wall": started,
                               "limit_s": limit, "command": argv[2:], "lockfile": bool(req.get("lockfile")),
                               "res": res_so_far})
            except (OSError, TypeError, ValueError) as e:     # it runs; only a handover could not adopt it
                self.log("build-record-error", id=self.tid, n=n, error=str(e)[:300])
        self.log("build-unit-started", id=self.tid, n=n, unit=h.unit, pid=h.pid)
        return self.follow(h, time.monotonic() + limit, argv[2:], limit)

    def follow(self, h, end, command, limit):
        """Wait for the build unit `h` until the monotonic `end`; its result fields. Raises Detached when
        the broker is detached meanwhile (the unit is left running). At the limit, or once stop() asked,
        the unit is stopped (SIGTERM, then SIGKILL after TERM_GRACE s)."""
        with self._lock:
            self._unit, self._build_end = h, end
        ended, timed_out, term_at = None, False, None
        try:
            while True:
                if self._detached.is_set():
                    raise Detached()
                now = time.monotonic()
                if self._halt.is_set() or now >= end:
                    timed_out = timed_out or (not self._halt.is_set() and now >= end)
                    if term_at is None:
                        h.terminate(signal.SIGTERM if self._halt.is_set() else signal.SIGKILL)
                        term_at = now
                    elif now - term_at >= TERM_GRACE:
                        h.terminate(signal.SIGKILL)
                        term_at = now
                ended = h.wait(0.5)
                if ended is not None:
                    break
        finally:
            with self._lock:
                self._unit, self._build_end = None, None
        out, err = _read_tail(h.files["stream"]), _read_tail(h.files["err"])   # removed once published
        code = None if timed_out else taskunit_code(ended)
        m = re.search(r"started (\S+) on ", err or "")
        res = {"run_id": m.group(1) if m else None, "tail": tail(out), "command": list(command)}
        if ended.get("error") and code is None and not timed_out:
            if self._halt.is_set():
                return dict(res, status="interrupted", exit=EX_TIMEOUT, message="the task ended during the build")
            return dict(res, status="error", exit=1,
                        message=f"the build unit {h.unit} ended without a result ({ended['error'][:200]})")
        if code is None:
            return dict(res, status="timeout", exit=EX_TIMEOUT,
                        message=f"no result within {limit / 60:.0f} min; the run may continue on the builder")
        if self._halt.is_set() and code < 0:
            return dict(res, status="interrupted", exit=EX_TIMEOUT, message="the task ended during the build")
        if "builder unreachable" in (err or "") and not res["run_id"]:
            return dict(res, status="unreachable", exit=EX_UNAVAILABLE,
                        message=f"builder unreachable ({self.host}); run the check locally with wk-heavy")
        if not res["run_id"]:
            return dict(res, status="error", exit=code if code > 0 else 1,
                        message="remote-check failed before the check started: " + tail(err)[-600:])
        if code == EX_TIMEOUT:
            return dict(res, status="timeout", exit=code,
                        message="still waiting or running on the builder after the time limit")
        return dict(res, status="passed" if code == 0 else "failed", exit=code)


class BrokerError(Exception):
    pass


class Unavailable(BrokerError):
    """The build could not start for a reason on this host (B9.4: the user manager): exit 69, so the
    worker runs the check locally with wk-heavy, as for an unreachable builder."""


def taskunit_code(rec):
    """The exit code from wkrun's exit record, as Popen gave it: negative for a signal; None if unknown."""
    if not rec:
        return None
    if isinstance(rec.get("code"), int):
        return rec["code"]
    try:
        return -signal.Signals[rec.get("signal")].value
    except (KeyError, TypeError):
        return None


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
