#!/usr/bin/env python3
"""Real-systemd smoke of the B9 blue/green harness (design: "Real systemd smoke"). Run by hand, as dev, never
from the test suite:

  SW_REAL_SYSTEMD=1 python3 -I tools/smoke_systemd.py [--task-seconds 150] [--keep-going] [--allow-degraded]
  python3 -I tools/smoke_systemd.py --plan      (prints the phases and the guard self-check; touches nothing)

It builds a throwaway sandbox (tests/worker_common.WorkerHome: temp HOME, agent home and data, a work_dir repo, fake
claude/gh/ssh/bun, fake /proc load files) under /var/tmp/dev-b9-smoke-XXXX, and runs against the REAL user
manager, with every unit named under a random `smoke<hex>-` prefix (SW_UNIT_NAME, SW_UNIT_PREFIX), so nothing
can match signal-worker, wktask-* or wkbuild-*:

  1 `worker-deploy --bootstrap A` (A = HEAD): build, persistent unit (in $XDG_RUNTIME_DIR/systemd/user, with a
    drop-in pointing every dir at the sandbox), start, epoch 1;
  2 a fake task (~task-seconds) that also runs a wk-build (fake remote-check that sleeps): wktask/wkbuild units;
  3 release B: A plus an empty signed-off commit on the throwaway branch local/b9-smoke-b;
  4 `worker-deploy B`: gates, SIGUSR1 handover, blue exits 0 (handover), the unit restarts on B, epoch + 1, the
    task and its build adopted, the task recorded exactly once;
  5 `worker-deploy --rollback` while a second task runs: the same checks, back on A;
  6 a refused handover: a task held in its result step (a slow core.fsmonitor hook), SW_HANDOVER_DEFER_SECONDS
    small; worker-deploy B must exit 3 with A still leading at the same epoch and pid.
  7 `systemctl --user stop` of the sandbox unit: inactive/dead, MainPID 0, no process left in its cgroup and no
    sandbox dispatch.py left anywhere (KillMode=mixed). 4 and 5 check the same after each handover's restart;
  8 worker/supervisor.py's start path (Supervisor.start_dispatcher, systemctl --user start on a B9 install) in a
    child whose env is the sandbox and SW_UNIT_NAME the sandbox unit; a new dispatcher must lead;
  9 `worker-deploy --relaunch --execute` (small SW_RELAUNCH_* timeouts, every home/data/state dir in the sandbox):
    the RELAUNCH notice lands in the sandbox data dir, the smoke writes the fake relaunch-ready, and the printed
    restart step (/exit, signal-agent-start) appears. Nothing restarts, signals or execs a session.

Step 0 refuses before anything is created when the user manager is not "running" (degraded: some unit failed;
--allow-degraded accepts that) or usermgr.py's checks fail. guard_unit() refuses any unit name without this
run's random prefix (signal-worker, the supervisor, anything else) before every stop, kill and start the smoke
issues itself, and the supervisor child re-checks it.

Cleanup always runs (finally, and on SIGINT/SIGTERM/SIGHUP): every `<prefix>*` unit stopped and reset, the unit
file and drop-in removed (one daemon-reload), the throwaway branch deleted, the sandbox removed. It never
touches signal-worker, the supervisor, any wktask-*/wkbuild-* unit, ~/.signal-agent* or a shared config tree.
Exit 0 when every check passed, 1 otherwise; the last lines are the report and a PHASE table (PASS, FAIL or NOT
RUN per phase)."""
import argparse, calendar, json, os, re, secrets, shutil, signal, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
TESTS = os.path.join(REPO, "tests")
ORIG = dict(os.environ)                       # the caller's env: git signing, the real systemctl
BRANCH_B = "local/b9-smoke-b"
WK_BUILD = os.path.join(REPO, "worker", "bin", "wk-build")
T0 = time.monotonic()

FAKE_CLAUDE = r'''#!/usr/bin/python3
# The smoke's claude: streams `lines` lines over `seconds`, optionally runs one wk-build, optionally leaves a
# slow core.fsmonitor hook so the dispatcher's result step (git status) is held. Notes every step with its pid.
import json, os, subprocess, sys, time
LOG = @LOG@
args = sys.argv[1:]
s = {}
if "--settings" in args:
    with open(args[args.index("--settings") + 1]) as fh:
        s = json.load(fh)
sys.stdin.read()
senv = s.get("env") or {}
tid = senv.get("WK_TASK_ID") or os.path.basename(os.getcwd())
try:
    with open(os.path.join(LOG, tid + ".plan.json")) as fh:
        plan = json.load(fh)
except (OSError, ValueError):
    plan = {}
def note(msg):
    with open(os.path.join(LOG, tid + ".events"), "a") as fh:
        fh.write(json.dumps({"t": time.time(), "pid": os.getpid(), "msg": msg}) + "\n")
note("start")
secs, n = float(plan.get("seconds", 120)), int(plan.get("lines", 24))
build = None
for i in range(n):
    if plan.get("build") and i == 1:
        with open("built.txt", "w") as fh:
            fh.write("x\n")
        subprocess.run(["git", "add", "built.txt"], check=True)
        subprocess.run(["git", "-c", "user.name=W", "-c", "user.email=w@x", "-c", "commit.gpgsign=false", "commit",
                        "-q", "-s", "-m", "Build me"], check=True)
        env = dict(os.environ)
        env.update({k: v for k, v in senv.items() if k.startswith("WK_")})
        env.update(WK_BUILD_POLL_SECONDS="1")
        build = subprocess.Popen([sys.executable, "-B", @WK_BUILD@, "--preset", "check"], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        note("build-requested")
    print(f"progress {i + 1}/{n} of {tid}", flush=True)
    note(f"line {i + 1}")
    time.sleep(secs / n)
if build:
    out, err = build.communicate(timeout=900)
    with open(os.path.join(LOG, tid + ".build.json"), "w") as fh:
        json.dump({"code": build.returncode, "out": out[-2000:], "err": err[-2000:]}, fh)
    note(f"build-exit {build.returncode}")
if plan.get("fsmonitor"):
    subprocess.run(["git", "config", "core.fsmonitor", plan["fsmonitor"]], check=False)
    note("fsmonitor-set")
note("end")
print("Changed README. Branch worker/x. Commit abc1234 Fix it. Tests: 3 passed. Nothing blocked.", flush=True)
'''

FAKE_BUN = """#!/bin/sh
echo "$(date +%s) $*" >> @DIR@/bun-calls
echo $$ > @DIR@/bun-pid
echo 'remote-check: started RUN-7 on h (log ~/runs/RUN-7.log)' >&2
sleep "$(cat @DIR@/bun-seconds 2>/dev/null || echo 60)"
echo 'all 12 tests passed'
echo '[RUN-7] exit=0'
exit 0
"""
FAKE_SSH = "#!/bin/sh\necho \"$*\" >> @DIR@/ssh-calls\nexit 0\n"
SLOW_FSMONITOR = ("#!/bin/sh\necho \"$(date +%s) $*\" >> @DIR@/fsmonitor-calls\n"
                  "[ -e @DIR@/fsmonitor-held ] && exit 1\ntouch @DIR@/fsmonitor-held\nsleep @SECS@\nexit 1\n")  # once


def ts():
    return f"{time.monotonic() - T0:7.1f}s"


def say(msg):
    print(f"[{ts()}] {msg}", flush=True)


def run(argv, timeout=60, env=None, cwd=None):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env or ORIG, cwd=cwd,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(argv, 124, e.stdout or "", f"timed out after {timeout} s")


def ctl(*args, timeout=60):
    """The REAL systemctl --user (never the fixture's fake), with the caller's env."""
    return run(["systemctl", "--user", "--no-pager", *args], timeout=timeout)


def read_json(p):
    try:
        with open(p) as fh:
            v = json.load(fh)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def wait_for(pred, timeout, poll=0.5):
    end = time.monotonic() + timeout
    while True:
        v = pred()
        if v:
            return v
        if time.monotonic() >= end:
            return v
        time.sleep(poll)


# ---------------------------------------------------------------------- guards (pure; tests/test_smoke_guards.py)
PREFIX_RE = re.compile(r"smoke[0-9a-f]{6}-")
LIVE_UNITS = ("signal-worker", "signal-worker-supervisor")     # never a target, whatever the prefix says
SANDBOX_KEYS = ("HOME", "SIGNAL_AGENT_HOME", "SIGNAL_AGENT_DATA", "SW_STATE_DIR")
PHASES = (("0", "user manager health"), ("1", "bootstrap A"), ("2", "task with a wk-build"),
          ("4", "deploy B (handover)"), ("5", "rollback (handover)"), ("6", "refused handover"),
          ("7", "stop: no leftover (KillMode=mixed)"), ("8", "supervisor systemctl start"),
          ("9", "worker-deploy --relaunch --execute"), ("C", "cleanup"))


class GuardError(RuntimeError):
    pass


def guard_unit(name, prefix):
    """The unit name without `.service`, only when it is a sandbox unit: `prefix` is a smoke prefix and the name
    starts with it, has something after it and no glob or path characters. Raises GuardError otherwise, so nothing
    this smoke starts, stops or kills can be signal-worker, the supervisor, or any unit without the prefix."""
    if not isinstance(prefix, str) or not PREFIX_RE.fullmatch(prefix):
        raise GuardError(f"refused: {prefix!r} is not a smoke prefix (smoke<hex6>-)")
    base = name[:-len(".service")] if isinstance(name, str) and name.endswith(".service") else name
    if not isinstance(base, str) or not base.startswith(prefix) or len(base) == len(prefix) \
            or re.search(r"[*?\[\]/\s\\]", base) or base in LIVE_UNITS:
        raise GuardError(f"refused: unit {name!r} is not a sandbox unit (prefix {prefix})")
    return base


def sandbox_violations(env, sb, keys=SANDBOX_KEYS):
    """[(key, value)] of `keys` whose value is missing or not inside the sandbox `sb` (resolved)."""
    root = os.path.realpath(sb)
    bad = []
    for k in keys:
        v = env.get(k)
        if not v or not os.path.realpath(os.path.expanduser(v)).startswith(root + os.sep):
            bad.append((k, v))
    return bad


def health_verdict(um, allow_degraded=False):
    """(ok, why) from usermgr.check()'s dict: refuse when it is not ok, and when the manager is degraded (some unit
    failed) unless allow_degraded."""
    um = um or {}
    if not um.get("ok"):
        return False, um.get("reason") or "usermgr gave no answer"
    if um.get("state") != "running" and not allow_degraded:
        return False, (f"the user manager is {um.get('state')!r} ({um.get('failed')} failed unit(s)); look at "
                       "`systemctl --user --failed`, or pass --allow-degraded")
    return True, um.get("reason") or "ok"


def judge_unit(f, expect):
    """Problems (strings) with a unit's facts `f` after a stop (`expect="stopped"`) or a handover (`"handover"`).
    f: ActiveState, SubState, MainPID, ControlGroup, cgroup (list of (pid, start ticks)), main_start, dispatchers
    (pids of sandbox dispatch.py processes), old_pids (earlier dispatcher pids), old_alive (those still alive)."""
    out = []
    a, s, main = f.get("ActiveState"), f.get("SubState"), f.get("MainPID") or 0
    cg = f.get("cgroup") or []
    if f.get("old_alive"):
        out.append(f"old dispatcher pid(s) still alive: {f['old_alive']}")
    if expect == "stopped":
        if (a, s) != ("inactive", "dead"):
            out.append(f"unit is {a}/{s}, not inactive/dead")
        if main:
            out.append(f"MainPID {main} after the stop")
        if cg:
            out.append(f"{len(cg)} process(es) left in {f.get('ControlGroup') or 'its cgroup'}: {[p for p, _ in cg]}")
        if f.get("dispatchers"):
            out.append(f"sandbox dispatch.py still running: {f['dispatchers']}")
    else:
        if (a, s) != ("active", "running"):
            out.append(f"unit is {a}/{s}, not active/running")
        if not main or main in (f.get("old_pids") or []):
            out.append(f"MainPID {main} is not a new dispatcher")
        if not (f.get("ControlGroup") or "").endswith(".service"):
            out.append(f"ControlGroup {f.get('ControlGroup')!r} is not the unit's")
        ms = f.get("main_start")
        older = [p for p, st in cg if p != main and (ms is None or st is None or st < ms)]
        if older:
            out.append(f"process(es) older than the new dispatcher left in the cgroup: {older}")
        extra = [p for p in (f.get("dispatchers") or []) if p != main]
        if extra:
            out.append(f"orphaned sandbox dispatch.py: {extra}")
    return out


def phase_table(results, err_phase=None):
    """Lines of the per-phase PASS/FAIL table. results: (phase, step, ok, detail); err_phase: the phase an
    exception stopped in (FAIL even without a failed check)."""
    lines = [f"{'phase':<5} {'result':<7} {'checks':>6}  what"]
    for pid, what in PHASES:
        rs = [ok for ph, _, ok, _ in results if ph == pid]
        res = ("FAIL" if (rs and not all(rs)) or pid == err_phase else "PASS" if rs else "NOT RUN")
        lines.append(f"{pid:<5} {res:<7} {len(rs):>6}  {what}")
    return lines


def proc_start(pid):
    """The start time (clock ticks since boot) of a live pid, else None."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return int(fh.read().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        return None


def cgroup_pids(cgroup):
    """[(pid, start)] of every process in the cgroup (and its children); [] when it has none or is gone."""
    if not cgroup:
        return []
    out = []
    for d, _, files in os.walk("/sys/fs/cgroup" + cgroup):
        if "cgroup.procs" in files:
            try:
                with open(os.path.join(d, "cgroup.procs")) as fh:
                    out += [(int(x), proc_start(int(x))) for x in fh.read().split()]
            except (OSError, ValueError):
                pass
    return out


def sandbox_dispatchers(sb):
    """pids whose command line runs a dispatch.py inside the sandbox."""
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/cmdline", "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if "dispatch.py" in cmd and sb + "/" in cmd:
            out.append(int(d))
    return out


# Runs worker/supervisor.py's start path in a child with the sandbox env only; it re-checks the guard itself.
SUPERVISOR_DRIVER = r'''
import json, os, re, sys
worker, unit, prefix, sb, unit_dir = sys.argv[1:6]
sys.path.insert(0, worker)
import supervisor
p = supervisor.Paths()
root = os.path.realpath(sb) + os.sep
bad = []
if supervisor.UNIT != unit or not re.fullmatch(r"smoke[0-9a-f]{6}-", prefix) or not unit.startswith(prefix):
    bad.append(f"supervisor.UNIT is {supervisor.UNIT!r}")
bad += [f"{k} {getattr(p, k)}" for k in ("home", "data", "state") if not os.path.realpath(getattr(p, k)).startswith(root)]
if p.start_override or p.systemctl != "systemctl":
    bad.append("SW_SUPERVISOR_START or SW_SYSTEMCTL is set")
if os.path.dirname(p.unit_file) != unit_dir or not p.b9():
    bad.append(f"not the persistent sandbox unit file: {p.unit_file}")
if bad:
    print(json.dumps({"ok": False, "why": "guard: " + "; ".join(bad)}))
    sys.exit(2)
ok, why = supervisor.Supervisor(p).start_dispatcher()
print(json.dumps({"ok": ok, "why": why, "unit": supervisor.UNIT, "unit_file": p.unit_file}))
'''


class Smoke:
    def __init__(self, a):
        self.a = a
        self.prefix = "smoke" + secrets.token_hex(3) + "-"
        assert re.fullmatch(r"smoke[0-9a-f]{6}-", self.prefix)
        self.unit = self.prefix + "signal-worker"
        self.unit_dir = os.path.join(ORIG.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}", "systemd", "user")
        self.made_unit_dir = False
        self.unit_written = False
        self.branch_sha = None
        self.base = None
        self.h = None
        self.results = []                         # (step, ok, detail)
        self.timings = {}
        self.cleaned = False
        self.phase = "0"                          # the PHASES id the checks below are filed under
        self.old_pids = set()                     # every dispatcher pid that led before the current one

    # ------------------------------------------------------------------ bookkeeping
    def check(self, step, ok, detail=""):
        self.results.append((self.phase, step, bool(ok), detail))
        say(f"{'PASS' if ok else 'FAIL'} {step}: {detail}")
        if not ok and not self.a.keep_going:
            raise RuntimeError(f"check failed: {step}: {detail}")
        return ok

    def units(self):
        r = ctl("list-units", self.prefix + "*", "--all", "--plain", "--no-legend", timeout=30)
        return [ln.split()[0] for ln in r.stdout.splitlines() if ln.strip() and ln.split()[0].startswith(self.prefix)]

    # ------------------------------------------------------------------ preflight
    def preflight(self):
        if ORIG.get("SW_REAL_SYSTEMD") != "1":
            sys.exit("refused: set SW_REAL_SYSTEMD=1 (this runs against the real user manager)")
        for k in ("SW_UNIT_NAME", "SW_UNIT_PREFIX", "SW_SYSTEMD_RUN", "SW_SYSTEMCTL", "SIGNAL_AGENT_HOME",
                  "SIGNAL_AGENT_DATA", "SW_STATE_DIR"):
            if ORIG.get(k):
                sys.exit(f"refused: {k} is set in the environment; run from a clean shell")
        t = time.monotonic()
        r = run([sys.executable, "-I", os.path.join(REPO, "worker", "usermgr.py"), "--json"], timeout=30)
        took = time.monotonic() - t
        um = json.loads(r.stdout or "{}") if r.stdout.strip().startswith("{") else {}
        t = time.monotonic()
        ctl("list-units", "--all", "--plain", "--no-legend", timeout=30)
        lu = time.monotonic() - t
        say(f"user manager: {um} (usermgr {took:.2f}s, list-units {lu:.2f}s)")
        ok, why = health_verdict(um, self.a.allow_degraded)
        if r.returncode != 0 or not ok or took > 10 or lu > 10:
            sys.exit(f"refused: the user manager is unhealthy or slow: {why}")
        self.check("0 user manager healthy", True, why)
        if self.units():
            sys.exit(f"refused: units with prefix {self.prefix} exist already")
        if run(["git", "-C", REPO, "rev-parse", "--verify", "-q", "refs/heads/" + BRANCH_B]).returncode == 0:
            sys.exit(f"refused: branch {BRANCH_B} exists already (an earlier smoke did not clean up?)")
        self.timings["usermgr_s"], self.timings["list_units_s"] = round(took, 2), round(lu, 2)
        return um

    # ------------------------------------------------------------------ sandbox
    def make_sandbox(self):
        self.base = tempfile.mkdtemp(prefix="dev-b9-smoke-", dir="/var/tmp")
        assert re.fullmatch(r"/var/tmp/dev-b9-smoke-[A-Za-z0-9_]{8}", self.base), self.base
        with open(os.path.join(self.base, ".keep-until"), "w") as fh:
            fh.write(time.strftime("%Y-%m-%d", time.localtime(time.time() + 2 * 86400))
                     + "\nb9 real-systemd smoke (tools/smoke_systemd.py)\n" + (ORIG.get("USER") or "dev") + "\n")
        tempfile.tempdir = self.base
        os.environ["TMPDIR"] = self.base
        sys.path.insert(0, TESTS)
        import worker_common                       # noqa: E402  (the test fixtures)

        class Home(worker_common.WorkerHome):
            def runTest(self):
                pass
        h = Home()
        h.setUp()
        self.h = h
        sb = os.path.dirname(h.dir)
        self.sb = sb
        self.fakes = os.path.join(sb, "fakes")
        os.makedirs(self.fakes)
        for name, src in (("bun", FAKE_BUN), ("ssh", FAKE_SSH)):
            p = os.path.join(h.bindir, name)
            with open(p, "w") as fh:
                fh.write(src.replace("@DIR@", self.fakes))
            os.chmod(p, 0o755)
        with open(os.path.join(self.fakes, "bun-seconds"), "w") as fh:
            fh.write(str(int(self.a.build_seconds)))
        with open(h.fake_claude, "w") as fh:
            fh.write(FAKE_CLAUDE.replace("@LOG@", repr(h.claude_log)).replace("@WK_BUILD@", repr(WK_BUILD)))
        os.chmod(h.fake_claude, 0o755)
        self.fsmon = os.path.join(self.fakes, "slow-fsmonitor")
        with open(self.fsmon, "w") as fh:
            fh.write(SLOW_FSMONITOR.replace("@DIR@", self.fakes).replace("@SECS@", str(int(self.a.hold_seconds))))
        os.chmod(self.fsmon, 0o755)
        bare = os.path.join(sb, "origin-wallet.git")      # a local origin: nothing ever reaches the network
        h.git("init", "-q", "--bare", bare)
        h.git("-C", h.repo, "remote", "add", "origin", bare)
        h.git("-C", h.repo, "push", "-q", "origin", "main")
        self.state = os.path.join(h.home, ".local", "state", "signal-worker")
        e = dict(h.env)
        for k in ("SW_SYSTEMD_RUN", "SW_SYSTEMCTL", "SW_FAKE_SYSTEMD_DIR", "SW_ALLOW_FOREGROUND", "SW_CGROUP_FILE",
                  "TMPDIR"):
            e.pop(k, None)
        e.update(SW_UNIT_NAME=self.unit, SW_UNIT_PREFIX=self.prefix, SW_STATE_DIR=self.state,
                 SW_RO_DIR=os.path.join(h.home, ".signal-worker-ro"),
                 SW_CLAUDE_DIR=os.path.join(h.home, ".claude-signal-worker"),
                 SW_CACHE_DIR=os.path.join(h.home, ".signal-worker-cache"),
                 SW_BUILD_DIR=os.path.join(h.home, ".signal-worker-builds"),
                 SW_SSH=os.path.join(h.bindir, "ssh"), SW_BUN=os.path.join(h.bindir, "bun"),
                 SW_POLL_SECONDS="2", SW_SYNC_SECONDS="1", SW_BROKER_POLL_SECONDS="1",
                 SW_HANDOVER_DEFER_SECONDS=str(int(self.a.defer_seconds)), SIGNAL_AGENT_DATA=h.data,
                 PYTHONDONTWRITEBYTECODE="1")
        self.unit_env = {k: v for k, v in e.items()
                         if k.startswith(("SW_", "RES_", "SAS_", "SIGNAL_AGENT", "WK_")) or k in ("HOME",
                                                                                                "PYTHONDONTWRITEBYTECODE")}
        # Every path in the unit's env is in the sandbox or the repo: never a live dir.
        for k, v in self.unit_env.items():
            if v.startswith("/") and not (v.startswith(sb + "/") or v == sb or v.startswith(REPO + "/")):
                raise RuntimeError(f"unit env {k}={v} is outside the sandbox")
        self.deploy_env = dict(ORIG, **self.unit_env)
        self.deploy_env.update(PATH=h.bindir + ":" + ORIG.get("PATH", "/usr/bin:/bin"),
                               SAS_SYSTEMD_USER_DIR=self.unit_dir, SW_DEPLOY_LOG_DIR=os.path.join(sb, "deploy-log"),
                               SW_DEPLOY_TMP=self.base, SW_DEPLOY_POLL_SECONDS="1", TMPDIR=self.base)
        # B9.9: step 8 runs the release's session/launch.sh --fingerprint; keep it off the shared tree
        self.deploy_env.update(SAS_SRV_CONFIG="none", SAS_SCRATCH=os.path.join(sb, "scratch"),
                               SAS_DEV_CLAUDE_MD=os.path.join(sb, "CLAUDE.md"))
        for k in ("SW_SYSTEMD_RUN", "SW_SYSTEMCTL", "SW_FAKE_SYSTEMD_DIR", "SW_ALLOW_FOREGROUND"):
            self.deploy_env.pop(k, None)
        os.makedirs(self.deploy_env["SW_DEPLOY_LOG_DIR"])
        say(f"sandbox {sb}, unit {self.unit}.service, prefix {self.prefix}")

    def write_dropin(self):
        sys.path.insert(0, HERE)
        import release                             # noqa: E402  (its unit-value escaping)
        if not os.path.isdir(self.unit_dir):
            os.makedirs(self.unit_dir)
            self.made_unit_dir = True
        d = os.path.join(self.unit_dir, self.unit + ".service.d")
        os.makedirs(d, exist_ok=True)
        lines = ["# tools/smoke_systemd.py: the sandbox, removed at cleanup", "[Service]",
                 'Environment="PATH=' + release._unit_value(self.deploy_env["PATH"]) + '"']
        lines += [f'Environment="{k}={release._unit_value(v)}"' for k, v in sorted(self.unit_env.items())]
        lines += ["TimeoutStopSec=120"]                # cleanup never waits 45 min
        with open(os.path.join(d, "smoke.conf"), "w") as fh:
            fh.write("\n".join(lines) + "\n")
        self.unit_written = True                      # from here on cleanup removes files and reloads

    # ------------------------------------------------------------------ release B
    def make_b(self, a_sha):
        ident = run(["git", "-C", REPO, "var", "GIT_COMMITTER_IDENT"]).stdout
        m = re.match(r"(.*?) <([^>]*)>", ident)
        msg = f"Smoke: an empty release B for the real-systemd smoke (deleted after)\n\nSigned-off-by: {m.group(1)} <{m.group(2)}>\n"
        r = run(["git", "-C", REPO, "commit-tree", "-S", a_sha + "^{tree}", "-p", a_sha, "-m", msg], timeout=60)
        if r.returncode != 0:
            raise RuntimeError("commit-tree failed: " + r.stderr)
        sha = r.stdout.strip()
        r = run(["git", "-C", REPO, "branch", BRANCH_B, sha])
        if r.returncode != 0:
            raise RuntimeError("branch failed: " + r.stderr)
        self.branch_sha = sha
        return sha

    # ------------------------------------------------------------------ the harness
    def worker_deploy(self, *args, label):
        argv = [sys.executable, "-I", os.path.join(HERE, "workerdeploy.py"), *args, "--repo", REPO]
        say(f"worker-deploy {' '.join(args)}")
        t = time.monotonic()
        p = subprocess.Popen(argv, env=self.deploy_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             stdin=subprocess.DEVNULL, cwd=self.sb)
        lines = []
        for ln in p.stdout:
            lines.append((round(time.monotonic() - t, 1), ln.rstrip()))
            print(f"    +{time.monotonic() - t:6.1f}s | {ln.rstrip()}", flush=True)
        rc = p.wait(timeout=60)
        self.timings[label] = {"total_s": round(time.monotonic() - t, 1), "rc": rc,
                               "steps": [(s, l[:90]) for s, l in lines if re.match(r"\s*\[\d+/12\]", l)]}
        return rc, lines

    def leader(self):
        return read_json(os.path.join(self.state, "leader.json")) or {}

    def status(self):
        return read_json(os.path.join(self.state, "status.json")) or {}

    def main_pid(self):
        r = ctl("show", "-p", "MainPID", "--value", self.unit + ".service", timeout=15)
        try:
            return int(r.stdout.strip() or 0)
        except ValueError:
            return 0

    def show(self, prop):
        return ctl("show", "-p", prop, "--value", self.unit + ".service", timeout=15).stdout.strip()

    def ctl_unit(self, verb, *args, timeout=60):
        """systemctl --user <verb> on the sandbox unit only (guard_unit refuses anything else)."""
        return ctl(verb, *args, guard_unit(self.unit, self.prefix) + ".service", timeout=timeout)

    def unit_facts(self):
        props = {}
        r = ctl("show", "-p", "ActiveState,SubState,MainPID,ControlGroup", guard_unit(self.unit, self.prefix)
                + ".service", timeout=15)
        for ln in r.stdout.splitlines():
            k, _, v = ln.partition("=")
            props[k] = v.strip()
        main = int(props.get("MainPID") or 0) if (props.get("MainPID") or "0").isdigit() else 0
        return {"ActiveState": props.get("ActiveState"), "SubState": props.get("SubState"), "MainPID": main,
                "ControlGroup": props.get("ControlGroup") or "", "cgroup": cgroup_pids(props.get("ControlGroup")),
                "main_start": proc_start(main) if main else None, "dispatchers": sandbox_dispatchers(self.sb),
                "old_pids": sorted(self.old_pids),
                "old_alive": [p for p in sorted(self.old_pids) if p != main and proc_start(p) is not None
                              and p in sandbox_dispatchers(self.sb)]}

    def check_leftover(self, label, expect, timeout=30):
        """KillMode=mixed: nothing of the old dispatcher is left (after a stop, or after a handover's restart)."""
        facts = {}

        def ok():
            facts.update(self.unit_facts())
            return not judge_unit(facts, expect)
        wait_for(ok, timeout, poll=1)
        probs = judge_unit(facts, expect)
        return self.check(f"{label}: no leftover unit object or orphan ({expect})", not probs,
                          "; ".join(probs) or f"{facts.get('ActiveState')}/{facts.get('SubState')}, MainPID "
                          f"{facts.get('MainPID')}, {len(facts.get('cgroup') or [])} process(es) in "
                          f"{facts.get('ControlGroup') or '(no cgroup)'}")

    def wlog(self):
        out = []
        try:
            with open(os.path.join(self.h.data, "worker.log")) as fh:
                for ln in fh:
                    try:
                        out.append(json.loads(ln))
                    except ValueError:
                        pass
        except OSError:
            pass
        return out

    def ev(self, name, **match):
        return [e for e in self.wlog() if e.get("event") == name and all(e.get(k) == v for k, v in match.items())]

    def queue_task(self, tid, seconds, build=False, fsmonitor=None, lines=None):
        h = self.h
        with open(os.path.join(h.claude_log, tid + ".plan.json"), "w") as fh:
            json.dump({"seconds": seconds, "lines": lines or max(6, int(seconds // 5)), "build": build,
                       "fsmonitor": fsmonitor}, fh)
        ts_ = h.now()
        from common import OWNER, direct_msg      # noqa: E402
        h.write_messages(direct_msg(OWNER, text=f"smoke task {tid}: fix the docs", ts=ts_))
        h.queue(h.task(ts_, tid=tid))
        say(f"queued {tid} ({seconds:g} s{', wk-build' if build else ''}{', held result step' if fsmonitor else ''})")

    def claude_events(self, tid):
        try:
            with open(os.path.join(self.h.claude_log, tid + ".events")) as fh:
                return [json.loads(ln) for ln in fh if ln.strip()]
        except OSError:
            return []

    def wait_running(self, tid, need_build=False, timeout=120):
        task_unit = f"{self.prefix}wktask-{tid}.service"
        ok = wait_for(lambda: os.path.exists(os.path.join(self.state, "runs", tid + ".run.json"))
                      and any(e["msg"] == "line 1" for e in self.claude_events(tid)), timeout)
        self.check(f"{tid} running", ok, f"run.json and the fake claude started")
        if need_build:
            ok = wait_for(lambda: any(u.startswith(f"{self.prefix}wkbuild-{tid}-") for u in self.units()), timeout)
            self.check(f"{tid} wk-build unit", ok, "")
        us = self.units()
        self.check(f"{tid} units", task_unit in us, ", ".join(us))
        return us

    def check_recorded_once(self, tid, timeout):
        done = os.path.join(self.h.data, "tasks", "done", tid + ".md")
        ok = wait_for(lambda: os.path.exists(done) and not os.path.exists(
            os.path.join(self.state, "runs", tid + ".run.json")), timeout, poll=1)
        self.check(f"{tid} recorded", ok, done if ok else "not recorded in time")
        if not ok:
            return
        fin = self.ev("finish", id=tid)
        with open(os.path.join(self.state, "ledger.jsonl")) as fh:
            launched = [e for e in map(json.loads, fh) if e.get("launched") == tid]
        starts = [e for e in self.claude_events(tid) if e["msg"] == "start"]
        with open(done) as fh:
            text = fh.read()
        lines = [e["msg"] for e in self.claude_events(tid) if e["msg"].startswith("line ")]
        with open(os.path.join(self.h.data, "tasks", "logs", tid + ".log")) as fh:
            tlog = fh.read()
        progress = re.findall(r"progress (\d+)/(\d+) of " + re.escape(tid), tlog)
        n = [int(a) for a, _ in progress]
        self.check(f"{tid} exactly once", len(fin) == 1 and len(launched) == 1 and len(starts) == 1
                   and "- status: done" in text and "Changed README." in text,
                   f"finish {len(fin)}, launched {len(launched)}, claude starts {len(starts)}, status done "
                   f"{'- status: done' in text}")
        self.check(f"{tid} task log has every line once", n == list(range(1, len(lines) + 1)),
                   f"{len(n)} progress lines in the task log, {len(lines)} printed")

    def check_cutover(self, label, rc, lines, want_release, want_epoch, old_pid, tids, builds=0):
        self.check(f"{label}: exit 0", rc == 0, f"rc {rc}")
        ld, st = self.leader(), self.status()
        main = self.main_pid()
        self.check(f"{label}: leader", ld.get("epoch") == want_epoch and ld.get("release") == want_release
                   and st.get("leader_epoch") == want_epoch and st.get("release") == want_release
                   and ld.get("pid") == main == st.get("pid") and main != old_pid,
                   f"leader.json epoch {ld.get('epoch')} release {ld.get('release')} pid {ld.get('pid')}; "
                   f"status.json epoch {st.get('leader_epoch')} pid {st.get('pid')}; MainPID {main}; old pid {old_pid}")
        self.old_pids.add(old_pid)
        self.check_leftover(label, "handover")
        stop = [e for e in self.ev("dispatcher-stop") if e.get("pid") == old_pid]
        self.check(f"{label}: old leader stopped for a handover", stop and stop[-1].get("reason") == "handover",
                   json.dumps(stop[-1:]))
        ho = self.ev("handover", epoch=want_epoch - 1)
        ad = [e for e in self.ev("adopted") if e.get("epoch") == want_epoch]
        adopted = sorted({i for e in ad for i in (e.get("ids") or [])})
        self.check(f"{label}: handed over and adopted", ho and sorted(ho[-1].get("ids") or []) == sorted(tids)
                   and adopted == sorted(tids), f"handed over {ho[-1].get('ids') if ho else None}, adopted {adopted}")
        nad = self.ev("handover-not-adopted")
        self.check(f"{label}: no handover-not-adopted", not nad, json.dumps(nad[-1:]))
        if builds:
            ba = self.ev("build-adopted")
            self.check(f"{label}: build adopted", len(ba) >= builds, json.dumps(ba[-1:])[:300])
        r = run(["journalctl", "--user", "-u", self.unit + ".service", "-o", "short-precise", "--no-pager",
                 "--since", f"@{int(self.t_cut)}"], timeout=30)
        jl = [ln for ln in r.stdout.splitlines() if re.search(r"exited|Scheduled restart|Started|Deactivated|status=",
                                                                ln)]
        for ln in jl[-6:]:
            say(f"    journal: {ln[:200]}")
        exit0 = any(re.search(r"status=0/SUCCESS|Deactivated successfully|Scheduled restart", ln) for ln in jl)
        bad = [ln for ln in jl if re.search(r"status=[1-9]", ln)]
        self.check(f"{label}: old leader exited 0 and the unit restarted", exit0 and not bad,
                   f"{len(jl)} journal lines, non-zero exits {bad[:2]}")
        evs = {e.get("event"): e for e in self.wlog() if e.get("event") in ("handover-requested", "handover",
                                                                          "dispatcher-stop", "leader", "adopted")}
        self.timings.setdefault(label, {})["worker_log"] = {k: {kk: v.get(kk) for kk in ("at", "ts", "time", "pid", "epoch",
                                                                         "waited_s") if v.get(kk) is not None}
                                             for k, v in evs.items()}

    # ------------------------------------------------------------------ the scenario
    def scenario(self):
        a_sha = run(["git", "-C", REPO, "rev-parse", "HEAD"]).stdout.strip()
        a12 = a_sha[:12]
        dirty = run(["git", "-C", REPO, "status", "--porcelain", "--untracked-files=no"]).stdout.strip()
        if dirty:
            raise RuntimeError("the worktree has uncommitted changes: release A would not match the code")
        self.make_sandbox()
        self.write_dropin()
        # 1 bootstrap A
        self.phase = "1"
        t = time.monotonic()
        self.t_cut = time.time()
        rc, lines = self.worker_deploy("--bootstrap", a_sha, "--execute", "--yes", "--skip-tests", "--probation",
                                    str(self.a.probation), label="1-bootstrap")
        ld = self.leader()
        self.check("1 bootstrap A", rc == 0 and ld.get("epoch") == 1 and ld.get("release") == a12
                   and self.show("ActiveState") == "active" and ld.get("pid") == self.main_pid(),
                   f"rc {rc}, leader {ld}, unit {self.show('ActiveState')} MainPID {self.main_pid()}")
        self.check("1 unit file", os.path.isfile(os.path.join(self.unit_dir, self.unit + ".service")),
                   self.show("FragmentPath") + " + " + self.show("DropInPaths"))
        # 2 a task with a wk-build
        self.phase = "2"
        t1 = "T" + time.strftime("%Y%m%d%H%M%S") + "-5a0001"
        self.queue_task(t1, self.a.task_seconds, build=True)
        us = self.wait_running(t1, need_build=True)
        self.check("2 wktask/wkbuild units", any("wktask-" in u for u in us) and any("wkbuild-" in u for u in us),
                   ", ".join(us))
        # 3 release B (filed under 4)
        self.phase = "4"
        b_sha = self.make_b(a_sha)
        b12 = b_sha[:12]
        say(f"release B {b12} on {BRANCH_B} (A {a12})")
        # 4 deploy B
        time.sleep(5)
        old = self.leader()
        self.t_cut = time.time()
        rc, lines = self.worker_deploy(BRANCH_B, "--execute", "--yes", "--skip-tests", "--probation",
                                    str(self.a.probation), label="4-deploy-B")
        self.check_cutover("4 deploy B", rc, lines, b12, old["epoch"] + 1, old["pid"], [t1], builds=1)
        self.check_recorded_once(t1, self.a.task_seconds + self.a.build_seconds + 120)
        bj = read_json(os.path.join(self.h.claude_log, t1 + ".build.json")) or {}
        self.check("4 wk-build result reached the task", bj.get("code") == 0 and "all 12 tests passed" in bj.get("out", ""),
                   json.dumps(bj)[:300])
        # 5 rollback while a second task runs
        self.phase = "5"
        t2 = "T" + time.strftime("%Y%m%d%H%M%S") + "-5a0002"
        self.queue_task(t2, self.a.task_seconds)
        self.wait_running(t2)
        time.sleep(5)
        old = self.leader()
        self.t_cut = time.time()
        rc, lines = self.worker_deploy("--rollback", "--execute", "--yes", "--probation", str(self.a.probation),
                                    label="5-rollback")
        self.check_cutover("5 rollback to A", rc, lines, a12, old["epoch"] + 1, old["pid"], [t2])
        self.check_recorded_once(t2, self.a.task_seconds + 120)
        # 6 a refused handover: a task held in its result step
        self.phase = "6"
        t3 = "T" + time.strftime("%Y%m%d%H%M%S") + "-5a0003"
        self.queue_task(t3, 10, fsmonitor=self.fsmon, lines=5)
        self.wait_running(t3)
        ok = wait_for(lambda: os.path.exists(os.path.join(self.fakes, "fsmonitor-calls")), 60)
        self.check("6 result step held (slow fsmonitor called)", ok, "")
        old, cur_before = self.leader(), os.readlink(os.path.join(self.h.dir, "current"))
        self.t_cut = time.time()
        rc, lines = self.worker_deploy(BRANCH_B, "--execute", "--yes", "--skip-tests", "--no-shadow", "--probation",
                                    str(self.a.probation), label="6-refused")
        ld, main = self.leader(), self.main_pid()
        cur_after = os.readlink(os.path.join(self.h.dir, "current"))
        ref = self.ev("handover-refused")
        self.check("6 refused: exit 3, old leader keeps running, current flipped back",
                   rc == 3 and ld.get("epoch") == old["epoch"] and ld.get("pid") == old["pid"] == main
                   and cur_after == cur_before and ref and t3 in (ref[-1].get("busy") or []),
                   f"rc {rc}; leader epoch {ld.get('epoch')} pid {ld.get('pid')} (was {old['epoch']} {old['pid']}), "
                   f"MainPID {main}; current {cur_before} -> {cur_after}; handover-refused {ref[-1:] }")
        self.check_recorded_once(t3, self.a.hold_seconds + 120)
        st = self.status()
        self.check("6 the old leader is healthy after the refusal", st.get("pid") == old["pid"] and
                   time.time() - calendar.timegm(time.strptime(st.get("updated_at") or "1970-01-01T00:00:00Z",
                                                               "%Y-%m-%dT%H:%M:%SZ")) < 120,
                   f"status.json updated_at {st.get('updated_at')}")
        self.phase_stop()
        self.phase_supervisor()
        self.phase_relaunch()

    # ------------------------------------------------------------------ 7 to 9
    def phase_stop(self):
        """7: a plain stop of the sandbox unit leaves no unit object behind: KillMode=mixed."""
        self.phase = "7"
        pid = self.main_pid()
        if pid:
            self.old_pids.add(pid)
        r = self.ctl_unit("stop", timeout=180)
        self.check("7 stop", r.returncode == 0, f"rc {r.returncode} {r.stderr.strip()[:200]}")
        self.check_leftover("7 after the stop", "stopped")

    def supervisor_env(self):
        e = dict(self.deploy_env)
        for k in ("SW_SUPERVISOR_START", "SW_SYSTEMCTL", "SW_FAKE_SYSTEMD_DIR"):
            e.pop(k, None)
        e.update(SW_UNIT_NAME=guard_unit(self.unit, self.prefix), SAS_SYSTEMD_USER_DIR=self.unit_dir,
                 SW_DEPLOY_REQUESTS=os.path.join(self.sb, "deploy-requests"))
        return e

    def phase_supervisor(self):
        """8: worker/supervisor.py's start path (systemctl --user start on a B9 install), sandboxed."""
        self.phase = "8"
        e = self.supervisor_env()
        bad = sandbox_violations(e, self.sb)
        self.check("8 supervisor env is the sandbox", not bad and e.get("SW_UNIT_NAME") == self.unit,
                   f"outside the sandbox: {bad}" if bad else f"SW_UNIT_NAME {e['SW_UNIT_NAME']}")
        if bad:
            return
        r = run([sys.executable, "-I", "-c", SUPERVISOR_DRIVER, os.path.join(REPO, "worker"), self.unit, self.prefix,
                 self.sb, self.unit_dir], timeout=240, env=e, cwd=self.sb)
        try:
            res = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            res = {"ok": False, "why": f"rc {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}"}
        self.check("8 supervisor started the sandbox unit", r.returncode == 0 and res.get("ok")
                   and res.get("unit") == self.unit, res.get("why", ""))
        ok = wait_for(lambda: self.show("ActiveState") == "active" and self.main_pid()
                      and self.status().get("pid") == self.main_pid() == self.leader().get("pid"), 120, poll=1)
        self.check("8 a new dispatcher leads", ok and self.main_pid() not in self.old_pids,
                   f"MainPID {self.main_pid()}, leader {self.leader().get('pid')} epoch {self.leader().get('epoch')}")

    def phase_relaunch(self):
        """9: `worker-deploy --relaunch --execute` against the sandbox: the RELAUNCH notice in the sandbox data dir,
        a fake ready file, the printed restart step. worker-deploy never restarts or signals a session itself."""
        self.phase = "9"
        sb = self.sb
        # the same dirs steps 1 to 6 used by default (the prompt pin lives in the session state dir), made explicit
        e = dict(self.deploy_env, SAS_STATE_DIR=os.path.join(self.h.home, ".local", "state", "signal-agent-session"),
                 SIGNAL_AGENT_BIN_DIR=os.path.join(self.h.home, "bin"), SW_RELAUNCH_READY_SECONDS="60",
                 SW_RELAUNCH_POLL_SECONDS="1", SW_RELAUNCH_FP_SECONDS="5")
        keys = SANDBOX_KEYS + ("SAS_STATE_DIR", "SIGNAL_AGENT_BIN_DIR")
        bad = sandbox_violations(e, sb, keys)
        self.check("9 relaunch env is the sandbox", not bad, f"outside the sandbox: {bad}" if bad else ", ".join(keys))
        if bad:
            return
        events = os.path.join(self.h.data, "tasks", "events")
        ready = os.path.join(self.h.data, "relaunch-ready")
        before = set(os.listdir(events)) if os.path.isdir(events) else set()
        out_p = os.path.join(sb, "relaunch.out")
        rc = None
        say("worker-deploy --relaunch --execute")
        with open(out_p, "w") as out:
            p = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "workerdeploy.py"), "--relaunch", "--execute",
                                  "--repo", REPO], env=e, stdout=out, stderr=subprocess.STDOUT, text=True,
                                 stdin=subprocess.DEVNULL, cwd=sb)
            try:
                def notice():
                    for n in sorted(set(os.listdir(events)) - before) if os.path.isdir(events) else []:
                        d = read_json(os.path.join(events, n)) if n.endswith(".json") else None
                        if d and str(d.get("text", "")).startswith("RELAUNCH"):
                            return os.path.join(events, n)
                    return None
                got = wait_for(lambda: notice() or p.poll() is not None, 120, poll=0.5)
                n = notice()
                self.check("9 RELAUNCH notice in the sandbox data dir", n and os.path.realpath(n).startswith(
                    os.path.realpath(sb) + os.sep), n or f"none (worker-deploy {'exited' if got else 'still waiting'})")
                if n:
                    time.sleep(1.1)                       # mtime granularity: the ready file must be newer
                    with open(ready, "w") as fh:
                        fh.write("smoke\n")
                rc = p.wait(timeout=120)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=30)
        with open(out_p) as fh:
            text = fh.read()
        for ln in text.splitlines():
            print(f"    | {ln}", flush=True)
        self.check("9 relaunch printed the restart step", rc == 0 and "/exit" in text and "signal-agent-start" in text
                   and "relaunched:" not in text, f"rc {rc}")

    def residue(self, u):
        r = ctl("show", "-p", "LoadState,ActiveState,MainPID", "--value", u, timeout=15)
        return sorted(r.stdout.split()) == ["0", "inactive", "not-found"]

    # ------------------------------------------------------------------ cleanup
    def cleanup(self):
        if self.cleaned:
            return
        self.cleaned = True
        self.a.keep_going = True                      # a failed check never stops the cleanup half-way
        self.phase = "C"
        say("cleanup")
        if self.unit_written or self.units():
            pid = self.main_pid()
            if pid:
                self.old_pids.add(pid)
            r = self.ctl_unit("stop", timeout=180)
            say(f"  stop {self.unit}: rc {r.returncode} {r.stderr.strip()[:200]}")
            if getattr(self, "sb", None):             # the assertion first, then the safety net below
                self.check_leftover("cleanup stop", "stopped")
            # Belt and braces: under KillMode=process a stray child of the dispatcher (seen: a git hook left by a
            # git timeout) stayed in the unit's cgroup and kept the unit loaded. KillMode=mixed (B9.13) kills it
            # on stop already; this also covers a unit file from before that change.
            r = self.ctl_unit("kill", "--kill-whom=all", "--signal=SIGKILL", timeout=30)
            say(f"  kill leftovers in {self.unit}: rc {r.returncode}")
            time.sleep(2)
            for u in self.units():
                assert u.startswith(self.prefix)
                if u == self.unit + ".service":
                    continue
                r = ctl("stop", u, timeout=90)
                say(f"  stop {u}: rc {r.returncode}")
            ctl("reset-failed", self.prefix + "*", timeout=30)
        if self.unit_written:
            d = os.path.join(self.unit_dir, self.unit + ".service.d")
            for p in (os.path.join(d, "smoke.conf"), os.path.join(self.unit_dir, self.unit + ".service")):
                if os.path.exists(p):
                    os.unlink(p)
            if os.path.isdir(d):
                os.rmdir(d)
            if self.made_unit_dir and not os.listdir(self.unit_dir):
                os.rmdir(self.unit_dir)
            t = time.monotonic()
            r = ctl("daemon-reload", timeout=60)
            self.timings["cleanup_daemon_reload_s"] = round(time.monotonic() - t, 2)
            say(f"  daemon-reload rc {r.returncode} ({self.timings['cleanup_daemon_reload_s']} s)")
            ctl("reset-failed", self.prefix + "*", timeout=30)
        if self.branch_sha:
            cur = run(["git", "-C", REPO, "rev-parse", "--verify", "-q", "refs/heads/" + BRANCH_B]).stdout.strip()
            if cur == self.branch_sha:
                r = run(["git", "-C", REPO, "branch", "-D", BRANCH_B])
                say(f"  deleted {BRANCH_B}: rc {r.returncode}")
        left = self.units()
        if left and self.unit_written and all(self.residue(u) for u in left):
            # Seen once: after the reload the stopped unit stayed loaded as `not-found inactive dead` (no file, no
            # process, its NRestarts kept). One more reload drops it; never more than one.
            time.sleep(3)
            r = ctl("daemon-reload", timeout=60)
            say(f"  residue {', '.join(left)}: one more daemon-reload, rc {r.returncode}")
            left = self.units()
        self.check("cleanup: no units with the prefix", not left, ", ".join(left) or f"none ({self.prefix}*)")
        if self.h:
            try:
                self.h.doCleanups()
            except Exception as e:
                say(f"  fixture cleanup: {e}")
        if self.base and re.fullmatch(r"/var/tmp/dev-b9-smoke-[A-Za-z0-9_]{8}", self.base):
            for d, ds, _ in os.walk(self.base):
                for x in ds:
                    try:
                        os.chmod(os.path.join(d, x), 0o755)
                    except OSError:
                        pass
            shutil.rmtree(self.base, ignore_errors=True)
            say(f"  removed {self.base}: {'ok' if not os.path.exists(self.base) else 'LEFT OVER'}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--task-seconds", type=float, default=150)
    ap.add_argument("--build-seconds", type=float, default=60, help="how long the fake remote-check runs")
    ap.add_argument("--defer-seconds", type=float, default=15, help="SW_HANDOVER_DEFER_SECONDS for the sandbox")
    ap.add_argument("--hold-seconds", type=float, default=150, help="how long step 6 holds the result step")
    ap.add_argument("--probation", type=float, default=30)
    ap.add_argument("--keep-going", action="store_true", help="record a failed check and go on")
    ap.add_argument("--allow-degraded", action="store_true",
                    help="run although the user manager is degraded (some unit failed; usermgr's limit still holds)")
    ap.add_argument("--plan", action="store_true",
                    help="print the phases, the sandbox unit and the guard self-check; touches nothing")
    a = ap.parse_args(argv)
    s = Smoke(a)
    if a.plan:
        return plan(s)
    um = s.preflight()

    def on_signal(sig, _f):
        raise KeyboardInterrupt(f"signal {sig}")
    for sg in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sg, on_signal)
    err = err_phase = None
    try:
        s.scenario()
    except BaseException as e:                  # noqa: BLE001  (cleanup must run whatever happened)
        err = f"{type(e).__name__}: {e}"
        err_phase = s.phase
        say(f"stopped in phase {err_phase}: {err}")
    finally:
        try:
            s.cleanup()
        except BaseException as e:              # noqa: BLE001
            err = (err or "") + f"; cleanup: {type(e).__name__}: {e}"
    after = run([sys.executable, "-I", os.path.join(REPO, "worker", "usermgr.py"), "--json"]).stdout.strip()
    rep = {"prefix": s.prefix, "usermgr_before": um, "usermgr_after": after, "error": err,
           "results": s.results, "timings": s.timings}
    print("REPORT " + json.dumps(rep, indent=1), flush=True)
    for ln in phase_table(s.results, err_phase):
        print("PHASE " + ln, flush=True)
    return 0 if not err and s.results and all(ok for _, _, ok, _ in s.results) else 1


def plan(s):
    """--plan: what a real run would do and touch, and the guard's self-check. No systemd, no sandbox, no git."""
    print(f"prefix {s.prefix}; the only persistent unit: {s.unit}.service (+ {s.prefix}wktask-*/wkbuild-* units)")
    print(f"unit file and drop-in: {s.unit_dir}/{s.unit}.service(.d/smoke.conf), removed at cleanup")
    print(f"sandbox: /var/tmp/dev-b9-smoke-XXXXXXXX (removed at cleanup); throwaway branch {BRANCH_B} in {REPO}")
    for ln in phase_table([]):
        print("PHASE " + ln)
    bad = 0
    for name, want in ((s.unit, True), (s.unit + ".service", True), ("signal-worker", False),
                       ("signal-worker.service", False), ("signal-worker-supervisor.service", False),
                       ("signal-worker-supervisor.timer", False), (s.prefix + "*", False), (s.prefix, False),
                       (("smoke000000-" if s.prefix != "smoke000000-" else "smoke111111-") + "signal-worker", False)):
        try:
            guard_unit(name, s.prefix)
            got = True
        except GuardError:
            got = False
        bad += got != want
        print(f"guard {'ok  ' if got == want else 'BAD '} {name}: {'allowed' if got else 'refused'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
